"""
Event-Risk Calendar & Controls (Self-Contained / Portable).

- EventSource base class + ManualJsonEventSource (hot-reloads on file mtime change).
- Validates event schema (id, label, type, impact, UTC timestamp or local_time + IANA zoneinfo,
  source_url, notes) so EST/EDT DST shifts convert accurately.
- Per-type window rules: FOMC 60/120 BLOCK, CPI 30/60 BLOCK, NFP 30/60 BLOCK,
  PCE 15/30 WARN, OTHER 15/30 WARN (all overridable via EventConfig).
- Legacy first-Friday NFP rule kept strictly as a fallback when events.json is missing.
- Logs "calendar may be stale" warning if 0 upcoming events exist in the next 14 days.
- Supports daily 06:30 UTC 24h digest and 60/15-min BLOCK/REDUCE reminders.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from bisect import bisect_left
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.config import EventConfig, EventTypeRule, config as app_config
from pymongo import ASCENDING

log = logging.getLogger("events")

VALID_EVENT_TYPES = ("FOMC", "CPI", "NFP", "PCE", "OTHER")
VALID_IMPACTS = ("HIGH", "MEDIUM")
VALID_ACTIONS = ("BLOCK", "REDUCE", "WARN")
_ACTION_PRIORITY = {"NONE": 0, "WARN": 1, "REDUCE": 2, "BLOCK": 3}


@dataclass
class MacroEvent:
    id: str
    label: str
    type: str
    impact: str
    timestamp: int  # UTC epoch seconds
    source_url: str = ""
    notes: str = ""
    local_time: Optional[str] = None
    timezone_name: Optional[str] = None

    @property
    def iso_utc(self) -> str:
        return datetime.fromtimestamp(self.timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["iso_utc"] = self.iso_utc
        return d


@dataclass
class EventEvaluation:
    action: str  # "NONE" | "WARN" | "REDUCE" | "BLOCK"
    active_events: List[Dict[str, Any]]
    primary_event: Optional[Dict[str, Any]]
    reason_code: Optional[str] = None
    size_note: Optional[str] = None
    warn_line: Optional[str] = None
    used_legacy_fallback: bool = False

    @property
    def in_window(self) -> bool:
        return self.action != "NONE"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "in_window": self.in_window,
            "reason_code": self.reason_code,
            "size_note": self.size_note,
            "warn_line": self.warn_line,
            "primary_event": self.primary_event,
            "active_events": self.active_events,
            "used_legacy_fallback": self.used_legacy_fallback,
        }


def parse_event_timestamp_utc(raw: Dict[str, Any]) -> int:
    """
    Parse event timestamp into UTC epoch seconds.
    Supports either:
      1) 'timestamp' (epoch int/float, or ISO-8601 UTC string)
      2) 'local_time' (e.g. '2026-03-18 14:00' or '2026-03-18T14:00:00') + 'timezone' (IANA e.g. 'America/New_York')
    """
    tz_name = raw.get("timezone") or raw.get("tz")
    local_str = raw.get("local_time")
    ts_raw = raw.get("timestamp")

    if local_str and tz_name:
        zi = ZoneInfo(str(tz_name).strip())
        dt_naive = datetime.fromisoformat(str(local_str).strip().replace("Z", ""))
        if dt_naive.tzinfo is not None:
            dt_utc = dt_naive.astimezone(timezone.utc)
        else:
            dt_utc = dt_naive.replace(tzinfo=zi).astimezone(timezone.utc)
        return int(dt_utc.timestamp())

    if ts_raw is not None:
        if isinstance(ts_raw, (int, float)):
            val = float(ts_raw)
            if val > 1e12:
                val /= 1000.0
            return int(val)
        s = str(ts_raw).strip()
        if s.isdigit():
            val = float(s)
            if val > 1e12:
                val /= 1000.0
            return int(val)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            zi = ZoneInfo(str(tz_name).strip()) if tz_name else timezone.utc
            dt = dt.replace(tzinfo=zi)
        return int(dt.astimezone(timezone.utc).timestamp())

    raise ValueError(f"Event {raw.get('id', '?')} missing 'timestamp' or ('local_time' + 'timezone')")


def validate_event_dict(raw: Dict[str, Any]) -> MacroEvent:
    if not isinstance(raw, dict):
        raise ValueError("Event entry must be a JSON object")
    ev_id = str(raw.get("id") or "").strip()
    label = str(raw.get("label") or "").strip()
    ev_type = str(raw.get("type") or "").strip().upper()
    impact = str(raw.get("impact") or "").strip().upper()
    if not ev_id:
        raise ValueError("Event missing 'id'")
    if not label:
        raise ValueError(f"Event '{ev_id}' missing 'label'")
    if ev_type not in VALID_EVENT_TYPES:
        raise ValueError(f"Event '{ev_id}' invalid type '{ev_type}' (expected {VALID_EVENT_TYPES})")
    if impact not in VALID_IMPACTS:
        raise ValueError(f"Event '{ev_id}' invalid impact '{impact}' (expected {VALID_IMPACTS})")

    ts_utc = parse_event_timestamp_utc(raw)
    return MacroEvent(
        id=ev_id,
        label=label,
        type=ev_type,
        impact=impact,
        timestamp=ts_utc,
        source_url=str(raw.get("source_url") or "").strip(),
        notes=str(raw.get("notes") or "").strip(),
        local_time=str(raw.get("local_time")).strip() if raw.get("local_time") else None,
        timezone_name=str(raw.get("timezone") or raw.get("tz")).strip() if (raw.get("timezone") or raw.get("tz")) else None,
    )


class EventSource(ABC):
    """Optional fetcher interface for macro-event calendars."""

    @abstractmethod
    def fetch_events(self) -> List[MacroEvent]:
        """Return validated MacroEvent items."""


class ManualJsonEventSource(EventSource):
    """Loads and validates macro events from a local JSON file, hot-reloading on mtime changes."""

    def __init__(self, json_path: str | Path):
        self.path = Path(json_path)
        self._last_mtime: Optional[float] = None

    def exists(self) -> bool:
        return self.path.exists()

    def has_changed(self) -> bool:
        if not self.path.exists():
            return self._last_mtime is not None
        mtime = self.path.stat().st_mtime
        return self._last_mtime is None or mtime != self._last_mtime

    def fetch_events(self) -> List[MacroEvent]:
        if not self.path.exists():
            self._last_mtime = None
            return []
        stat = self.path.stat()
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            raw_list = payload.get("events", [])
        elif isinstance(payload, list):
            raw_list = payload
        else:
            raise ValueError(f"Invalid events JSON root in {self.path}")

        if not isinstance(raw_list, list):
            raise ValueError(f"'events' must be a list in {self.path}")

        events: List[MacroEvent] = []
        seen_ids: set[str] = set()
        for item in raw_list:
            ev = validate_event_dict(item)
            if ev.id in seen_ids:
                raise ValueError(f"Duplicate event id '{ev.id}' in {self.path}")
            seen_ids.add(ev.id)
            events.append(ev)

        events.sort(key=lambda e: e.timestamp)
        self._last_mtime = stat.st_mtime
        return events


class MongoEventSource(EventSource):
    """MongoDB-backed event calendar source (`events` / `dev_events` collection)."""

    def __init__(self, collection: Any):
        self._col = collection
        self.ensure_indexes()

    def ensure_indexes(self) -> None:
        if self._col is None:
            return
        try:
            self._col.create_index("id", unique=True)
            self._col.create_index([("timestamp", ASCENDING)])
        except Exception as e:
            log.debug("MongoEventSource index creation skipped: %s", e)

    def fetch_events(self) -> List[MacroEvent]:
        if self._col is None:
            return []
        raw_docs = list(self._col.find({}, {"_id": 0}).sort("timestamp", ASCENDING))
        events: List[MacroEvent] = []
        seen_ids: set[str] = set()
        for item in raw_docs:
            ev = validate_event_dict(item)
            if ev.id not in seen_ids:
                seen_ids.add(ev.id)
                events.append(ev)
        events.sort(key=lambda e: e.timestamp)
        return events

    def upsert_event(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        ev = validate_event_dict(raw)
        doc: Dict[str, Any] = {
            "id": ev.id,
            "label": ev.label,
            "type": ev.type,
            "impact": ev.impact,
            "timestamp": ev.timestamp,
            "iso_utc": ev.iso_utc,
            "source_url": ev.source_url,
            "notes": ev.notes,
        }
        if ev.local_time:
            doc["local_time"] = ev.local_time
        if ev.timezone_name:
            doc["timezone"] = ev.timezone_name
        self._col.update_one({"id": ev.id}, {"$set": doc}, upsert=True)
        return doc

    def delete_event(self, event_id: str) -> bool:
        res = self._col.delete_one({"id": str(event_id).strip()})
        return bool(getattr(res, "deleted_count", 0) > 0)

    def seed_from_json(self, json_path: str | Path, overwrite: bool = False) -> int:
        loader = ManualJsonEventSource(json_path)
        if not loader.exists():
            return 0
        events = loader.fetch_events()
        if not events:
            return 0
        count = 0
        for ev in events:
            if not overwrite and self._col.find_one({"id": ev.id}) is not None:
                continue
            self.upsert_event({
                "id": ev.id,
                "label": ev.label,
                "type": ev.type,
                "impact": ev.impact,
                "timestamp": ev.timestamp,
                "local_time": ev.local_time,
                "timezone": ev.timezone_name,
                "source_url": ev.source_url,
                "notes": ev.notes,
            })
            count += 1
        return count


def _legacy_nfp_window(ts: int) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Legacy fallback NFP rule: first Friday of month, 12:00-14:30 UTC (only if events.json missing)."""
    dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    if dt.weekday() == 4 and 1 <= dt.day <= 7:
        minutes = dt.hour * 60 + dt.minute
        if (12 * 60) <= minutes <= (14 * 60 + 30):
            day_start = datetime(dt.year, dt.month, dt.day, 13, 30, tzinfo=timezone.utc)
            ev_ts = int(day_start.timestamp())
            return True, {
                "id": f"legacy_nfp_{dt.strftime('%Y_%m_%d')}",
                "label": "NFP (Legacy First-Friday Fallback)",
                "type": "NFP",
                "impact": "HIGH",
                "action": "BLOCK",
                "timestamp": ev_ts,
                "iso_utc": day_start.strftime("%Y-%m-%d %H:%M UTC"),
                "window_start_ts": ev_ts - 90 * 60,
                "window_end_ts": ev_ts + 60 * 60,
                "source_url": "",
                "notes": "Fallback active because events.json is missing",
            }
    return False, None


