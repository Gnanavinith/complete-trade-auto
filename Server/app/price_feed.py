"""
Single Price Source of Truth + Async Delta Exchange India Public WebSocket Feed.

- Subscribes to public channels on wss://public-socket.india.delta.exchange:
  ticker (BTCUSD), candlestick_15m (BTCUSD), mark_price (MARK:BTCUSD).
- Measures exchange_ts vs local receive time (avg / p95 ms) and feed age.
- Heartbeat monitor + exponential backoff reconnect + re-subscribe + REST fallback
  if socket is down > 10s (logs fallback & sends one Telegram warning per outage).
- Maintains closed-candle caches for 15m, 1h, and 4h (REST warmup + WS updates + gap fill).
- Exposes last_price, bid, ask, mark_price, last_update_ts with zero hardcoded fallbacks.
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import threading
import time
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional

import numpy as np
import pandas as pd
import websockets

from app.config import AppConfig, config as app_config

log = logging.getLogger("price_feed")

_RES_SECS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}


def normalize_epoch_sec(ts: Any) -> Optional[float]:
    """Normalize Delta timestamp (seconds, milliseconds, or microseconds) to epoch seconds."""
    if ts is None:
        return None
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(val) or val <= 0:
        return None
    if val > 1e14:  # microseconds
        return val / 1e6
    if val > 1e11:  # milliseconds
        return val / 1e3
    return val


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if np.isfinite(f) and f > 0 else None
    except (TypeError, ValueError):
        return None


def _to_float_signed(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


class PriceFeed:
    """
    Thread-safe / asyncio-friendly single source of truth for BTC market prices,
    feed latency metrics, and cached 15m/1h/4h candles.
    """

    def __init__(
        self,
        cfg: Optional[AppConfig] = None,
        client: Any = None,
        notifier: Any = None,
        symbol: Optional[str] = None,
    ):
        self.cfg = cfg or app_config
        self.client = client
        self.notifier = notifier
        self.symbol = symbol or self.cfg.strategy.symbol or "BTCUSD"

        self.ws_url: str = getattr(self.cfg.delta, "ws_url", "wss://public-socket.india.delta.exchange")
        self.heartbeat_timeout_sec: float = float(getattr(self.cfg.delta, "ws_heartbeat_timeout_sec", 35.0))
        self.rest_fallback_sec: float = float(getattr(self.cfg.delta, "ws_rest_fallback_sec", 10.0))
        self.stale_threshold_sec: float = float(getattr(self.cfg.delta, "feed_stale_sec", 5.0))

        self._lock = threading.RLock()

        # Single source of truth price fields (no hardcoded fallback)
        self.last_price: Optional[float] = None
        self.bid: Optional[float] = None
        self.ask: Optional[float] = None
        self.mark_price: Optional[float] = None
        self.open_interest: Optional[float] = None
        self.funding_rate: Optional[float] = None  # Delta percentage units (e.g. 0.05 = 0.05%)
        self._oi_history: Deque[tuple[float, float]] = deque(maxlen=2000)
        self._oi_sample_interval_sec: float = 5.0
        self.last_update_ts: Optional[float] = None
        self.exchange_ts: Optional[float] = None
        self.feed_source: str = "none"

        # Socket / fallback health
        self.ws_connected: bool = False
        self.ws_connect_count: int = 0
        self.ws_reconnect_count: int = 0
        self.last_ws_recv_ts: Optional[float] = None
        self.last_heartbeat_ts: Optional[float] = None
        self.ws_down_since_ts: Optional[float] = None
        self.rest_fallback_active: bool = False
        self._outage_warned: bool = False

        # Latency telemetry (ms)
        self._latency_ms: Deque[float] = deque(maxlen=500)
        self._ws_messages_total: int = 0

        # Candle cache & candle-close tracking
        self._candles: Dict[str, pd.DataFrame] = {}
        self._forming_15m_candle: Optional[Dict[str, Any]] = None
        self._last_closed_15m_ts: Optional[int] = None

        # Async lifecycle & callbacks
        self._running: bool = False
        self._ws_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._active_ws: Any = None
        self._on_tick_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None] | None]] = None
        self._on_candle_close_cb: Optional[Callable[[int], Awaitable[None] | None]] = None
        self._last_tick_dispatch_mono: float = 0.0
        self._tick_throttle_sec: float = 1.0

    def set_callbacks(
        self,
        on_tick: Optional[Callable[[Dict[str, Any]], Awaitable[None] | None]] = None,
        on_candle_close: Optional[Callable[[int], Awaitable[None] | None]] = None,
        tick_throttle_sec: float = 1.0,
    ) -> None:
        self._on_tick_cb = on_tick
        self._on_candle_close_cb = on_candle_close
        self._tick_throttle_sec = max(0.0, float(tick_throttle_sec))

    # ------------------------------------------------------------------
    # Price & Metrics Accessors
    # ------------------------------------------------------------------

    def feed_age_sec(self, now_ts: Optional[float] = None) -> Optional[float]:
        with self._lock:
            if self.last_update_ts is None:
                return None
            now = time.time() if now_ts is None else float(now_ts)
            return max(0.0, now - self.last_update_ts)

    def is_stale(self, now_ts: Optional[float] = None) -> bool:
        age = self.feed_age_sec(now_ts)
        if age is None:
            return True
        return age > self.stale_threshold_sec

    def get_latency_stats(self) -> Dict[str, Any]:
        with self._lock:
            samples = list(self._latency_ms)
        if not samples:
            return {"avg_ms": None, "p95_ms": None, "samples": 0}
        arr = np.asarray(samples, dtype=float)
        return {
            "avg_ms": round(float(np.mean(arr)), 2),
            "p95_ms": round(float(np.percentile(arr, 95)), 2),
            "samples": len(samples),
        }

    def _record_oi_locked(self, oi_val: Optional[float], ts_sec: float) -> None:
        if oi_val is None or oi_val <= 0:
            return
        val = float(oi_val)
        ts = float(ts_sec)
        self.open_interest = val
        # Sample at >= 5s intervals so maxlen=2000 retains ~2.78h (>2h) even at high WS tick rates
        if not self._oi_history or (ts - self._oi_history[-1][0]) >= self._oi_sample_interval_sec:
            self._oi_history.append((ts, val))
        elif ts >= self._oi_history[-1][0]:
            # Update current 5s bucket's latest value without consuming extra deque slots
            self._oi_history[-1] = (self._oi_history[-1][0], val)
        cutoff = ts - 10800.0  # keep up to 3h buffer (>2h required) for 1h rolling lookback
        while len(self._oi_history) > 2 and self._oi_history[0][0] < cutoff:
            self._oi_history.popleft()

    def get_oi_change_1h_pct(self, now_ts: Optional[float] = None, window_sec: int = 3600) -> Optional[float]:
        """Compute % change in open interest over ~1 hour if >= 50 min of history exists."""
        with self._lock:
            if self.open_interest is None or len(self._oi_history) < 2:
                return None
            now = float(self.last_update_ts or time.time()) if now_ts is None else float(now_ts)
            oldest_ts, oldest_oi = self._oi_history[0]
            if (now - oldest_ts) < max(300.0, window_sec * 0.75):
                return None
            target_ts = now - float(window_sec)
            ref_oi = oldest_oi
            for ts_i, oi_i in self._oi_history:
                if ts_i <= target_ts:
                    ref_oi = oi_i
                else:
                    break
            if ref_oi <= 0:
                return None
            return ((self.open_interest - ref_oi) / ref_oi) * 100.0

    def get_metrics(self, now_ts: Optional[float] = None) -> Dict[str, Any]:
        with self._lock:
            now = time.time() if now_ts is None else float(now_ts)
            age = max(0.0, now - self.last_update_ts) if self.last_update_ts is not None else None
            stale = age is None or age > self.stale_threshold_sec
            lat = self.get_latency_stats()
            if stale:
                feed_status = "STALE FEED"
            elif self.rest_fallback_active:
                feed_status = "REST FALLBACK"
            else:
                feed_status = "LIVE"
            return {
                "symbol": self.symbol,
                "last_price": self.last_price,
                "bid": self.bid,
                "ask": self.ask,
                "mark_price": self.mark_price,
                "open_interest": self.open_interest,
                "oi_change_1h_pct": round(self.get_oi_change_1h_pct(now), 3) if self.get_oi_change_1h_pct(now) is not None else None,
                "funding_rate": self.funding_rate,
                "last_update_ts": round(self.last_update_ts, 3) if self.last_update_ts is not None else None,
                "exchange_ts": round(self.exchange_ts, 3) if self.exchange_ts is not None else None,
                "feed_age_sec": round(age, 3) if age is not None else None,
                "stale_threshold_sec": self.stale_threshold_sec,
                "is_stale": stale,
                "feed_status": feed_status,
                "feed_source": self.feed_source,
                "ws_connected": self.ws_connected,
                "rest_fallback_active": self.rest_fallback_active,
                "ws_reconnect_count": self.ws_reconnect_count,
                "ws_messages_total": self._ws_messages_total,
                "latency_avg_ms": lat["avg_ms"],
                "latency_p95_ms": lat["p95_ms"],
                "latency_samples": lat["samples"],
            }

    # ------------------------------------------------------------------
    # Message Ingestion (Pure & Deterministic for Live + Replay Tests)
    # ------------------------------------------------------------------

    def _record_latency(self, ex_ts_sec: Optional[float], local_recv_ts: float, msg_type: str) -> Optional[float]:
        if ex_ts_sec is None:
            return None
        diff_ms = max(0.0, (local_recv_ts - ex_ts_sec) * 1000.0)
        self._latency_ms.append(diff_ms)
        log.debug("WS latency [%s]: %.1f ms (ex=%.3f local=%.3f)", msg_type, diff_ms, ex_ts_sec, local_recv_ts)
        if diff_ms > 2000.0:
            log.warning("High WS message latency [%s]: %.1f ms", msg_type, diff_ms)
        return diff_ms

    def _build_tick_snapshot_locked(self) -> Dict[str, Any]:
        return {
            "last_price": self.last_price,
            "bid": self.bid,
            "ask": self.ask,
            "mark_price": self.mark_price,
            "last_update_ts": self.last_update_ts,
            "exchange_ts": self.exchange_ts,
            "feed_source": self.feed_source,
        }

    def ingest_ws_message(self, data: Dict[str, Any], local_ts: Optional[float] = None) -> Dict[str, Any]:
        """
        Parse and ingest a single Delta Exchange WebSocket JSON message.
        Returns metadata describing what updated:
          {"price_updated": bool, "closed_candle_ts": Optional[int], "type": str}
        """
        now = time.time() if local_ts is None else float(local_ts)
        msg_type = str(data.get("type") or "")
        price_updated = False
        closed_candle_ts: Optional[int] = None

        with self._lock:
            self._ws_messages_total += 1
            self.last_ws_recv_ts = now
            self.ws_down_since_ts = None
            if self.rest_fallback_active:
                log.info("Delta WebSocket recovered; leaving REST fallback mode.")
            self.rest_fallback_active = False
            self._outage_warned = False

            if msg_type == "heartbeat":
                self.last_heartbeat_ts = now
                return {"price_updated": False, "closed_candle_ts": None, "type": msg_type}

            if msg_type in ("subscriptions", "error"):
                if msg_type == "error":
                    log.warning("Delta WS error frame: %s", data)
                return {"price_updated": False, "closed_candle_ts": None, "type": msg_type}

            ex_ts = normalize_epoch_sec(data.get("ts") or data.get("timestamp") or data.get("last_updated"))

            # 1. ticker / v2/ticker
            if msg_type in ("ticker", "v2/ticker"):
                # Compact public-socket format: {"d": [{"m": ..., "ohlc": [o,h,l,c], "q": [ask, ask_sz, bid, bid_sz, ...]}], "ts": ...}
                d_list = data.get("d")
                item = d_list[0] if isinstance(d_list, list) and d_list else data
                quotes = item.get("quotes") if isinstance(item.get("quotes"), dict) else {}

                ask_val = _to_float(quotes.get("best_ask"))
                bid_val = _to_float(quotes.get("best_bid"))
                q_arr = item.get("q")
                if isinstance(q_arr, (list, tuple)) and len(q_arr) >= 4:
                    ask_val = ask_val or _to_float(q_arr[0])
                    bid_val = bid_val or _to_float(q_arr[2])

                mark_val = _to_float(item.get("mark_price") or item.get("m") or data.get("mark_price"))
                last_val = _to_float(item.get("close") or item.get("last_price") or data.get("close") or data.get("last_price"))
                ohlc = item.get("ohlc")
                if last_val is None and isinstance(ohlc, (list, tuple)) and len(ohlc) >= 4:
                    last_val = _to_float(ohlc[3])
                if last_val is None and bid_val is not None and ask_val is not None:
                    last_val = round((bid_val + ask_val) / 2.0, 2)
                if last_val is None:
                    last_val = mark_val

                if bid_val is not None:
                    self.bid = bid_val
                if ask_val is not None:
                    self.ask = ask_val
                if mark_val is not None:
                    self.mark_price = mark_val
                oi_arr = item.get("oi")
                oi_val = None
                if isinstance(oi_arr, (list, tuple)) and oi_arr:
                    oi_val = _to_float(oi_arr[0])
                else:
                    oi_val = _to_float(item.get("oi_contracts") or item.get("oi"))
                if oi_val is not None:
                    self._record_oi_locked(oi_val, ex_ts or now)
                fr_val = _to_float_signed(item.get("funding_rate") or data.get("funding_rate"))
                if fr_val is not None:
                    self.funding_rate = fr_val
                if last_val is not None:
                    self.last_price = last_val
                    price_updated = True

                if price_updated or mark_val is not None or bid_val is not None or ask_val is not None:
                    self.last_update_ts = now
                    if ex_ts is not None:
                        self.exchange_ts = ex_ts
                        self._record_latency(ex_ts, now, msg_type)
                    self.feed_source = "ws"

            # 2. mark_price channel (MARK:BTCUSD)
            elif msg_type == "mark_price":
                mark_val = _to_float(data.get("p") or data.get("price") or data.get("mark_price"))
                bid_val = _to_float(data.get("best_bid"))
                ask_val = _to_float(data.get("best_ask"))
                if bid_val is not None:
                    self.bid = bid_val
                if ask_val is not None:
                    self.ask = ask_val
                if mark_val is not None:
                    self.mark_price = mark_val
                    if self.last_price is None:
                        self.last_price = mark_val
                    self.last_update_ts = now
                    if ex_ts is not None:
                        self.exchange_ts = ex_ts
                        self._record_latency(ex_ts, now, msg_type)
                    self.feed_source = "ws"
                    price_updated = True

            # 3. l1_orderbook (if subscribed on socket.india.delta.exchange)
            elif msg_type == "l1_orderbook":
                bid_val = _to_float(data.get("best_bid"))
                ask_val = _to_float(data.get("best_ask"))
                if bid_val is not None:
                    self.bid = bid_val
                if ask_val is not None:
                    self.ask = ask_val
                if bid_val is not None or ask_val is not None:
                    self.last_update_ts = now
                    if ex_ts is not None:
                        self.exchange_ts = ex_ts
                        self._record_latency(ex_ts, now, msg_type)
                    self.feed_source = "ws"
                    price_updated = True

            # 4. candlestick_15m (real-time candle + close detection)
            elif msg_type.startswith("candlestick_"):
                c_val = _to_float(data.get("c") if "c" in data else data.get("close"))
                o_val = _to_float(data.get("o") if "o" in data else data.get("open"))
                h_val = _to_float(data.get("h") if "h" in data else data.get("high"))
                l_val = _to_float(data.get("l") if "l" in data else data.get("low"))
                v_raw = data.get("v") if "v" in data else data.get("volume")
                v_val = float(v_raw) if v_raw is not None else 0.0
                cst_sec = normalize_epoch_sec(data.get("cst") or data.get("candle_start_time"))

                if c_val is not None:
                    self.last_price = c_val
                    self.last_update_ts = now
                    if ex_ts is not None:
                        self.exchange_ts = ex_ts
                        self._record_latency(ex_ts, now, msg_type)
                    self.feed_source = "ws"
                    price_updated = True

                if cst_sec is not None and None not in (o_val, h_val, l_val, c_val):
                    cst_int = int(cst_sec)
                    bar_row = {
                        "time": cst_int,
                        "open": float(o_val),
                        "high": float(h_val),
                        "low": float(l_val),
                        "close": float(c_val),
                        "volume": float(v_val),
                    }
                    prev = self._forming_15m_candle
                    if prev is not None and cst_int > int(prev["time"]):
                        # Previous 15m candle just closed!
                        self._upsert_candle_locked("15m", prev)
                        closed_candle_ts = int(prev["time"])
                        self._last_closed_15m_ts = closed_candle_ts
                    self._forming_15m_candle = bar_row
                    self._upsert_candle_locked("15m", bar_row)

        return {
            "price_updated": price_updated,
            "closed_candle_ts": closed_candle_ts,
            "type": msg_type,
        }

    def ingest_rest_ticker(self, ticker: Dict[str, Any], local_ts: Optional[float] = None) -> bool:
        """Ingest a REST /v2/tickers/{symbol} payload as fallback or test price update."""
        if not isinstance(ticker, dict):
            return False
        now = time.time() if local_ts is None else float(local_ts)
        quotes = ticker.get("quotes") if isinstance(ticker.get("quotes"), dict) else {}
        bid_val = _to_float(quotes.get("best_bid") or ticker.get("best_bid"))
        ask_val = _to_float(quotes.get("best_ask") or ticker.get("best_ask"))
        mark_val = _to_float(ticker.get("mark_price"))
        last_val = _to_float(ticker.get("close") or ticker.get("last_price") or ticker.get("spot_price") or mark_val)
        oi_val = _to_float(ticker.get("oi_contracts") or ticker.get("oi"))
        fr_val = _to_float_signed(ticker.get("funding_rate"))
        ex_ts = normalize_epoch_sec(ticker.get("timestamp") or ticker.get("time"))

        if last_val is None and mark_val is None and bid_val is None and ask_val is None:
            return False

        with self._lock:
            if bid_val is not None:
                self.bid = bid_val
            if ask_val is not None:
                self.ask = ask_val
            if mark_val is not None:
                self.mark_price = mark_val
            if oi_val is not None:
                self._record_oi_locked(oi_val, ex_ts or now)
            if fr_val is not None:
                self.funding_rate = fr_val
            if last_val is not None:
                self.last_price = last_val
            elif mark_val is not None:
                self.last_price = mark_val
            self.last_update_ts = now
            if ex_ts is not None:
                self.exchange_ts = ex_ts
                self._record_latency(ex_ts, now, "rest_ticker")
            self.feed_source = "rest_fallback"
        return True

    def refresh_derivatives_metrics(self, now_ts: Optional[float] = None) -> None:
        """Fetch optional funding_rate and open_interest from REST ticker without altering WS feed_source."""
        if self.client is None:
            return
        try:
            ticker = self.client.get_ticker(self.symbol)
            if not isinstance(ticker, dict):
                return
            now = time.time() if now_ts is None else float(now_ts)
            oi_val = _to_float(ticker.get("oi_contracts") or ticker.get("oi"))
            fr_val = _to_float_signed(ticker.get("funding_rate"))
            ex_ts = normalize_epoch_sec(ticker.get("timestamp") or ticker.get("time"))
            with self._lock:
                if oi_val is not None:
                    self._record_oi_locked(oi_val, ex_ts or now)
                if fr_val is not None:
                    self.funding_rate = fr_val
        except Exception as e:
            log.debug("Optional derivatives ticker refresh skipped: %s", e)

    # ------------------------------------------------------------------
    # Candle Cache (REST Warmup + Gap Fill + Closed-Only Slicing)
    # ------------------------------------------------------------------

    def _upsert_candle_locked(self, resolution: str, row: Dict[str, Any]) -> None:
        df = self._candles.get(resolution)
        t_val = int(row["time"])
        if df is None or df.empty:
            self._candles[resolution] = pd.DataFrame([row])
            return
        mask = df["time"].astype(int) == t_val
        if mask.any():
            idx = df.index[mask][0]
            for col in ("open", "high", "low", "close", "volume"):
                df.at[idx, col] = float(row[col])
        else:
            df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
            df = df.sort_values("time").drop_duplicates(subset=["time"], keep="last").reset_index(drop=True)
            if len(df) > 400:
                df = df.iloc[-400:].reset_index(drop=True)
            self._candles[resolution] = df

    def set_candle_cache(self, resolution: str, df: pd.DataFrame) -> None:
        if df is None or df.empty:
            return
        clean = df.copy()
        if "time" in clean.columns:
            clean["time"] = pd.to_numeric(clean["time"], errors="coerce")
            clean = clean.dropna(subset=["time"]).sort_values("time").drop_duplicates(subset=["time"], keep="last").reset_index(drop=True)
            clean["time"] = clean["time"].astype("int64")
        with self._lock:
            self._candles[resolution] = clean

    def warmup_candles(self) -> Dict[str, int]:
        """Warm up 15m, 1h, and 4h candle caches from Delta REST history."""
        if self.client is None:
            return {}
        counts: Dict[str, int] = {}
        for res, lim in (("15m", 250), ("1h", 150), ("4h", 100)):
            try:
                df = self.client.get_candles(symbol=self.symbol, resolution=res, limit=lim)
                if df is not None and not df.empty:
                    self.set_candle_cache(res, df)
                    counts[res] = len(df)
                else:
                    counts[res] = 0
            except Exception as e:
                log.warning("Failed to warm up %s candles via REST: %s", res, e)
                counts[res] = 0
        return counts

    def ensure_candles_fresh(self, now_ts: Optional[float] = None) -> None:
        """Fill any candle gaps via REST if cache is empty or behind the last closed boundary."""
        if self.client is None:
            return
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            df_15m = self._candles.get("15m")
            df_1h = self._candles.get("1h")
            df_4h = self._candles.get("4h")

        expected_15m_closed = ((now // 900) - 1) * 900
        need_15m = df_15m is None or df_15m.empty or int(df_15m["time"].iloc[-1]) < expected_15m_closed - 900
        if need_15m:
            try:
                fresh = self.client.get_candles(symbol=self.symbol, resolution="15m", limit=250)
                if fresh is not None and not fresh.empty:
                    self.set_candle_cache("15m", fresh)
            except Exception as e:
                log.warning("15m candle gap-fill failed: %s", e)

        expected_1h_closed = ((now // 3600) - 1) * 3600
        need_1h = df_1h is None or df_1h.empty or int(df_1h["time"].iloc[-1]) < expected_1h_closed
        if need_1h:
            try:
                fresh_1h = self.client.get_candles(symbol=self.symbol, resolution="1h", limit=150)
                if fresh_1h is not None and not fresh_1h.empty:
                    self.set_candle_cache("1h", fresh_1h)
            except Exception as e:
                log.warning("1h candle gap-fill failed: %s", e)

        expected_4h_closed = ((now // 14400) - 1) * 14400
        need_4h = df_4h is None or df_4h.empty or int(df_4h["time"].iloc[-1]) < expected_4h_closed
        if need_4h:
            try:
                fresh_4h = self.client.get_candles(symbol=self.symbol, resolution="4h", limit=100)
                if fresh_4h is not None and not fresh_4h.empty:
                    self.set_candle_cache("4h", fresh_4h)
            except Exception as e:
                log.warning("4h candle gap-fill failed: %s", e)

    def get_closed_candles(self, resolution: str, now_ts: Optional[float] = None) -> pd.DataFrame:
        """
        Return a copy of cached candles strictly closed as of now_ts
        (i.e. bar_start_time + bar_secs <= now_ts).
        """
        now = float(time.time() if now_ts is None else now_ts)
        bar_secs = _RES_SECS.get(resolution, 900)
        with self._lock:
            df = self._candles.get(resolution)
            if df is None or df.empty:
                return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
            if "time" not in df.columns:
                return df.copy()
            times = pd.to_numeric(df["time"], errors="coerce")
            # Normalize ms/us just in case
            if not times.empty and times.max() > 1e12:
                times = times // 1000
            closed_mask = (times + bar_secs) <= now
            return df.loc[closed_mask].copy().reset_index(drop=True)

    # ------------------------------------------------------------------
    # Async WebSocket Runner, Heartbeat Monitor, & REST Fallback
    # ------------------------------------------------------------------

    def _build_subscribe_payload(self) -> Dict[str, Any]:
        # public-socket.india.delta.exchange uses "ticker"; socket.india.delta.exchange uses "v2/ticker" + "l1_orderbook"
        if "public-socket" in self.ws_url:
            channels = [
                {"name": "ticker", "symbols": [self.symbol]},
                {"name": "candlestick_15m", "symbols": [self.symbol]},
                {"name": "mark_price", "symbols": [f"MARK:{self.symbol}"]},
            ]
        else:
            channels = [
                {"name": "v2/ticker", "symbols": [self.symbol]},
                {"name": "l1_orderbook", "symbols": [self.symbol]},
                {"name": "candlestick_15m", "symbols": [self.symbol]},
                {"name": "mark_price", "symbols": [f"MARK:{self.symbol}"]},
            ]
        return {"type": "subscribe", "payload": {"channels": channels}}

    async def _invoke_cb(self, cb: Optional[Callable[..., Any]], *args: Any) -> None:
        if cb is None:
            return
        try:
            res = cb(*args)
            if asyncio.iscoroutine(res):
                await res
        except Exception as e:
            log.error("PriceFeed callback error: %s", e)

    async def _maybe_dispatch_tick(self) -> None:
        if self._on_tick_cb is None:
            return
        now_mono = time.monotonic()
        if (now_mono - self._last_tick_dispatch_mono) < self._tick_throttle_sec:
            return
        self._last_tick_dispatch_mono = now_mono
        with self._lock:
            snap = self._build_tick_snapshot_locked()
        await self._invoke_cb(self._on_tick_cb, snap)

    async def _ws_loop(self) -> None:
        backoff = 1.0
        while self._running:
            try:
                log.info("Connecting to Delta WebSocket: %s (symbol=%s)", self.ws_url, self.symbol)
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=20.0,
                    ping_timeout=10.0,
                    close_timeout=5.0,
                ) as ws:
                    self._active_ws = ws
                    with self._lock:
                        self.ws_connected = True
                        self.ws_connect_count += 1
                        if self.ws_connect_count > 1:
                            self.ws_reconnect_count += 1
                        self.ws_down_since_ts = None
                        self.last_ws_recv_ts = time.time()

                    await ws.send(json.dumps({"type": "enable_heartbeat"}))
                    await ws.send(json.dumps(self._build_subscribe_payload()))
                    log.info("Subscribed Delta WS channels on %s", self.ws_url)
                    backoff = 1.0

                    # Fill any candle gaps after reconnect
                    if self.ws_connect_count > 1 and self.client is not None:
                        await asyncio.to_thread(self.ensure_candles_fresh)

                    while self._running:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=self.heartbeat_timeout_sec)
                        except asyncio.TimeoutError:
                            log.warning(
                                "Delta WS heartbeat/data timeout (> %.1fs); reconnecting...",
                                self.heartbeat_timeout_sec,
                            )
                            break

                        try:
                            data = json.loads(raw)
                        except Exception:
                            continue

                        outcome = self.ingest_ws_message(data)
                        if outcome.get("closed_candle_ts") is not None:
                            await self._invoke_cb(self._on_candle_close_cb, outcome["closed_candle_ts"])
                        if outcome.get("price_updated"):
                            await self._maybe_dispatch_tick()

            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning("Delta WS connection error: %s", e)
            finally:
                self._active_ws = None
                with self._lock:
                    self.ws_connected = False
                    if self.ws_down_since_ts is None:
                        self.ws_down_since_ts = time.time()

            if not self._running:
                break

            log.info("Reconnecting Delta WS in %.1fs...", backoff)
            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                break
            backoff = min(30.0, backoff * 2.0)

    def _warn_rest_fallback_once(self, down_secs: float) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.send_message(
                f"⚠️ Delta WebSocket down for {down_secs:.0f}s — switched to REST ticker fallback."
            )
        except Exception as e:
            log.warning("Failed to send REST fallback Telegram warning: %s", e)

    async def _watchdog_loop(self) -> None:
        """Monitor WS outage > rest_fallback_sec (10s) and poll REST ticker while down."""
        while self._running:
            try:
                await asyncio.sleep(1.0)
                now = time.time()
                with self._lock:
                    ws_up = self.ws_connected
                    last_recv = self.last_ws_recv_ts
                    down_since = self.ws_down_since_ts
                    already_warned = self._outage_warned

                down_duration = 0.0
                if not ws_up and down_since is not None:
                    down_duration = now - down_since
                elif last_recv is not None and (now - last_recv) > self.rest_fallback_sec:
                    down_duration = now - last_recv

                if down_duration > self.rest_fallback_sec and self.client is not None:
                    if not self.rest_fallback_active:
                        log.warning(
                            "Delta WS down > %.1fs (%.1fs); activating REST ticker fallback.",
                            self.rest_fallback_sec,
                            down_duration,
                        )
                    with self._lock:
                        self.rest_fallback_active = True
                        should_warn = not already_warned
                        if should_warn:
                            self._outage_warned = True

                    if should_warn:
                        await asyncio.to_thread(self._warn_rest_fallback_once, down_duration)

                    try:
                        ticker = await asyncio.to_thread(self.client.get_ticker, self.symbol)
                        if self.ingest_rest_ticker(ticker):
                            await self._maybe_dispatch_tick()
                    except Exception as e:
                        log.warning("REST fallback ticker fetch failed: %s", e)

            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning("Watchdog loop error: %s", e)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        with self._lock:
            self.ws_down_since_ts = time.time()
        await asyncio.to_thread(self.warmup_candles)
        self._ws_task = asyncio.create_task(self._ws_loop(), name="delta_ws_feed")
        self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name="delta_ws_watchdog")

    async def stop(self) -> None:
        self._running = False
        for t in (self._ws_task, self._watchdog_task):
            if t is not None and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self._ws_task = None
        self._watchdog_task = None
        if self._active_ws is not None:
            try:
                await self._active_ws.close()
            except Exception:
                pass
            self._active_ws = None
