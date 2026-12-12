"""
Tests for Low-Latency Delta WebSocket Feed, Two-Speed Engine Loop,
Limit-Order Plan Alerts, Chase Protection, Stale Feed Guard, and 1-Hour Tick Replay.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import sys
import tempfile
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.ai_analyst import GeminiMarketAnalyst
from app.config import AppConfig
from app.main import seconds_until_next_15m_close
from app.price_feed import PriceFeed
from app.signal_engine import (
    SignalOnlyEngine,
    advance_signal_lifecycle,
    evaluate_limit_order_plan,
)
from app.signal_logger import SignalLogger
from app.strategies.smc import SmcSignal
from app.telegram import TelegramNotifier
from latency_benchmark import build_synthetic_hour_ticks, replay_ticks_through_fast_path
from test_smc_strategy import _make_bullish_15m_smc_df, _make_bullish_htf_df


class _MockClient:
    _btc_symbol = "BTCUSD"

    def __init__(self, df_15m=None, df_1h=None, ticker=None):
        self.df_15m = df_15m
        self.df_1h = df_1h
        self.ticker = ticker or {"close": 63550.0, "mark_price": 63549.0, "quotes": {"best_bid": 63549.5, "best_ask": 63550.5}}

    def get_btc_product_id(self):
        return 27

    def get_candles(self, symbol="BTCUSD", resolution="15m", limit=200):
        if resolution == "15m" and self.df_15m is not None:
            return self.df_15m
        if resolution == "1h" and self.df_1h is not None:
            return self.df_1h
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])

    def get_ticker(self, symbol="BTCUSD"):
        return dict(self.ticker)


class _SpyNotifier(TelegramNotifier):
    def __init__(self):
        super().__init__(min_interval_seconds=0.0)
        self.messages = []

    def send_message(self, text: str, timeout: float = 10.0):
        self.messages.append(text)
        return True, "OK"


def test_price_feed_parses_delta_public_socket_and_latency():
    feed = PriceFeed(AppConfig(), _MockClient())
    assert feed.last_price is None, "Must never initialize with a hardcoded price like 65000"
    assert feed.is_stale(now_ts=1797050100.0) is True

    # 1. Compact public-socket ticker payload
    t_local = 1797050100.250
    res_t = feed.ingest_ws_message(
        {
            "type": "ticker",
            "sy": "BTCUSD",
            "ts": 1797050100000000,  # 250ms earlier
            "d": [{
                "m": "47574.6",
                "ohlc": [46942.0, 47620.0, 45630.5, 47577.0],
                "q": ["47577.5", "2520", "47576.5", "3887", None],
            }],
        },
        local_ts=t_local,
    )
    assert res_t["price_updated"] is True
    assert feed.last_price == 47577.0
    assert feed.ask == 47577.5
    assert feed.bid == 47576.5
    assert feed.mark_price == 47574.6
    assert feed.is_stale(now_ts=t_local + 1.0) is False

    # 2. Compact mark_price payload
    res_m = feed.ingest_ws_message(
        {"type": "mark_price", "sy": "MARK:BTCUSD", "p": "47580.25", "ts": 1797050101000000},
        local_ts=1797050101.150,
    )
    assert res_m["price_updated"] is True
    assert feed.mark_price == 47580.25

    # 3. Compact candlestick_15m open + close detection
    res_c1 = feed.ingest_ws_message(
        {
            "type": "candlestick_15m",
            "sy": "BTCUSD",
            "cst": 1797049800000000,
            "o": 47543.5, "h": 47607.5, "l": 47527.0, "c": 47582.0, "v": 1000.0,
            "ts": 1797050102000000,
        },
        local_ts=1797050102.200,
    )
    assert res_c1["closed_candle_ts"] is None
    assert feed.last_price == 47582.0

    # New 15m candle arrives -> previous 15m candle (1797049800) just closed!
    res_c2 = feed.ingest_ws_message(
        {
            "type": "candlestick_15m",
            "sy": "BTCUSD",
            "cst": 1797050700000000,
            "o": 47582.0, "h": 47590.0, "l": 47580.0, "c": 47585.0, "v": 10.0,
            "ts": 1797050700300000,
        },
        local_ts=1797050700.500,
    )
    assert res_c2["closed_candle_ts"] == 1797049800

    metrics = feed.get_metrics(now_ts=1797050701.0)
    assert metrics["latency_samples"] == 4
    assert 150.0 <= metrics["latency_avg_ms"] <= 300.0
    assert metrics["latency_p95_ms"] < 2000.0
    assert metrics["feed_age_sec"] == 0.5
    assert metrics["is_stale"] is False
    assert metrics["feed_status"] == "LIVE"

    # 4. Stale detection when > 5s old
    stale_m = feed.get_metrics(now_ts=1797050706.5)
    assert stale_m["is_stale"] is True
    assert stale_m["feed_status"] == "STALE FEED"


def test_no_hardcoded_65000_in_ai_analyst():
    analyst = GeminiMarketAnalyst()
    try:
        analyst.analyze_market(symbol="BTCUSD", price=None)
        raise AssertionError("Expected ValueError when price is None")
    except ValueError:
        pass


def test_stale_feed_pauses_signal_creation():
    df_1h = _make_bullish_htf_df()
    df_15m = _make_bullish_15m_smc_df(retrace_touched=False)
    last_bar_t = int(df_15m["time"].iloc[-1])

    with tempfile.TemporaryDirectory() as tmpdir:
        notifier = _SpyNotifier()
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        client = _MockClient(df_15m=df_15m, df_1h=df_1h)
        feed = PriceFeed(AppConfig(), client, notifier=notifier)
        feed.set_candle_cache("15m", df_15m)
        feed.set_candle_cache("1h", df_1h)
        # Ingest tick 10s before scan -> stale (> 5s)
        feed.ingest_ws_message(
            {"type": "ticker", "sy": "BTCUSD", "ts": (last_bar_t + 890) * 1000000, "d": [{"ohlc": [0, 0, 0, 63550.0]}]},
            local_ts=float(last_bar_t + 890),
        )
        engine = SignalOnlyEngine(AppConfig(), client, logger=logger, notifier=notifier, price_feed=feed)
        res = engine.run_slow_scan(now_ts=last_bar_t + 903)
        assert res["action"] == "stale_feed"
        assert res["reason"] == "STALE FEED"
        assert logger.get_active_signal() is None
        assert len(notifier.messages) == 0


def test_closed_candles_only_and_15m_boundary_schedule():
    df_1h = _make_bullish_htf_df()
    df_15m = _make_bullish_15m_smc_df(retrace_touched=False)
    last_bar_t = int(df_15m["time"].iloc[-1])

    feed = PriceFeed(AppConfig(), _MockClient())
    feed.set_candle_cache("15m", df_15m)

    # At last_bar_t + 60s, the last bar is still forming -> must be excluded from closed candles!
    closed_before = feed.get_closed_candles("15m", now_ts=last_bar_t + 60)
    assert len(closed_before) == len(df_15m) - 1
    assert int(closed_before["time"].iloc[-1]) == last_bar_t - 900

    # At last_bar_t + 903s (HH:MM:03 after close), it IS closed!
    closed_after = feed.get_closed_candles("15m", now_ts=last_bar_t + 903)
    assert len(closed_after) == len(df_15m)
    assert int(closed_after["time"].iloc[-1]) == last_bar_t

    # Verify HH:MM:03 UTC schedule helper
    t_mid = datetime(2026, 12, 12, 10, 14, 50, tzinfo=timezone.utc).timestamp()
    assert abs(seconds_until_next_15m_close(t_mid, offset_sec=3) - 13.0) < 1e-6


def test_limit_order_plan_skips_already_touched_and_sends_valid_plan():
    sig_long = SmcSignal(
        action="long", score=0.85, htf_bias="BULLISH", setup_type="FVG_CHoCH",
        entry_price=63250.0, entry_zone=[63180.0, 63320.0], entry_touched=False,
        stop_loss=62850.0, take_profit=64050.0, tp2=64450.0, rr_ratio=2.0, rr_tp2=3.0,
    )
    # 1. Already touched zone (ask <= 63320) -> SKIPPED_ALREADY_TOUCHED
    ok1, reason1 = evaluate_limit_order_plan(sig_long, live_price=63330.0, bid=63315.0, ask=63320.0, atr_val=200.0, min_distance_to_zone_atr=0.25)
    assert ok1 is False and reason1 == "SKIPPED_ALREADY_TOUCHED"

    # 2. Passed entry (live_price <= entry) -> SKIPPED_ALREADY_TOUCHED
    ok2, reason2 = evaluate_limit_order_plan(sig_long, live_price=63200.0, bid=63199.0, ask=63200.0, atr_val=200.0, min_distance_to_zone_atr=0.25)
    assert ok2 is False and reason2 == "SKIPPED_ALREADY_TOUCHED"

    # 3. Above zone_top (63320) yet too close to entry (<= 0.25 * 400 = 100) -> skipped
    ok3, reason3 = evaluate_limit_order_plan(sig_long, live_price=63340.0, bid=63339.0, ask=63340.0, atr_val=400.0, min_distance_to_zone_atr=0.25)
    assert ok3 is False and reason3 == "SKIPPED_TOO_CLOSE_TO_ZONE"

    # 4. On approach side & > 0.25 * ATR -> allowed
    ok4, reason4 = evaluate_limit_order_plan(sig_long, live_price=63550.0, bid=63549.0, ask=63550.0, atr_val=200.0, min_distance_to_zone_atr=0.25)
    assert ok4 is True and reason4 == "OK"

    # End-to-end slow scan skip test when live price already touched zone
    df_1h = _make_bullish_htf_df()
    df_15m = _make_bullish_15m_smc_df(retrace_touched=False)
    last_bar_t = int(df_15m["time"].iloc[-1])
    with tempfile.TemporaryDirectory() as tmpdir:
        notifier = _SpyNotifier()
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        client = _MockClient(df_15m=df_15m, df_1h=df_1h)
        feed = PriceFeed(AppConfig(), client, notifier=notifier)
        feed.set_candle_cache("15m", df_15m)
        feed.set_candle_cache("1h", df_1h)
        # Live price already inside zone [63180, 63320]
        feed.ingest_ws_message(
            {"type": "ticker", "sy": "BTCUSD", "ts": (last_bar_t + 902) * 1000000, "d": [{"ohlc": [0, 0, 0, 63300.0], "q": ["63300.5", "10", "63299.5", "10", None]}]},
            local_ts=float(last_bar_t + 902),
        )
        engine = SignalOnlyEngine(AppConfig(), client, logger=logger, notifier=notifier, price_feed=feed)
        res = engine.run_slow_scan(now_ts=last_bar_t + 903)
        assert res["action"] == "stay_flat"
        assert res["reason"] == "SKIPPED_ALREADY_TOUCHED"
        assert len(notifier.messages) == 0


def test_bid_ask_limit_fill_and_chase_protection_and_alerts():
    # 1. Limit fill uses ASK for LONG and requires limit_fill_ticks * tick_size penetration
    sig = {
        "id": "tick_lim_1", "direction": "LONG", "status": "PENDING_ENTRY",
        "entry_price": 47750.0, "entry_zone": [47720.0, 47780.0],
        "stop_loss": 47500.0, "tp1": 48250.0, "tp2": 48500.0,
        "created_ts": 1000, "expiry_ts": 1000 + 48 * 900, "tp1_hit": False,
    }
    # Bid touched 47749.5, but ASK is still 47750.0 -> must NOT fill long buy limit
    upd1, notif1 = advance_signal_lifecycle(
        sig, bar_high=47750.0, bar_low=47749.5, bar_close=47750.0, now_ts=1001,
        entry_order_type="limit", limit_fill_ticks=1, tick_size=0.5,
        bid=47749.5, ask=47750.0, last_price=47749.5, is_tick=True,
    )
    assert sig["status"] == "PENDING_ENTRY" and notif1 is None

    # ASK drops to 47749.5 (1 tick through 47750.0) -> fills & sends ENTRY ZONE REACHED
    upd2, notif2 = advance_signal_lifecycle(
        sig, bar_high=47749.5, bar_low=47749.0, bar_close=47749.5, now_ts=1002,
        entry_order_type="limit", limit_fill_ticks=1, tick_size=0.5,
        bid=47749.0, ask=47749.5, last_price=47749.5, is_tick=True,
    )
    assert sig["status"] == "ACTIVE" and notif2["event"] == "ENTRY_TOUCHED"
    msg_fill = TelegramNotifier.format_followup(sig, notif2["event"], notif2["detail"])
    assert "ENTRY ZONE REACHED" in msg_fill

    # 2. Optional chase protection (> 0.5R beyond entry without fill -> CANCELLED - missed)
    sig_chase = {
        "id": "chase_1", "direction": "LONG", "status": "PENDING_ENTRY",
        "entry_price": 47750.0, "entry_zone": [47720.0, 47780.0],
        "stop_loss": 47500.0, "tp1": 48250.0, "tp2": 48500.0,  # 1R = 250; 0.5R = 125 -> > 47875
        "created_ts": 1000, "expiry_ts": 1000 + 48 * 900, "tp1_hit": False,
    }
    upd_c, notif_c = advance_signal_lifecycle(
        sig_chase, bar_high=47880.0, bar_low=47880.0, bar_close=47880.0, now_ts=1060,
        entry_order_type="limit", bid=47880.0, ask=47880.5, last_price=47880.0, is_tick=True,
        chase_protection_enabled=True, chase_protection_r=0.5,
    )
    assert sig_chase["status"] == "CANCELLED" and notif_c["event"] == "CANCELLED"
    msg_cancel = TelegramNotifier.format_followup(sig_chase, notif_c["event"], notif_c["detail"])
    assert "CANCELLED - missed" in msg_cancel

    # 3. Limit-order plan message includes entry, SL, TP1, TP2, expiry
    msg_plan = TelegramNotifier.format_new_signal({
        "direction": "LONG", "status": "PENDING_ENTRY",
        "entry_price": 47750.0, "stop_loss": 47500.0, "tp1": 48250.0, "tp2": 48500.0,
        "rr_ratio": 2.0, "reason": "SSL sweep + 15m CHoCH + FVG zone pending",
        "timeframe": "15m", "entry_zone": [47720.0, 47780.0],
        "created_ts": 1797050700, "expiry_ts": 1797050700 + 48 * 900,
    })
    assert "LIMIT ORDER PLAN" in msg_plan and "Expiry:" in msg_plan
    assert "Entry: 47,750" in msg_plan and "SL: 47,500" in msg_plan


def test_rest_fallback_sends_single_telegram_warning():
    cfg = AppConfig()
    cfg.delta.ws_rest_fallback_sec = 0.05  # fast test threshold
    notifier = _SpyNotifier()
    client = _MockClient(ticker={"close": 47555.0, "mark_price": 47554.0, "quotes": {"best_bid": 47554.5, "best_ask": 47555.5}, "timestamp": int(time.time() * 1e6)})
    feed = PriceFeed(cfg, client, notifier=notifier)

    async def _sim_outage():
        feed._running = True
        feed.ws_connected = False
        feed.ws_down_since_ts = time.time() - 1.0
        task = asyncio.create_task(feed._watchdog_loop())
        await asyncio.sleep(2.3)
        feed._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_sim_outage())
    assert feed.rest_fallback_active is True
    assert feed.feed_source == "rest_fallback"
    assert feed.last_price == 47555.0
    assert len(notifier.messages) == 1, f"Expected exactly 1 outage warning, got {len(notifier.messages)}"


def test_replay_one_hour_ticks_detects_zone_within_2s_and_p95_under_2s():
    ticks = build_synthetic_hour_ticks()
    res = replay_ticks_through_fast_path(
        ticks,
        entry_price=47750.0,
        zone=[47720.0, 47780.0],
        stop_loss=47500.0,
        tp1=48250.0,
        tp2=48500.0,
        entry_order_type="limit",
    )
    assert res["ticks_replayed"] == 3600
    assert res["p95_feed_age_sec"] < 2.0
    assert res["detection_delay_sec"] is not None
    assert res["detection_delay_sec"] <= 2.0, f"Zone detection delay {res['detection_delay_sec']}s exceeded 2s"
    assert res["final_signal"]["status"] in ("ACTIVE", "TP1_HIT", "TP2_HIT")
    assert res["final_signal"]["closed_ts"] is None or (res["final_signal"]["closed_ts"] - res["final_signal"]["created_ts"]) > 1800


if __name__ == "__main__":
    test_price_feed_parses_delta_public_socket_and_latency()
    test_no_hardcoded_65000_in_ai_analyst()
    test_stale_feed_pauses_signal_creation()
    test_closed_candles_only_and_15m_boundary_schedule()
    test_limit_order_plan_skips_already_touched_and_sends_valid_plan()
    test_bid_ask_limit_fill_and_chase_protection_and_alerts()
    test_rest_fallback_sends_single_telegram_warning()
    test_replay_one_hour_ticks_detects_zone_within_2s_and_p95_under_2s()
    print("✅ ALL LOW-LATENCY & TWO-SPEED TESTS PASSED!")