class EventCalendar:
    """
    Validates, caches, and evaluates macro event windows & reminders.
    Thread-safe / deterministic for both live engine and zero-lookahead backtester.
    """

    def __init__(
        self,
        cfg: Optional[EventConfig] = None,
        source: Optional[EventSource] = None,
        events: Optional[List[MacroEvent]] = None,
        state_store: Optional[Any] = None,
    ):
        self.cfg = cfg or app_config.events
        self.source: Optional[EventSource] = source
        self.state_store = state_store
        if self.source is None and events is None:
            self.source = ManualJsonEventSource(self.cfg.events_file)

        self._events: List[MacroEvent] = []
        self._timestamps: List[int] = []
        self._max_before_sec: int = 0
        self._max_after_sec: int = 0
        self._stale_warned: bool = False
        self._sent_daily_dates: set[str] = set()
        self._sent_reminders: set[Tuple[str, int]] = set()
        self._last_error: Optional[str] = None

        if events is not None:
            self.set_events(events)
        else:
            self.reload(now_ts=int(time.time()))

    def _rule_for(self, ev_type: str) -> EventTypeRule:
        rules = self.cfg.rules or {}
        if ev_type in rules:
            return rules[ev_type]
        return rules.get("OTHER", EventTypeRule(15, 30, "WARN"))

    def _rebuild_index(self) -> None:
        self._events.sort(key=lambda e: e.timestamp)
        self._timestamps = [e.timestamp for e in self._events]
        max_b, max_a = 0, 0
        for ev in self._events:
            r = self._rule_for(ev.type)
            max_b = max(max_b, r.minutes_before * 60)
            max_a = max(max_a, r.minutes_after * 60)
        self._max_before_sec = max_b
        self._max_after_sec = max_a

    def set_events(self, events: List[MacroEvent]) -> None:
        self._events = sorted(events, key=lambda e: e.timestamp)
        self._rebuild_index()

    def reload(self, now_ts: Optional[int] = None) -> bool:
        if self.source is None:
            return False
        try:
            loaded = self.source.fetch_events()
            self._events = loaded
            self._rebuild_index()
            self._last_error = None
            self._stale_warned = False
            self.check_staleness(now_ts=now_ts, log_warning=True)
            log.info("Loaded %d event(s) from calendar source.", len(self._events))
            return True
        except Exception as e:
            self._last_error = str(e)
            log.error("Failed to load event calendar: %s", e)
            return False

    def reload_if_modified(self, now_ts: Optional[int] = None) -> bool:
        if isinstance(self.source, ManualJsonEventSource) and self.source.has_changed():
            return self.reload(now_ts=now_ts)
        return False

    def set_source(self, source: EventSource, now_ts: Optional[int] = None) -> bool:
        self.source = source
        return self.reload(now_ts=now_ts)

    def set_state_store(self, state_store: Any) -> None:
        self.state_store = state_store

    def is_source_missing(self) -> bool:
        return isinstance(self.source, ManualJsonEventSource) and not self.source.exists()

    def is_calendar_stale(self, now_ts: Optional[int] = None) -> bool:
        ts = int(time.time() if now_ts is None else now_ts)
        horizon = ts + max(1, int(self.cfg.stale_warning_days)) * 86400
        lo = bisect_left(self._timestamps, ts)
        return lo >= len(self._timestamps) or self._timestamps[lo] > horizon

    def check_staleness(self, now_ts: Optional[int] = None, log_warning: bool = True) -> bool:
        stale = self.is_calendar_stale(now_ts=now_ts)
        if stale and log_warning and not self._stale_warned:
            self._stale_warned = True
            log.warning(
                "Event calendar may be stale: 0 upcoming events in the next %d days.",
                self.cfg.stale_warning_days,
            )
        return stale

    def evaluate_at(self, ts: int, auto_reload: bool = False) -> EventEvaluation:
        """Evaluate active event windows at UTC epoch second `ts`."""
        if not self.cfg.enabled:
            return EventEvaluation(action="NONE", active_events=[], primary_event=None)

        if auto_reload:
            self.reload_if_modified(now_ts=ts)

        if self.is_source_missing() and self.cfg.nfp_fallback_enabled:
            hit, legacy_ev = _legacy_nfp_window(ts)
            if hit and legacy_ev is not None:
                return EventEvaluation(
                    action="BLOCK",
                    active_events=[legacy_ev],
                    primary_event=legacy_ev,
                    reason_code="EVENT_BLOCK",
                    used_legacy_fallback=True,
                )
            return EventEvaluation(
                action="NONE",
                active_events=[],
                primary_event=None,
                used_legacy_fallback=True,
            )

        if not self._events:
            return EventEvaluation(action="NONE", active_events=[], primary_event=None)

        # Narrow candidate range using binary search on sorted timestamps
        lo = bisect_left(self._timestamps, int(ts) - self._max_after_sec)
        hi = bisect_left(self._timestamps, int(ts) + self._max_before_sec + 1)

        active: List[Dict[str, Any]] = []
        best_action = "NONE"
        primary: Optional[Dict[str, Any]] = None

        for ev in self._events[lo:hi]:
            rule = self._rule_for(ev.type)
            w_start = ev.timestamp - rule.minutes_before * 60
            w_end = ev.timestamp + rule.minutes_after * 60
            if w_start <= ts <= w_end:
                entry = {
                    "id": ev.id,
                    "label": ev.label,
                    "type": ev.type,
                    "impact": ev.impact,
                    "action": rule.action,
                    "timestamp": ev.timestamp,
                    "iso_utc": ev.iso_utc,
                    "window_start_ts": w_start,
                    "window_end_ts": w_end,
                    "minutes_before": rule.minutes_before,
                    "minutes_after": rule.minutes_after,
                    "source_url": ev.source_url,
                    "notes": ev.notes,
                }
                active.append(entry)
                if _ACTION_PRIORITY.get(rule.action, 0) > _ACTION_PRIORITY.get(best_action, 0):
                    best_action = rule.action
                    primary = entry

        if best_action == "BLOCK":
            return EventEvaluation(
                action="BLOCK",
                active_events=active,
                primary_event=primary,
                reason_code="EVENT_BLOCK",
            )
        if best_action == "REDUCE":
            return EventEvaluation(
                action="REDUCE",
                active_events=active,
                primary_event=primary,
                size_note="REDUCED SIZE: half risk",
            )
        if best_action == "WARN":
            lbl = primary["label"] if primary else "Macro event"
            return EventEvaluation(
                action="WARN",
                active_events=active,
                primary_event=primary,
                warn_line=f"⚠️ Event warning: {lbl} ({primary['iso_utc'] if primary else ''})",
            )

        return EventEvaluation(action="NONE", active_events=[], primary_event=None)

    def get_upcoming_events(self, now_ts: Optional[int] = None, days: int = 7) -> List[Dict[str, Any]]:
        ts = int(time.time() if now_ts is None else now_ts)
        end_ts = ts + max(1, int(days)) * 86400
        out: List[Dict[str, Any]] = []
        # Include currently active events even if event timestamp recently passed (within window_end)
        lo = bisect_left(self._timestamps, ts - max(self._max_after_sec, 7200))
        for ev in self._events[lo:]:
            rule = self._rule_for(ev.type)
            w_start = ev.timestamp - rule.minutes_before * 60
            w_end = ev.timestamp + rule.minutes_after * 60
            if w_end < ts:
                continue
            if ev.timestamp > end_ts:
                break
            d = ev.to_dict()
            d.update({
                "action": rule.action,
                "minutes_before": rule.minutes_before,
                "minutes_after": rule.minutes_after,
                "window_start_ts": w_start,
                "window_end_ts": w_end,
                "is_active": w_start <= ts <= w_end,
            })
            out.append(d)
        return out

    def check_notifications(self, now_ts: Optional[int] = None) -> List[str]:
        """
        Return Telegram heads-up messages due at `now_ts` (deduplicated):
        - Daily 06:30 UTC list of the next 24h of events
        - Reminders 60m and 15m before each BLOCK/REDUCE event
        """
        if not self.cfg.enabled:
            return []
        ts = int(time.time() if now_ts is None else now_ts)
        self.reload_if_modified(now_ts=ts)
        messages: List[str] = []

        # 1. Hydrate dedupe sets from shared DB StateStore when connected
        if self.state_store is not None:
            try:
                st = self.state_store.get_state(now_ts=ts)
                ded = st.get("telegram_dedupe") or {}
                for d in ded.get("daily_brief_dates") or []:
                    self._sent_daily_dates.add(str(d))
                for tok in ded.get("event_reminders") or []:
                    if ":" in str(tok):
                        ev_i, rem_m = str(tok).rsplit(":", 1)
                        if rem_m.isdigit():
                            self._sent_reminders.add((ev_i, int(rem_m)))
            except Exception as e:
                log.debug("Could not read telegram_dedupe from StateStore: %s", e)

        dedupe_dirty = False

        # 1. Daily 06:30 UTC digest (within [06:30, 06:45) UTC once per UTC date)
        dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
        date_key = dt_utc.strftime("%Y-%m-%d")
        try:
            bh, bm = [int(p) for p in self.cfg.daily_brief_utc.split(":")]
        except Exception:
            bh, bm = 6, 30
        now_min = dt_utc.hour * 60 + dt_utc.minute
        brief_min = bh * 60 + bm
        if date_key not in self._sent_daily_dates and brief_min <= now_min < (brief_min + 15):
            self._sent_daily_dates.add(date_key)
            dedupe_dirty = True
            next_24h = [e for e in self.get_upcoming_events(now_ts=ts, days=1) if e["timestamp"] >= ts]
            if next_24h:
                lines = [f"📅 MACRO EVENTS NEXT 24H ({date_key} {self.cfg.daily_brief_utc} UTC)"]
                for e in next_24h:
                    lines.append(f"• {e['iso_utc']} | {e['type']} ({e['action']}) — {e['label']}")
                messages.append("\n".join(lines))
            else:
                messages.append(f"📅 MACRO EVENTS NEXT 24H ({date_key} {self.cfg.daily_brief_utc} UTC)\n• No scheduled events in the next 24 hours.")

        # 2. 60-min and 15-min reminders before each BLOCK/REDUCE event
        upcoming_2h = self.get_upcoming_events(now_ts=ts, days=1)
        for ev in upcoming_2h:
            if ev["action"] not in ("BLOCK", "REDUCE"):
                continue
            secs_until = int(ev["timestamp"]) - ts
            if secs_until <= 0:
                continue
            for rem_min in sorted(self.cfg.reminder_minutes, reverse=True):
                rem_sec = int(rem_min) * 60
                # Trigger once when entering [rem_sec - 300, rem_sec]
                if (rem_sec - 300) < secs_until <= rem_sec:
                    key = (str(ev["id"]), int(rem_min))
                    if key not in self._sent_reminders:
                        self._sent_reminders.add(key)
                        dedupe_dirty = True
                        mins_left = max(1, round(secs_until / 60.0))
                        messages.append(
                            f"⏰ EVENT REMINDER ({mins_left}m): {ev['label']} ({ev['type']} / {ev['action']})\n"
                            f"Scheduled: {ev['iso_utc']}\n"
                            f"Window: -{ev['minutes_before']}m / +{ev['minutes_after']}m"
                        )

        if dedupe_dirty and self.state_store is not None:
            try:
                self.state_store.set_telegram_dedupe(
                    daily_brief_dates=list(self._sent_daily_dates),
                    event_reminders=[f"{ev_i}:{rem_m}" for ev_i, rem_m in self._sent_reminders],
                    now_ts=ts,
                )
            except Exception as e:
                log.debug("Could not persist telegram_dedupe to StateStore: %s", e)

        return messages

    def summary_state(self, now_ts: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time() if now_ts is None else now_ts)
        eval_now = self.evaluate_at(ts, auto_reload=True)
        return {
            "enabled": self.cfg.enabled,
            "events_loaded": len(self._events),
            "source_missing": self.is_source_missing(),
            "stale_calendar": self.is_calendar_stale(now_ts=ts),
            "last_error": self._last_error,
            "active_window": eval_now.to_dict(),
            "upcoming_7d": self.get_upcoming_events(now_ts=ts, days=7),
        }
