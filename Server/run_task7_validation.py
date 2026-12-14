"""
Task 7 Validation Runner:
1) 5-year Binance BTC backtest (2022-2026) with Event-Risk & Volatility-Shock filters OFF vs ON
   (identical parameters, no tuning).
2) Replay Dec 13 12:00 UTC to Dec 14 04:00 UTC live Delta BTCUSD candles through ScanLogStore
   and print/save the per-bar reason chips.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.backtest import Backtester
from app.config import AppConfig, EventConfig, ShockConfig
from app.delta_client import DeltaClient
from app.events import EventCalendar, ManualJsonEventSource
from app.indicators import adx, atr
from app.regime import detect_regime
from app.scan_log import ScanLogStore
from app.shock import VolatilityShockGuard
from app.signal_engine import evaluate_shared_pre_trade_checks
from app.strategies.smc import SmcStrategy, is_in_trading_session

ROOT_DIR = Path(__file__).resolve().parent.parent
BINANCE_CANDLE_DIR = Path(r"d:\projects\Vinith-Indicators\Vinith-Ethereum\Server\data\candles")
HISTORICAL_EVENTS_PATH = Path(__file__).resolve().parent / "data" / "events_historical_2022_2026.json"
REPORT_PATH = ROOT_DIR / "docs" / "backtest-event-shock-comparison.md"


def run_5y_comparison() -> dict:
    df_15m = pd.read_csv(BINANCE_CANDLE_DIR / "BTCUSDT_15m_binance.csv")
    df_1h = pd.read_csv(BINANCE_CANDLE_DIR / "BTCUSDT_1h_binance.csv")
    df_4h = pd.read_csv(BINANCE_CANDLE_DIR / "BTCUSDT_4h_binance.csv")

    cfg = AppConfig()
    # Filters OFF: identical strategy/risk parameters, news/event/shock disabled
    s_off = replace(cfg.strategy, symbol="BTCUSDT", smc_news_filter=False)
    bt_off = Backtester(
        df_15m=df_15m,
        df_1h=df_1h,
        df_4h=df_4h,
        strategy_cfg=s_off,
        risk_cfg=cfg.risk,
        event_calendar=None,
        shock_guard=None,
    )
    import time
    t_a = time.monotonic()
    res_off = bt_off.run()
    print(f"Filters OFF finished in {time.monotonic() - t_a:.1f}s (signals={res_off['total_signals']}, trades={res_off['total_trades']})", flush=True)

    # Filters ON: identical strategy/risk parameters + historical calendar + candle-derived shock guard
    s_on = replace(cfg.strategy, symbol="BTCUSDT", smc_news_filter=True)
    ev_cal = EventCalendar(
        cfg.events,
        source=ManualJsonEventSource(HISTORICAL_EVENTS_PATH),
    )
    shock_guard = VolatilityShockGuard(cfg.shock)
    bt_on = Backtester(
        df_15m=df_15m,
        df_1h=df_1h,
        df_4h=df_4h,
        strategy_cfg=s_on,
        risk_cfg=cfg.risk,
        event_calendar=ev_cal,
        shock_guard=shock_guard,
    )
    t_b = time.monotonic()
    res_on = bt_on.run()
    print(f"Filters ON finished in {time.monotonic() - t_b:.1f}s (signals={res_on['total_signals']}, trades={res_on['total_trades']})", flush=True)

    return {
        "bars_15m": len(df_15m),
        "start_utc": datetime.fromtimestamp(int(df_15m["time"].iloc[0]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "end_utc": datetime.fromtimestamp(int(df_15m["time"].iloc[-1]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "off": res_off,
        "on": res_on,
    }


def run_dec13_14_scanlog_replay() -> list[dict]:
    cfg = AppConfig()
    client = DeltaClient(cfg.delta, paper_mode=True)
    start_ts = int(datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc).timestamp())
    end_ts = int(datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc).timestamp())

    # Fetch sufficient warmup prior to Dec 13 12:00 UTC
    df_15m = client.get_candles(symbol="BTCUSD", resolution="15m", start=start_ts - 260 * 900, end=end_ts + 900)
    df_1h = client.get_candles(symbol="BTCUSD", resolution="1h", start=start_ts - 220 * 3600, end=end_ts + 3600)
    df_4h = client.get_candles(symbol="BTCUSD", resolution="4h", start=start_ts - 120 * 14400, end=end_ts + 14400)

    ev_cal = EventCalendar(cfg.events)
    shock = VolatilityShockGuard(cfg.shock)
    smc = SmcStrategy(cfg.strategy, cfg.risk)

    with tempfile.TemporaryDirectory() as tmpdir:
        store = ScanLogStore(db_path=Path(tmpdir) / "replay_scan_log.db")
        for i in range(40, len(df_15m)):
            bar_t = int(df_15m["time"].iloc[i])
            if bar_t < start_ts or bar_t > end_ts:
                # Keep shock cooldown updated leading into window
                win_s = df_15m.iloc[max(0, i - 15) : i + 1]
                atr_v = float(atr(win_s, 14).iloc[-1]) if len(win_s) >= 15 else 0.0
                shock.evaluate(win_s, bar_ts=bar_t + 900, bar_secs=900, atr_val=atr_v)
                continue

            bar_close_ts = bar_t + 900
            w15 = df_15m.iloc[max(0, i - 249) : i + 1]
            w1h = df_1h[df_1h["time"] <= bar_close_ts - 3600]
            w4h = df_4h[df_4h["time"] <= bar_close_ts - 14400] if not df_4h.empty else None

            reg = detect_regime(w15)
            atr_v = float(atr(w15, 14).iloc[-1]) if len(w15) >= 15 else 0.0
            px = float(w15["close"].iloc[-1])
            _, sess = is_in_trading_session(bar_t, cfg.strategy)

            ev_eval = ev_cal.evaluate_at(bar_close_ts, auto_reload=False)
            sh_stat = shock.evaluate(w15, bar_ts=bar_close_ts, bar_secs=900, atr_val=atr_v)
            pre = evaluate_shared_pre_trade_checks(bar_close_ts, ev_eval, sh_stat)

            if not pre.allowed:
                store.record_scan(bar_t, reg.value, "NEUTRAL", sess, px, atr_v, "PAUSED", pre.reason_codes, scanned_at_ts=bar_close_ts)
                continue

            if reg.value in ("CHAOS", "UNKNOWN"):
                store.record_scan(bar_t, reg.value, "NEUTRAL", sess, px, atr_v, "SCANNED", ["REGIME_CHAOS" if reg.value == "CHAOS" else "REGIME_BLOCKED"], scanned_at_ts=bar_close_ts)
                continue

            sig = smc.evaluate(w15, w1h, df_4h=w4h if (w4h is not None and len(w4h) >= 25) else None, allow_pending_zone=True, skip_legacy_nfp=True)
            if sig.action == "flat":
                code = sig.reason_code or "NO_SETUP"
                st = "OUTSIDE_SESSION" if code == "OUTSIDE_SESSION" else "SCANNED"
                store.record_scan(bar_t, reg.value, sig.htf_bias, sig.session if sig.session != "NONE" else sess, px, atr_v, st, [code], scanned_at_ts=bar_close_ts)
            else:
                store.record_scan(bar_t, reg.value, sig.htf_bias, sig.session, px, atr_v, "SCANNED", ["SIGNAL_CREATED"], scanned_at_ts=bar_close_ts)

        return list(reversed(store.query(limit=500)))


def main():
    print("Running 5-year Binance BTC backtest comparison (Filters OFF vs ON)...", flush=True)
    cmp = run_5y_comparison()
    off, on = cmp["off"], cmp["on"]
    fstats = on.get("filter_stats", {})

    print("Running Dec 13 12:00 UTC -> Dec 14 04:00 UTC scan_log replay...", flush=True)
    replay_rows = run_dec13_14_scanlog_replay()

    replay_counts = {}
    for r in replay_rows:
        for c in r["reason_codes"]:
            replay_counts[c] = replay_counts.get(c, 0) + 1

    md_lines = [
        "# 5-Year BTC Backtest Comparison (Event-Risk & Volatility-Shock Guards)",
        "",
        f"- **Dataset:** Binance BTCUSDT USD-M Futures (`15m`, `1h`, `4h`), `{cmp['bars_15m']:,}` 15m bars ({cmp['start_utc']} -> {cmp['end_utc']})",
        f"- **Parameters:** Identical `StrategyConfig` & `RiskConfig` (`entry_order_type={AppConfig().strategy.entry_order_type}`, `min_rr=2.0`, `tp1_fraction=0.5`, `taker=0.05%`, `maker=0.02%`, `slippage=0.02%`), zero tuning.",
        f"- **Historical Event Calendar:** `Server/data/events_historical_2022_2026.json` (154 verified FOMC/CPI/NFP events from `federalreserve.gov` and `bls.gov`; unverified/shutdown dates documented in `docs/events-unverified.md`).",
        "- **Live-Only Shock Fields Difference:** In historical backtesting, `VolatilityShockGuard` runs on **candle-derived rules only** (`candle_range_atr >= 3.0 x ATR(14)` and `price_move_4bar_pct >= 2.0%`). Open Interest (`oi_1h_pct >= 5%`) and Funding Rate (`|funding| >= 0.05%`) are **live-only** fields skipped automatically when absent.",
        "",
        "## Filters OFF vs Filters ON",
        "",
        "| Metric | Filters OFF | Filters ON | Delta |",
        "| :--- | ---: | ---: | ---: |",
        f"| Total Signals | {off['total_signals']} | {on['total_signals']} | {on['total_signals'] - off['total_signals']:+d} |",
        f"| Resolved Trades | {off['total_trades']} | {on['total_trades']} | {on['total_trades'] - off['total_trades']:+d} |",
        f"| Win Rate | {off['win_rate_pct']:.2f}% | {on['win_rate_pct']:.2f}% | {on['win_rate_pct'] - off['win_rate_pct']:+.2f}% |",
        f"| Average Net R | {off['avg_r']:+.4f} R | {on['avg_r']:+.4f} R | {on['avg_r'] - off['avg_r']:+.4f} R |",
        f"| Total Net R | {off['net_r']:+.4f} R | {on['net_r']:+.4f} R | {on['net_r'] - off['net_r']:+.4f} R |",
        f"| Profit Factor | {off['profit_factor']} | {on['profit_factor']} | — |",
        f"| Max Drawdown (R) | {off['max_drawdown_r']:.4f} R | {on['max_drawdown_r']:.4f} R | {on['max_drawdown_r'] - off['max_drawdown_r']:+.4f} R |",
        f"| Bootstrap 95% CI (Avg Net R) | `[{off['expectancy_ci_95'][0]:+.4f}, {off['expectancy_ci_95'][1]:+.4f}]` | `[{on['expectancy_ci_95'][0]:+.4f}, {on['expectancy_ci_95'][1]:+.4f}]` | — |",
        "",
        "## Signals & Bars Filtered (Filters ON)",
        "",
        f"- **Candidate signals removed by `EVENT_BLOCK`:** {fstats.get('SIGNALS_REMOVED_EVENT_BLOCK', 0)} (across {fstats.get('BARS_EVENT_BLOCK', 0)} blocked bars)",
        f"- **Candidate signals removed by `VOLATILITY_SHOCK`:** {fstats.get('SIGNALS_REMOVED_VOLATILITY_SHOCK', 0)} (across {fstats.get('BARS_VOLATILITY_SHOCK', 0)} shock-cooldown bars)",
        f"- **Pending signals cancelled on `EVENT_BLOCK` window start (`EVENT_WINDOW`):** {fstats.get('PENDING_CANCELLED_EVENT_WINDOW', 0)}",
        f"- **Signals tagged `REDUCED SIZE: half risk` (`REDUCE`):** {fstats.get('EVENT_REDUCE_TAGGED', 0)}",
        f"- **Signals tagged with `WARN` alert:** {fstats.get('EVENT_WARN_TAGGED', 0)}",
        "",
        "## Replay: Dec 13 12:00 UTC to Dec 14 04:00 UTC (`scan_log`)",
        "",
        f"- **Bars Replayed:** {len(replay_rows)} closed 15m BTCUSD bars from Delta India REST history",
        f"- **Reason Summary:** `{json.dumps(replay_counts)}`",
        "",
        "| Bar Time (UTC) | Status | Regime | HTF Bias | Session | Price | ATR | Reason Chips |",
        "| :--- | :--- | :--- | :--- | :--- | ---: | ---: | :--- |",
    ]
    for r in replay_rows:
        chips = " ".join(f"`{c}`" for c in r["reason_codes"])
        px_s = f"${r['price']:,.2f}" if r["price"] is not None else "—"
        atr_s = f"${r['atr']:,.2f}" if r["atr"] is not None else "—"
        md_lines.append(
            f"| {r['bar_iso']} | {r['status']} | {r['regime']} | {r['htf_bias']} | {r['session']} | {px_s} | {atr_s} | {chips} |"
        )

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"Saved comparison & replay report to {REPORT_PATH}")
    print("\n".join(md_lines[:34]))


if __name__ == "__main__":
    main()
