"""
Task 6 & Task 7 Tests:
- Event calendar timezone/DST conversion, window edges, hot-reload, stale warning, legacy NFP fallback
- BLOCK / REDUCE / WARN behavior, pending cancellation (EVENT_WINDOW), active advisory, 06:30/60m/15m alerts
- Volatility-shock guard (range/ATR, 4-bar %, live OI 1h %, funding %, cooldown, missing field skipping)
- ScanLogStore SQLite migration, 7-day retention, /scan-log, /scan-log/summary, /events, /status pause_state
- Live / Backtest parity with event + shock filters
- AI commentary isolation (zero impact on signal decisions)
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.ai_analyst import AI_DISCLAIMER, GeminiMarketAnalyst
from app.backtest import Backtester
from app.config import AppConfig, EventConfig, ShockConfig
from app.events import EventCalendar, MacroEvent, ManualJsonEventSource, parse_event_timestamp_utc
from app.scan_log import ScanLogStore
from app.shock import VolatilityShockGuard
from app.signal_engine import SignalOnlyEngine
from app.signal_logger import SignalLogger
from app.telegram import TelegramNotifier
from test_smc_strategy import _make_bullish_15m_smc_df, _make_bullish_htf_df


class _DummyClient:
    _btc_symbol = "BTCUSD"

    def __init__(self, df_15m, df_1h, ticker=None):
        self.df_15m = df_15m
        self.df_1h = df_1h
        self.ticker = ticker or {"close": 63550.0, "mark_price": 63549.0, "quotes": {"best_bid": 63549.5, "best_ask": 63550.5}}

    def get_btc_product_id(self):
        return 27

    def get_candles(self, symbol="BTCUSD", resolution="15m", limit=200):
        return self.df_15m if resolution == "15m" else self.df_1h

    def get_ticker(self, symbol="BTCUSD"):
        return dict(self.ticker)


class _SpyNotifier(TelegramNotifier):
    def __init__(self):
        super().__init__(min_interval_seconds=0.0)
        self.messages = []

    def send_message(self, text: str, timeout: float = 10.0):
        self.messages.append(text)
        return True, "OK"


def test_event_dst_conversion_window_edges_reload_and_fallback(caplog):
    # 1. DST conversion: America/New_York winter EST (-05:00) vs summer EDT (-04:00)
    winter_ts = parse_event_timestamp_utc({
        "id": "w1", "local_time": "2026-01-28 14:00", "timezone": "America/New_York"
    })
    assert winter_ts == int(datetime(2026, 1, 28, 19, 0, tzinfo=timezone.utc).timestamp())

    summer_ts = parse_event_timestamp_utc({
        "id": "s1", "local_time": "2026-06-17 14:00", "timezone": "America/New_York"
    })
    assert summer_ts == int(datetime(2026, 6, 17, 18, 0, tzinfo=timezone.utc).timestamp())

    with tempfile.TemporaryDirectory() as tmpdir:
        ev_path = Path(tmpdir) / "events.json"

        # 2. Missing file -> legacy first-Friday NFP fallback active
        cfg_missing = replace(EventConfig(), events_file=str(ev_path), nfp_fallback_enabled=True)
        cal_missing = EventCalendar(cfg_missing)
        nfp_friday = int(datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc).timestamp())
        ev_fb = cal_missing.evaluate_at(nfp_friday)
        assert ev_fb.action == "BLOCK" and ev_fb.used_legacy_fallback is True

        # 3. Write empty calendar -> logs "calendar may be stale", disables legacy fallback
        ev_path.write_text(json.dumps({"events": []}), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="events"):
            cal = EventCalendar(replace(EventConfig(), events_file=str(ev_path)))
        assert any("calendar may be stale" in r.message.lower() for r in caplog.records)
        assert cal.evaluate_at(nfp_friday).action == "NONE"

        # 4. Hot-reload on mtime change + exact window edges (FOMC 60m before / 120m after)
        fomc_ts = int(datetime(2026, 6, 17, 18, 0, tzinfo=timezone.utc).timestamp())
        time.sleep(0.02)
        ev_path.write_text(json.dumps({
            "events": [{
                "id": "fomc_jun_2026",
                "label": "FOMC Statement",
                "type": "FOMC",
                "impact": "HIGH",
                "local_time": "2026-06-17 14:00",
                "timezone": "America/New_York",
                "source_url": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
                "notes": "SEP",
            }]
        }), encoding="utf-8")
        os.utime(ev_path, (time.time() + 2, time.time() + 2))
        assert cal.evaluate_at(fomc_ts - 60 * 60 - 1, auto_reload=True).action == "NONE"
        assert cal.evaluate_at(fomc_ts - 60 * 60).action == "BLOCK"
        assert cal.evaluate_at(fomc_ts + 120 * 60).action == "BLOCK"
        assert cal.evaluate_at(fomc_ts + 120 * 60 + 1).action == "NONE"


def test_event_block_reduce_warn_pending_cancel_active_advisory_and_reminders():
    df_1h = _make_bullish_htf_df()
    df_15m = _make_bullish_15m_smc_df(retrace_touched=False)
    last_ts = int(df_15m["time"].iloc[-1])

    # A. BLOCK rejects new signal with EVENT_BLOCK
    ev_block = MacroEvent(
        id="cpi_1", label="US CPI", type="CPI", impact="HIGH", timestamp=last_ts + 600,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        notifier = _SpyNotifier()
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        cal = EventCalendar(EventConfig(), events=[ev_block])
        eng = SignalOnlyEngine(AppConfig(), _DummyClient(df_15m, df_1h), logger=logger, notifier=notifier, event_calendar=cal)
        res = eng.run_slow_scan(now_ts=last_ts, force=True)
        assert res["action"] == "stay_flat" and res["reason"] == "EVENT_BLOCK"
        assert eng.get_pause_state(now_ts=last_ts)["reason_code"] == "EVENT_BLOCK"
        rows = eng.scan_logger.query(limit=10)
        assert len(rows) == 1 and "EVENT_BLOCK" in rows[0]["reason_codes"]

    # B. REDUCE allows signal and tags "REDUCED SIZE: half risk"
    cfg_red = AppConfig()
    cfg_red.events.rules["OTHER"] = replace(cfg_red.events.rules["OTHER"], minutes_before=30, minutes_after=30, action="REDUCE")
    ev_reduce = MacroEvent(id="other_red", label="Fed Chair Speech", type="OTHER", impact="MEDIUM", timestamp=last_ts + 300)
    with tempfile.TemporaryDirectory() as tmpdir:
        notifier = _SpyNotifier()
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        cal = EventCalendar(cfg_red.events, events=[ev_reduce])
        eng = SignalOnlyEngine(cfg_red, _DummyClient(df_15m, df_1h), logger=logger, notifier=notifier, event_calendar=cal)
        res = eng.run_slow_scan(now_ts=last_ts, force=True)
        assert res["action"] == "new_signal"
        assert res["signal"]["size_note"] == "REDUCED SIZE: half risk"
        assert res["signal"]["risk_multiplier"] == 0.5
        assert "REDUCED SIZE: half risk" in notifier.messages[-1]

    # C. WARN allows signal and adds warning line to Telegram alert
    ev_warn = MacroEvent(id="pce_1", label="US PCE", type="PCE", impact="MEDIUM", timestamp=last_ts + 300)
    with tempfile.TemporaryDirectory() as tmpdir:
        notifier = _SpyNotifier()
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        cal = EventCalendar(EventConfig(), events=[ev_warn])
        eng = SignalOnlyEngine(AppConfig(), _DummyClient(df_15m, df_1h), logger=logger, notifier=notifier, event_calendar=cal)
        res = eng.run_slow_scan(now_ts=last_ts, force=True)
        assert res["action"] == "new_signal"
        assert res["signal"]["event_warning"]
        assert "Event warning: US PCE" in notifier.messages[-1]

    # D. Pending signal cancelled on BLOCK window start (expire_reason=EVENT_WINDOW) & Active signal advisory once
    block_start = last_ts + 1800
    ev_later = MacroEvent(id="fomc_later", label="FOMC", type="FOMC", impact="HIGH", timestamp=block_start + 3600)
    with tempfile.TemporaryDirectory() as tmpdir:
        notifier = _SpyNotifier()
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        cal = EventCalendar(EventConfig(), events=[ev_later])
        eng = SignalOnlyEngine(AppConfig(), _DummyClient(df_15m, df_1h), logger=logger, notifier=notifier, event_calendar=cal)
        r_new = eng.run_slow_scan(now_ts=last_ts, force=True)
        assert r_new["action"] == "new_signal"

        # Fast tick inside BLOCK window cancels PENDING_ENTRY with expire_reason=EVENT_WINDOW
        r_tick = eng.run_fast_tick(now_ts=block_start)
        assert r_tick["event"] == "CANCELLED"
        assert r_tick["signal"]["status"] == "CANCELLED"
        assert r_tick["signal"]["expire_reason"] == "EVENT_WINDOW"
        assert "CANCELLED - event window" in notifier.messages[-1]

        # Active signal is NOT auto-closed; receives advisory once
        active_sig = {
            "id": "sig_active_1", "direction": "LONG", "status": "ACTIVE",
            "entry_price": 63250.0, "entry_zone": [63180.0, 63320.0],
            "stop_loss": 62850.0, "tp1": 64050.0, "tp2": 64450.0,
            "created_ts": last_ts, "tp1_hit": False,
        }
        logger.upsert_signal(active_sig)
        cnt_before = len(notifier.messages)
        eng.run_fast_tick(now_ts=block_start + 5)
        eng.run_fast_tick(now_ts=block_start + 10)
        assert logger.get_active_signal()["status"] == "ACTIVE"
        assert len(notifier.messages) == cnt_before + 1
        assert "consider moving SL to breakeven or closing partially" in notifier.messages[-1]

    # E. Daily 06:30 UTC digest + 60m & 15m reminders
    day_ts = int(datetime(2026, 6, 17, 6, 30, tzinfo=timezone.utc).timestamp())
    ev_day = MacroEvent(id="fomc_day", label="FOMC", type="FOMC", impact="HIGH", timestamp=day_ts + 11 * 3600 + 1800)
    cal_rem = EventCalendar(EventConfig(), events=[ev_day])
    m_daily = cal_rem.check_notifications(now_ts=day_ts)
    assert len(m_daily) == 1 and "MACRO EVENTS NEXT 24H" in m_daily[0]
    assert cal_rem.check_notifications(now_ts=day_ts + 60) == []  # deduped
    m_60 = cal_rem.check_notifications(now_ts=ev_day.timestamp - 3550)
    assert len(m_60) == 1 and "EVENT REMINDER" in m_60[0]
    assert cal_rem.check_notifications(now_ts=ev_day.timestamp - 3500) == []
    m_15 = cal_rem.check_notifications(now_ts=ev_day.timestamp - 880)
    assert len(m_15) == 1 and "EVENT REMINDER" in m_15[0]


def test_volatility_shock_guard_triggers_and_cooldown():
    df = _make_bullish_15m_smc_df(retrace_touched=False).copy()
    guard = VolatilityShockGuard(ShockConfig())

    # Normal baseline bar -> no shock (with live OI/funding skipped cleanly)
    t_last = int(df["time"].iloc[-1])
    s0 = guard.evaluate(df, bar_ts=t_last + 900)
    assert s0.active is False
    assert "oi_1h_pct" in s0.fields_skipped and "funding_rate" in s0.fields_skipped

    # 1. Range >= 3x ATR triggers 8-bar cooldown
    df_range = df.copy()
    df_range.iloc[-1, df_range.columns.get_loc("high")] = float(df_range["low"].iloc[-1]) + 1500.0
    s1 = guard.evaluate(df_range, bar_ts=t_last + 900)
    assert s1.active is True and s1.newly_triggered is True and s1.reason_code == "VOLATILITY_SHOCK"
    assert s1.cooldown_until_ts == (t_last + 900) + 8 * 900

    # Still blocked within 8 bars even on calm bar
    s2 = guard.evaluate(df, bar_ts=t_last + 900 + 4 * 900)
    assert s2.active is True and s2.newly_triggered is False
    # Expires after 8 bars
    s3 = guard.evaluate(df, bar_ts=t_last + 900 + 8 * 900)
    assert s3.active is False

    # 2. >= 2.0% move within 4 bars
    guard_pct = VolatilityShockGuard(ShockConfig())
    df_move = df.copy()
    df_move.iloc[-1, df_move.columns.get_loc("close")] = float(df_move["close"].iloc[-3]) * 1.025
    assert guard_pct.evaluate(df_move, bar_ts=t_last + 900).active is True

    # 3. Live OI >= 5% in 1h or |funding| >= 0.05%
    guard_live = VolatilityShockGuard(ShockConfig())
    s_oi = guard_live.evaluate(df, bar_ts=t_last + 900, oi_change_1h_pct=6.2, funding_rate_pct=0.01)
    assert s_oi.active is True and "oi_1h_pct" in s_oi.fields_in_use and "funding_rate" in s_oi.fields_in_use

    guard_fund = VolatilityShockGuard(ShockConfig())
    s_fr = guard_fund.evaluate(df, bar_ts=t_last + 900, oi_change_1h_pct=0.5, funding_rate_pct=-0.06)
    assert s_fr.active is True


def test_scan_log_retention_summary_and_endpoints(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main as app_main

    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "scan_log.db"
        store = ScanLogStore(db_path=db_file)
        t_now = 1797200000
        # Old row (>7 days ago) should be pruned when newer row inserted
        store.record_scan(t_now - 8 * 86400, "TREND", "BULLISH", "LONDON", 48000.0, 200.0, "SCANNED", ["NO_SWEEP"], scanned_at_ts=t_now)
        store.record_scan(t_now - 900, "RANGE", "NEUTRAL", "NEW_YORK", 48100.0, 210.0, "SCANNED", ["BIAS_NEUTRAL"], scanned_at_ts=t_now)
        store.record_scan(t_now, "TREND", "BULLISH", "NEW_YORK", 48200.0, 220.0, "PAUSED", ["EVENT_BLOCK"], scanned_at_ts=t_now)

        rows = store.query()
        assert len(rows) == 2
        assert len(store.query(reason="EVENT_BLOCK")) == 1
        summ = store.summary()
        assert summ["totals"]["EVENT_BLOCK"] == 1 and summ["totals"]["BIAS_NEUTRAL"] == 1

        monkeypatch.setattr(app_main.signal_engine, "scan_logger", store)
        tc = TestClient(app_main.app)
        assert tc.get("/scan-log").status_code == 200
        assert len(tc.get("/scan-log?reason=EVENT_BLOCK").json()) == 1
        assert tc.get("/scan-log/summary").json()["totals"]["EVENT_BLOCK"] == 1
        assert tc.get("/events").status_code == 200
        st = tc.get("/status").json()
        assert "pause_state" in st and "events" in st and "shock" in st


def test_live_backtest_parity_and_ai_isolation():
    df_1h = _make_bullish_htf_df()
    df_15m_raw = _make_bullish_15m_smc_df(retrace_touched=False)
    # Prepend 20 warmup bars so Backtester satisfies n >= 60 while keeping the identical final SMC setup
    t0 = int(df_15m_raw["time"].iloc[0])
    pad_rows = []
    for idx in range(20):
        px = 63300.0 + (idx % 3) * 20.0
        pad_rows.append({"time": t0 - (20 - idx) * 900, "open": px, "high": px + 50.0, "low": px - 50.0, "close": px + 10.0, "volume": 500.0})
    df_15m = pd.concat([pd.DataFrame(pad_rows), df_15m_raw], ignore_index=True)
    last_ts = int(df_15m["time"].iloc[-1])
    bar_close_ts = last_ts + 900

    # Place an FOMC BLOCK event right on the final bar close -> both Backtester and Live Engine must reject it!
    ev = MacroEvent(id="par_fomc", label="FOMC", type="FOMC", impact="HIGH", timestamp=bar_close_ts)
    cal_bt = EventCalendar(EventConfig(), events=[ev])
    cal_live = EventCalendar(EventConfig(), events=[ev])

    bt = Backtester(df_15m, df_1h, event_calendar=cal_bt, shock_guard=VolatilityShockGuard(ShockConfig()))
    bt_res = bt.run(eval_start_ts=last_ts)
    assert bt_res["total_signals"] == 0
    assert bt_res["filter_stats"].get("BARS_EVENT_BLOCK", 0) == 1

    with tempfile.TemporaryDirectory() as tmpdir:
        notifier = _SpyNotifier()
        logger = SignalLogger(os.path.join(tmpdir, "signals.json"))
        eng = SignalOnlyEngine(AppConfig(), _DummyClient(df_15m, df_1h), logger=logger, notifier=notifier, event_calendar=cal_live)
        live_res = eng.run_slow_scan(now_ts=bar_close_ts, force=True)
        assert live_res["action"] == "stay_flat" and live_res["reason"] == "EVENT_BLOCK"

    # AI commentary isolation: signal_engine & smc & backtest must NOT import ai_analyst,
    # and AI output contains disclaimer + event_risk_notes without touching signal generation.
    for mod_name in ("app.signal_engine", "app.strategies.smc", "app.backtest"):
        mod_src = Path(sys.modules[mod_name].__file__).read_text(encoding="utf-8")
        assert "ai_analyst" not in mod_src, f"{mod_name} must not depend on ai_analyst"

    analyst = GeminiMarketAnalyst()
    commentary = analyst.analyze_market(
        symbol="BTCUSD", price=48000.0, regime="TREND", atr_val=220.0,
        upcoming_events=[ev.to_dict()], event_state={"action": "BLOCK", "primary_event": ev.to_dict()},
        shock_state={"active": False, "triggers": []},
    )
    assert commentary["disclaimer"] == AI_DISCLAIMER
    assert "event_risk_notes" in commentary and len(commentary["event_risk_notes"]) > 10


def test_oi_history_5s_sampling_2h_retention():
    from app.price_feed import PriceFeed

    feed = PriceFeed(AppConfig(), client=None, symbol="BTCUSD")
    t0 = 1798000000.0
    # Simulate 2 hours of 1-Hz OI ticks (7201 updates); 5s sampling keeps <= 1441 (< 2000)
    for sec in range(0, 7201):
        oi_val = 100000.0 if sec < 3600 else 106000.0  # +6% jump at t=3600
        with feed._lock:
            feed._record_oi_locked(oi_val, t0 + sec)

    assert len(feed._oi_history) <= 1450
    assert len(feed._oi_history) < 2000
    # At t0 + 7200, 1h baseline at t0 + 3600 is 106000 -> ~0% change;
    # at t0 + 4000, baseline at t0 + 400 is 100000 -> +6.0% change!
    chg_at_4000 = feed.get_oi_change_1h_pct(now_ts=t0 + 4000.0, window_sec=3600)
    assert chg_at_4000 is not None
    assert abs(chg_at_4000 - 6.0) < 0.05


def test_oi_shock_no_repeated_extension_and_independent_retrigger():
    df = _make_bullish_15m_smc_df(retrace_touched=False).copy()
    guard = VolatilityShockGuard(ShockConfig())
    t0 = 1798000000

    # 1. OI changes by 3% -> No shock
    s_small = guard.evaluate(df, bar_ts=t0, oi_change_1h_pct=3.0, open_interest=103000.0)
    assert s_small.active is False

    # 2. OI changes by 6% -> One shock detected (cooldown = t0 + 8 * 900 = t0 + 7200)
    s_first = guard.evaluate(df, bar_ts=t0 + 900, oi_change_1h_pct=6.0, open_interest=106000.0)
    assert s_first.active is True and s_first.newly_triggered is True
    expected_cd = (t0 + 900) + 8 * 900
    assert s_first.cooldown_until_ts == expected_cd

    # 3. Same 6% movement remains visible across +15m, +30m, +45m -> NO cooldown extension!
    for step in (2, 3, 4):
        s_roll = guard.evaluate(df, bar_ts=t0 + step * 900, oi_change_1h_pct=6.0, open_interest=106000.0)
        assert s_roll.active is True
        assert s_roll.newly_triggered is False
        assert s_roll.cooldown_until_ts == expected_cd

    # 4a. New independent 6% OI shock within same hour (OI jumps +6% above 106,000 -> 112,500) -> New cooldown!
    s_second_jump = guard.evaluate(df, bar_ts=t0 + 5 * 900, oi_change_1h_pct=12.5, open_interest=112500.0)
    assert s_second_jump.active is True
    assert s_second_jump.cooldown_until_ts == (t0 + 5 * 900) + 8 * 900

    # 4b. After rolling window clears (>= 3600s later), a new 6% shock after settling -> New cooldown!
    t_later = t0 + 5 * 900 + 8 * 900
    assert guard.evaluate(df, bar_ts=t_later, oi_change_1h_pct=1.0, open_interest=113000.0).active is False
    s_new = guard.evaluate(df, bar_ts=t_later + 900, oi_change_1h_pct=6.2, open_interest=120000.0)
    assert s_new.active is True and s_new.newly_triggered is True
    assert s_new.cooldown_until_ts == (t_later + 900) + 8 * 900


def test_limit_order_plan_tp1_already_passed_validation():
    from app.signal_engine import evaluate_limit_order_plan
    from app.strategies.smc import SmcSignal

    # SHORT with TP1 already passed (Dec 21 bug values: live=45118, entry=45811.25, tp1=45666.32)
    short_dead = SmcSignal(
        action="short",
        score=0.8,
        htf_bias="BEARISH",
        entry_price=45811.25,
        stop_loss=45883.71,
        take_profit=45666.32,
        tp2=45593.86,
        rr_ratio=2.0,
        rr_tp2=3.0,
        entry_zone=[45765.5, 45857.0],
        entry_touched=False,
        setup_type="FVG",
        session="LONDON",
    )
    ok_s_dead, reason_s_dead = evaluate_limit_order_plan(short_dead, live_price=45118.0, bid=45117.5, ask=45118.5, atr_val=150.0)
    assert ok_s_dead is False and reason_s_dead == "SKIPPED_TP1_ALREADY_PASSED"

    # Valid SHORT setup: price on approach side (below entry by > 0.25*ATR) AND above TP1
    ok_s_valid, reason_s_valid = evaluate_limit_order_plan(short_dead, live_price=45710.0, bid=45709.5, ask=45710.5, atr_val=150.0)
    assert ok_s_valid is True and reason_s_valid == "OK"

    # LONG with TP1 already passed
    long_dead = SmcSignal(
        action="long",
        score=0.8,
        htf_bias="BULLISH",
        entry_price=45000.0,
        stop_loss=44900.0,
        take_profit=45200.0,
        tp2=45300.0,
        rr_ratio=2.0,
        rr_tp2=3.0,
        entry_zone=[44950.0, 45050.0],
        entry_touched=False,
        setup_type="OB",
        session="NEW_YORK",
    )
    ok_l_dead, reason_l_dead = evaluate_limit_order_plan(long_dead, live_price=45250.0, bid=45249.5, ask=45250.5, atr_val=100.0)
    assert ok_l_dead is False and reason_l_dead == "SKIPPED_TP1_ALREADY_PASSED"

    # Valid LONG setup: price above entry/zone by > 0.25*ATR AND below TP1
    ok_l_valid, reason_l_valid = evaluate_limit_order_plan(long_dead, live_price=45100.0, bid=45099.5, ask=45100.5, atr_val=100.0)
    assert ok_l_valid is True and reason_l_valid == "OK"


if __name__ == "__main__":
    test_event_block_reduce_warn_pending_cancel_active_advisory_and_reminders()
    test_volatility_shock_guard_triggers_and_cooldown()
    test_oi_history_5s_sampling_2h_retention()
    test_oi_shock_no_repeated_extension_and_independent_retrigger()
    test_limit_order_plan_tp1_already_passed_validation()
    test_live_backtest_parity_and_ai_isolation()
    print("✅ ALL EVENT / SHOCK / SCAN-LOG / PARITY TESTS PASSED!")
