"""
Latency & Tick-Replay Benchmark for Delta Exchange India Low-Latency Feed.

1. Live WS vs REST comparison:
   Connects to wss://public-socket.india.delta.exchange, logs every tick, and polls
   REST /v2/tickers/{symbol} every --interval-sec (default 60s) for --duration-sec (default 3600s).
   Reports average price difference (points), average timestamp difference (seconds),
   and WS avg/p95 latency + p95 feed age.

2. Recorded-hour tick replay:
   Replays a recorded JSONL tick stream (or generates a 1-hour 3,600-tick stream if --synthetic-hour)
   through PriceFeed + SignalOnlyEngine.run_fast_tick() to verify zone-touch detection within <= 2s.

Usage:
  python Server/latency_benchmark.py --duration-sec 3600 --interval-sec 60 --record-ticks Server/data/ticks_1h.jsonl
  python Server/latency_benchmark.py --replay Server/data/ticks_1h.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.config import AppConfig
from app.delta_client import DeltaClient
from app.price_feed import PriceFeed, normalize_epoch_sec
from app.signal_engine import SignalOnlyEngine
from app.signal_logger import SignalLogger
from app.telegram import TelegramNotifier


async def run_ws_vs_rest_benchmark(
    duration_sec: int = 3600,
    interval_sec: int = 60,
    symbol: str = "BTCUSD",
    record_path: Optional[str] = None,
) -> Dict[str, Any]:
    cfg = AppConfig()
    client = DeltaClient(cfg.delta, paper_mode=True)
    feed = PriceFeed(cfg, client, symbol=symbol)

    recorded: List[Dict[str, Any]] = []
    feed_ages: List[float] = []
    comparisons: List[Dict[str, Any]] = []

    def _on_tick(snap: Dict[str, Any]):
        now = time.time()
        if snap.get("last_update_ts") is not None:
            feed_ages.append(max(0.0, now - float(snap["last_update_ts"])))
        recorded.append({
            "local_ts": now,
            "exchange_ts": snap.get("exchange_ts"),
            "last_price": snap.get("last_price"),
            "bid": snap.get("bid"),
            "ask": snap.get("ask"),
            "mark_price": snap.get("mark_price"),
        })

    feed.set_callbacks(on_tick=_on_tick, tick_throttle_sec=0.0)
    await feed.start()

    try:
        # Wait up to 10s for first WS price
        for _ in range(100):
            if feed.last_price is not None and feed.feed_source == "ws":
                break
            await asyncio.sleep(0.1)

        start = time.monotonic()
        next_sample = start
        while (time.monotonic() - start) < duration_sec:
            now_mono = time.monotonic()
            if now_mono >= next_sample:
                m = feed.get_metrics()
                try:
                    rest = await asyncio.to_thread(client.get_ticker, symbol)
                    rest_px = float(rest.get("close") or rest.get("last_price") or rest.get("mark_price"))
                    rest_ex_ts = normalize_epoch_sec(rest.get("timestamp") or rest.get("time"))
                    ws_px = m.get("last_price")
                    ws_ex_ts = m.get("exchange_ts")
                    if ws_px is not None:
                        diff_pts = abs(float(ws_px) - rest_px)
                        diff_sec = abs(float(ws_ex_ts) - rest_ex_ts) if (ws_ex_ts and rest_ex_ts) else None
                        comparisons.append({
                            "ws_price": ws_px,
                            "rest_price": rest_px,
                            "diff_points": round(diff_pts, 2),
                            "diff_seconds": round(diff_sec, 3) if diff_sec is not None else None,
                            "feed_age_sec": m.get("feed_age_sec"),
                            "ws_p95_ms": m.get("latency_p95_ms"),
                        })
                except Exception as e:
                    print(f"[WARN] REST comparison failed: {e}")
                next_sample += interval_sec
            await asyncio.sleep(0.5)
    finally:
        metrics = feed.get_metrics()
        await feed.stop()

    if record_path and recorded:
        p = Path(record_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as fh:
            for row in recorded:
                fh.write(json.dumps(row) + "\n")

    diff_pts_arr = [c["diff_points"] for c in comparisons]
    diff_sec_arr = [c["diff_seconds"] for c in comparisons if c["diff_seconds"] is not None]
    p95_age = float(np.percentile(feed_ages, 95)) if feed_ages else None

    return {
        "duration_sec": duration_sec,
        "interval_sec": interval_sec,
        "rest_samples": len(comparisons),
        "ws_ticks_recorded": len(recorded),
        "avg_diff_points": round(float(np.mean(diff_pts_arr)), 2) if diff_pts_arr else None,
        "max_diff_points": round(float(np.max(diff_pts_arr)), 2) if diff_pts_arr else None,
        "avg_diff_seconds": round(float(np.mean(diff_sec_arr)), 3) if diff_sec_arr else None,
        "ws_latency_avg_ms": metrics.get("latency_avg_ms"),
        "ws_latency_p95_ms": metrics.get("latency_p95_ms"),
        "p95_feed_age_sec": round(p95_age, 3) if p95_age is not None else None,
        "samples": comparisons,
    }


def replay_ticks_through_fast_path(
    ticks: List[Dict[str, Any]],
    entry_price: float,
    zone: List[float],
    stop_loss: float,
    tp1: float,
    tp2: float,
    direction: str = "LONG",
    entry_order_type: str = "limit",
) -> Dict[str, Any]:
    """
    Replay a sequence of ticks (e.g. 1 hour = 3600 ticks) through PriceFeed + SignalOnlyEngine.run_fast_tick().
    Measures how quickly the fast path detects a zone touch / fill from the crossing tick.
    """
    cfg = AppConfig()
    cfg.strategy.entry_order_type = entry_order_type
    client = DeltaClient(cfg.delta, paper_mode=True)

    class _SilentNotifier(TelegramNotifier):
        def __init__(self):
            super().__init__(min_interval_seconds=0.0)
            self.sent: List[str] = []

        def send_message(self, text: str, timeout: float = 10.0):
            self.sent.append(text)
            return True, "OK"

    with tempfile.TemporaryDirectory() as tmpdir:
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        notifier = _SilentNotifier()
        feed = PriceFeed(cfg, client, notifier=notifier)
        engine = SignalOnlyEngine(cfg, client, logger=logger, notifier=notifier, price_feed=feed)
        engine.btc_product_id = 27
        engine.btc_symbol = "BTCUSD"

        t0 = int(ticks[0]["local_ts"]) if ticks else int(time.time())
        sig = {
            "id": f"replay_{t0}_{direction}",
            "symbol": "BTCUSD",
            "timeframe": "15m",
            "direction": direction.upper(),
            "status": "PENDING_ENTRY",
            "setup_type": "FVG_CHoCH",
            "htf_bias": "BULLISH" if direction.upper() == "LONG" else "BEARISH",
            "regime": "TREND",
            "session": "NEW_YORK",
            "entry_price": float(entry_price),
            "entry_zone": [float(zone[0]), float(zone[1])],
            "entry_touched": False,
            "entry_touched_ts": None,
            "stop_loss": float(stop_loss),
            "tp1": float(tp1),
            "tp2": float(tp2),
            "rr_ratio": 2.0,
            "rr_tp2": 3.0,
            "reason": "Replay test",
            "created_ts": t0,
            "expiry_ts": t0 + 48 * 900,
            "tp1_hit": False,
        }
        logger.upsert_signal(sig)

        first_fill_eligible_ts: Optional[float] = None
        detected_ts: Optional[float] = None
        feed_ages: List[float] = []
        last_eval_ts = -1.0
        is_long = direction.upper() == "LONG"
        penetration = cfg.strategy.limit_fill_ticks * cfg.strategy.tick_size if entry_order_type == "limit" else 0.0

        for tick in ticks:
            ts_local = float(tick["local_ts"])
            ex_ts = tick.get("exchange_ts") or ts_local
            lp = float(tick["last_price"])
            ask = tick.get("ask")
            bid = tick.get("bid")

            ws_frame = {
                "type": "ticker",
                "sy": "BTCUSD",
                "ts": int(float(ex_ts) * 1e6),
                "d": [{
                    "m": str(tick.get("mark_price") or lp),
                    "ohlc": [lp, lp, lp, lp],
                    "q": [
                        str(ask if ask is not None else lp + 0.5),
                        "100",
                        str(bid if bid is not None else lp - 0.5),
                        "100",
                        None,
                    ],
                }],
            }
            feed.ingest_ws_message(ws_frame, local_ts=ts_local)
            age = feed.feed_age_sec(now_ts=ts_local)
            if age is not None:
                feed_ages.append(age)

            fill_ref = float(ask if (is_long and ask is not None) else (bid if (not is_long and bid is not None) else lp))
            if first_fill_eligible_ts is None:
                if entry_order_type == "limit":
                    eligible = (fill_ref <= entry_price - penetration) if is_long else (fill_ref >= entry_price + penetration)
                else:
                    eligible = (fill_ref <= zone[1]) if is_long else (fill_ref >= zone[0])
                if eligible:
                    first_fill_eligible_ts = ts_local

            # Simulate 1-Hz fast-path throttle
            if (ts_local - last_eval_ts) >= 1.0:
                last_eval_ts = ts_local
                res = engine.run_fast_tick(now_ts=int(ts_local))
                if detected_ts is None and res.get("event") == "ENTRY_TOUCHED":
                    detected_ts = ts_local

        detection_delay = (detected_ts - first_fill_eligible_ts) if (detected_ts is not None and first_fill_eligible_ts is not None) else None
        p95_age = float(np.percentile(feed_ages, 95)) if feed_ages else 0.0
        return {
            "ticks_replayed": len(ticks),
            "first_fill_eligible_ts": first_fill_eligible_ts,
            "detected_ts": detected_ts,
            "detection_delay_sec": round(detection_delay, 3) if detection_delay is not None else None,
            "p95_feed_age_sec": round(p95_age, 3),
            "telegram_alerts": notifier.sent,
            "final_signal": logger.get_latest_signal(),
        }


def build_synthetic_hour_ticks(base_ts: int = 1797000000, start_price: float = 48000.0) -> List[Dict[str, Any]]:
    """Generate 3,600 1-second ticks: approach -> zone touch/fill at t=1800 -> rally to TP1/TP2."""
    ticks: List[Dict[str, Any]] = []
    for sec in range(3600):
        ts = base_ts + sec
        if sec < 1790:
            px = start_price - (sec / 1790.0) * 180.0  # 48000 -> 47820
        elif sec < 1820:
            px = 47820.0 - ((sec - 1790) / 30.0) * 120.0  # crosses 47750 down to 47700
        else:
            px = 47700.0 + ((sec - 1820) / 1780.0) * 900.0  # rallies to 48600
        px = round(px * 2.0) / 2.0
        ticks.append({
            "local_ts": float(ts) + 0.15,
            "exchange_ts": float(ts),
            "last_price": px,
            "bid": px - 0.5,
            "ask": px,
            "mark_price": px,
        })
    return ticks


def main():
    parser = argparse.ArgumentParser(description="Delta WS vs REST Latency & Tick-Replay Benchmark")
    parser.add_argument("--duration-sec", type=int, default=60, help="Live comparison duration in seconds (3600 for 1h)")
    parser.add_argument("--interval-sec", type=int, default=15, help="REST comparison interval in seconds (60 for 1m)")
    parser.add_argument("--symbol", default="BTCUSD")
    parser.add_argument("--record-ticks", default="", help="Optional JSONL path to save recorded WS ticks")
    parser.add_argument("--replay", default="", help="Replay a recorded JSONL tick file instead of live capture")
    parser.add_argument("--synthetic-hour", action="store_true", help="Run 3,600-tick synthetic 1-hour replay test")
    args = parser.parse_args()

    if args.replay:
        rows = [json.loads(line) for line in Path(args.replay).read_text(encoding="utf-8").splitlines() if line.strip()]
        prices = [float(r["last_price"]) for r in rows if r.get("last_price")]
        mid = float(np.median(prices))
        res = replay_ticks_through_fast_path(
            rows,
            entry_price=mid,
            zone=[mid - 30.0, mid + 30.0],
            stop_loss=mid - 250.0,
            tp1=mid + 500.0,
            tp2=mid + 750.0,
        )
        print(json.dumps(res, indent=2))
        return

    if args.synthetic_hour:
        ticks = build_synthetic_hour_ticks()
        res = replay_ticks_through_fast_path(
            ticks,
            entry_price=47750.0,
            zone=[47720.0, 47780.0],
            stop_loss=47500.0,
            tp1=48250.0,
            tp2=48500.0,
        )
        print(json.dumps(res, indent=2))
        return

    report = asyncio.run(
        run_ws_vs_rest_benchmark(
            duration_sec=args.duration_sec,
            interval_sec=args.interval_sec,
            symbol=args.symbol,
            record_path=args.record_ticks or None,
        )
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
