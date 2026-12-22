"""
Telegram Bot API Notifier for Phase 1 Signal-Only Mode.
Supports subscribe-on-/start (via webhook + MongoDB/JSON store), comma-separated seed IDs,
multi-chat broadcasting, rate limiting, and fail-safe delivery.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
import requests

from app.config import config

log = logging.getLogger("telegram")

_IST = timezone(timedelta(hours=5, minutes=30))


def _format_datetime(ts: Optional[Any] = None) -> str:
    """Format timestamp as readable date & time in IST and UTC."""
    try:
        dt_utc = (
            datetime.fromtimestamp(float(ts), tz=timezone.utc)
            if ts is not None
            else datetime.now(timezone.utc)
        )
    except Exception:
        dt_utc = datetime.now(timezone.utc)
    dt_ist = dt_utc.astimezone(_IST)
    return f"{dt_ist.strftime('%Y-%m-%d %I:%M %p IST')} ({dt_utc.strftime('%H:%M UTC')})"


def _fmt_price(value: float) -> str:
    return f"{float(value):,.0f}" if abs(float(value)) >= 100 else f"{float(value):,.2f}"


class TelegramNotifier:
    def __init__(self, min_interval_seconds: float = 1.05, subscribers_file: Optional[str] = None):
        self.min_interval = min_interval_seconds
        self._lock = threading.Lock()
        self._last_sent_at = 0.0
        self._detected_chat_id: str = ""
        self._writer_check: Optional[Any] = None
        self._subscribers_path = Path(subscribers_file or config.telegram.subscribers_file)
        self._subscribers: List[str] = []
        self._load_subscribers()

    def set_writer_check(self, check_fn: Any) -> None:
        """Attach single-writer lock predicate so standby instances never send alerts."""
        self._writer_check = check_fn

    @property
    def bot_token(self) -> str:
        return os.getenv("TELEGRAM_BOT_TOKEN", config.telegram.bot_token).strip()

    @property
    def chat_id(self) -> str:
        ids = self.get_target_chat_ids()
        return ",".join(ids)

    def _parse_env_chat_ids(self) -> List[str]:
        raw = os.getenv("TELEGRAM_CHAT_ID", config.telegram.chat_id).strip()
        if not raw:
            return []
        return [tok.strip() for tok in re.split(r"[\s,;]+", raw) if tok.strip()]

    def _load_subscribers(self) -> None:
        if not self._subscribers_path.exists():
            self._subscribers = []
            return
        try:
            data = json.loads(self._subscribers_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._subscribers = [str(x).strip() for x in data if str(x).strip()]
        except Exception as e:
            log.warning("Could not load Telegram subscribers file %s: %s", self._subscribers_path, e)
            self._subscribers = []

    def _save_subscribers(self) -> None:
        try:
            self._subscribers_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._subscribers_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._subscribers, indent=2), encoding="utf-8")
            tmp.replace(self._subscribers_path)
        except Exception as e:
            log.warning("Could not save Telegram subscribers file %s: %s", self._subscribers_path, e)

    def add_subscriber(self, chat_id: Any) -> bool:
        cid = str(chat_id).strip()
        if not cid:
            return False
        with self._lock:
            is_new = cid not in self._subscribers
            if is_new:
                self._subscribers.append(cid)
                self._save_subscribers()
            return is_new

    def remove_subscriber(self, chat_id: Any) -> bool:
        cid = str(chat_id).strip()
        if not cid:
            return False
        with self._lock:
            if cid in self._subscribers:
                self._subscribers = [x for x in self._subscribers if x != cid]
                self._save_subscribers()
                return True
            return False

    def merge_subscribers(self, chat_ids: Iterable[Any]) -> None:
        with self._lock:
            changed = False
            for item in chat_ids:
                cid = str(item).strip()
                if cid and cid not in self._subscribers:
                    self._subscribers.append(cid)
                    changed = True
            if changed:
                self._save_subscribers()

    def get_target_chat_ids(self) -> List[str]:
        seen = set()
        out: List[str] = []
        with self._lock:
            candidates = self._parse_env_chat_ids() + list(self._subscribers)
            if self._detected_chat_id:
                candidates.append(self._detected_chat_id)
        for cid in candidates:
            if cid and cid not in seen:
                seen.add(cid)
                out.append(cid)
        return out

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.get_target_chat_ids())

    def detect_chat_id(self, timeout: float = 8.0) -> str:
        """Query Telegram getUpdates to find the latest chat_id if no target chats exist."""
        if not self.bot_token:
            return ""
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
            res = requests.get(url, timeout=timeout)
            if res.status_code == 200:
                updates = res.json().get("result", [])
                for upd in reversed(updates):
                    msg = upd.get("message") or upd.get("edited_message") or upd.get("channel_post") or {}
                    chat = msg.get("chat") or {}
                    if chat.get("id") is not None:
                        self._detected_chat_id = str(chat["id"])
                        return self._detected_chat_id
        except Exception as e:
            log.warning("Telegram getUpdates failed: %s", e)
        return ""

    def send_to_chat(self, chat_id: Any, text: str, timeout: float = 10.0) -> Tuple[bool, str]:
        """Send a single message to a specific chat_id via Telegram Bot API."""
        if not self.bot_token:
            return False, "TELEGRAM_BOT_TOKEN is not set in Environment (.env / Render Environment)."
        cid = str(chat_id).strip()
        if not cid:
            return False, "Empty chat_id"

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": cid,
            "text": text,
            "disable_web_page_preview": True,
        }
        try:
            res = requests.post(url, json=payload, timeout=timeout)
            if res.status_code == 200:
                data = res.json()
                if data.get("ok"):
                    return True, "Sent successfully"
                return False, data.get("description", "Unknown Telegram API error")

            err_detail = res.text[:200]
            log.warning("Telegram HTTP %d for chat %s: %s", res.status_code, cid, err_detail)
            if res.status_code == 400 and "chat not found" in err_detail.lower():
                return (
                    False,
                    f"Chat {cid} not found — open https://t.me/btcvinithstrategybot in Telegram and send /start first.",
                )
            return False, f"HTTP {res.status_code}: {err_detail}"
        except Exception as e:
            log.warning("Telegram send exception for chat %s (non-fatal): %s", cid, e)
            return False, str(e)

    def send_message(self, text: str, timeout: float = 10.0) -> Tuple[bool, str]:
        """
        Broadcast a message to all configured & subscribed Telegram chats.
        Rate-limited and fail-safe per recipient. Suppressed on standby instances
        or when ENGINE_ROLE=dev unless DEV_TELEGRAM_ENABLED=true.
        """
        if config.is_dev and not config.dev_telegram_enabled:
            msg = "Suppressed in dev mode (DEV_TELEGRAM_ENABLED=false)."
            log.debug(msg)
            return False, msg

        if self._writer_check is not None:
            try:
                if not self._writer_check():
                    msg = "Suppressed in STANDBY mode (instance does not hold writer lock)."
                    log.debug(msg)
                    return False, msg
            except Exception:
                pass

        if not self.bot_token:
            msg = "TELEGRAM_BOT_TOKEN is not set in Environment (.env / Render Environment)."
            log.debug(msg)
            return False, msg

        targets = self.get_target_chat_ids()
        if not targets:
            self.detect_chat_id(timeout=timeout)
            targets = self.get_target_chat_ids()
        if not targets:
            msg = "No Telegram subscribers yet: open t.me/btcvinithstrategybot, send /start, or set TELEGRAM_CHAT_ID."
            log.debug(msg)
            return False, msg

        final_text = text if "Time:" in text else f"{text}\nTime: {_format_datetime()}"
        ok_count = 0
        errors: List[str] = []

        with self._lock:
            elapsed = time.monotonic() - self._last_sent_at
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)

            for idx, cid in enumerate(targets):
                if idx > 0:
                    time.sleep(0.05)
                ok, detail = self.send_to_chat(cid, final_text, timeout=timeout)
                if ok:
                    ok_count += 1
                else:
                    errors.append(f"{cid}: {detail}")

            self._last_sent_at = time.monotonic()

        if ok_count > 0:
            log.info("Telegram alert delivered to %d/%d chat(s).", ok_count, len(targets))
            if len(targets) == 1:
                return True, "Sent successfully"
            return True, f"Delivered to {ok_count}/{len(targets)} chat(s)"

        return False, errors[0] if errors else "Failed to deliver Telegram message"

    @staticmethod
    def format_new_signal(sig: Dict[str, Any]) -> str:
        direction = str(sig.get("direction", "LONG")).upper()
        emoji = "🟢" if direction == "LONG" else "🔴"
        entry = _fmt_price(sig.get("entry_price", 0.0))
        sl = _fmt_price(sig.get("stop_loss", 0.0))
        tp1 = _fmt_price(sig.get("tp1", 0.0))
        tp2 = _fmt_price(sig.get("tp2", 0.0))
        rr = float(sig.get("rr_ratio", 2.0))
        reason = sig.get("reason", "SMC setup")
        tf = sig.get("timeframe", "15m")
        status = str(sig.get("status", "PENDING_ENTRY")).upper()
        zone = sig.get("entry_zone")
        zone_line = (
            f"\nZone: {_fmt_price(zone[0])} - {_fmt_price(zone[1])} ({tf})"
            if isinstance(zone, (list, tuple)) and len(zone) == 2
            else f"\nTF: {tf}"
        )
        plan_line = "\nPlan: LIMIT ORDER PLAN (manual entry)" if status == "PENDING_ENTRY" else ""
        size_note = sig.get("size_note")
        size_line = f"\nSizing: {size_note}" if size_note else ""
        event_warn = sig.get("event_warning")
        warn_line = f"\n{event_warn}" if event_warn else ""
        created_ts = sig.get("created_ts")
        expiry_ts = sig.get("expiry_ts")
        if expiry_ts is None and created_ts is not None:
            bar_secs = 3600 if tf == "1h" else 900
            expiry_ts = int(created_ts) + int(config.strategy.signal_expiry_bars) * bar_secs
        expiry_line = f"\nExpiry: {_format_datetime(expiry_ts)}" if expiry_ts is not None else ""
        return (
            f"{emoji} BTC {direction}\n"
            f"Entry: {entry}\n"
            f"SL: {sl}\n"
            f"TP1: {tp1} | TP2: {tp2}\n"
            f"RR: 1:{rr:.1f}\n"
            f"Reason: {reason}"
            f"{plan_line}"
            f"{size_line}"
            f"{warn_line}"
            f"{zone_line}"
            f"{expiry_line}\n"
            f"Time: {_format_datetime(created_ts)}"
        )

    @staticmethod
    def format_followup(sig: Dict[str, Any], event: str, detail: str = "") -> str:
        direction = str(sig.get("direction", "LONG")).upper()
        sig_id = sig.get("id", "")
        labels = {
            "ENTRY_TOUCHED": "🎯 ENTRY ZONE REACHED",
            "TP1_HIT": "✅ TP1 HIT",
            "TP2_HIT": "🏆 TP2 HIT (FULL TARGET)",
            "SL_HIT": "🛑 STOP LOSS HIT",
            "INVALIDATED": "⚠️ SIGNAL INVALIDATED",
            "EXPIRED": "⌛ SIGNAL EXPIRED",
            "CANCELLED": "🚫 CANCELLED - event window" if sig.get("expire_reason") == "EVENT_WINDOW" else "🚫 CANCELLED - missed",
        }
        header = labels.get(event, f"ℹ️ {event}")
        realized = sig.get("realized_r")
        r_line = f"\nResult: {realized:+.2f}R" if realized is not None and event in ("TP1_HIT", "TP2_HIT", "SL_HIT") else ""
        detail_line = f"\nDetail: {detail}" if detail else ""
        event_ts = sig.get("closed_ts") or sig.get("tp1_hit_ts") or sig.get("entry_touched_ts")
        return (
            f"{header}\n"
            f"BTC {direction} | Entry: {_fmt_price(sig.get('entry_price', 0.0))} | SL: {_fmt_price(sig.get('stop_loss', 0.0))}"
            f"{r_line}{detail_line}\n"
            f"Time: {_format_datetime(event_ts)}\n"
            f"ID: {sig_id}"
        )


telegram_notifier = TelegramNotifier()
