"""
Signal-Only Engine (Phase 1):
Monitors BTCUSD read-only market data, generates SMC signals with SL/TP1/TP2,
tracks active signal lifecycle (entry touched, TP1/TP2 hit, SL hit, expiry/invalidation),
enforces single-active-signal + cooldown rules, logs signals/stats, and notifies Telegram.
Never places, modifies, or cancels exchange orders.
"""
from datetime import datetime, timezone
import logging
import time
from typing import Any, Dict, Optional, Tuple
import pandas as pd

from app.config import AppConfig
from app.delta_client import DeltaClient
from app.price_feed import PriceFeed
from app.regime import detect_regime, MarketRegime
from app.strategies.smc import SmcSignal, SmcStrategy
from app.signal_logger import SignalLogger
from app.stats.bucket_stats import BucketStatsTracker
from app.telegram import TelegramNotifier, telegram_notifier
from app.indicators import atr, adx

log = logging.getLogger("signal_engine")


def compute_leg_r(
    direction: str,
    entry_price: float,
    stop_loss: float,
    exit_price: float,
    fraction: float = 1.0,
    entry_fee_pct: float = 0.0,
    exit_fee_pct: float = 0.0,
    entry_slippage_pct: float = 0.0,
    exit_slippage_pct: float = 0.0,
) -> Tuple[float, float]:
    """
    Compute (gross_r, net_r) for a position fraction entering at entry_price
    and exiting at exit_price, relative to nominal 1R = |entry_price - stop_loss|.
    Charges entry fee/slippage and exit fee/slippage on this fraction.
    """
    if fraction <= 0.0 or entry_price <= 0.0:
        return 0.0, 0.0
    is_long = direction.upper() == "LONG"
    risk_dist = (entry_price - stop_loss) if is_long else (stop_loss - entry_price)
    if risk_dist <= 0:
        return 0.0, 0.0

    gross_pnl = (exit_price - entry_price) if is_long else (entry_price - exit_price)
    gross_r = (gross_pnl / risk_dist) * fraction

    entry_fill = entry_price * (1.0 + entry_slippage_pct) if is_long else entry_price * (1.0 - entry_slippage_pct)
    exit_fill = exit_price * (1.0 - exit_slippage_pct) if is_long else exit_price * (1.0 + exit_slippage_pct)
    slip_pnl = (exit_fill - entry_fill) if is_long else (entry_fill - exit_fill)
    fees = (entry_fill * entry_fee_pct) + (exit_fill * exit_fee_pct)
    net_r = ((slip_pnl - fees) / risk_dist) * fraction
    return gross_r, net_r


def compute_realized_r(
    direction: str,
    entry_price: float,
    stop_loss: float,
    exit_price: float,
    taker_fee_pct: float = 0.0,
    slippage_pct: float = 0.0,
) -> float:
    """Single-leg R-multiple helper (100% position exiting at exit_price with uniform fee/slippage)."""
    _, net_r = compute_leg_r(
        direction=direction,
        entry_price=entry_price,
        stop_loss=stop_loss,
        exit_price=exit_price,
        fraction=1.0,
        entry_fee_pct=taker_fee_pct,
        exit_fee_pct=taker_fee_pct,
        entry_slippage_pct=slippage_pct,
        exit_slippage_pct=slippage_pct,
    )
    return round(net_r, 4)


def compute_partial_exit_r(
    direction: str,
    entry_price: float,
    stop_loss: float,
    tp1_price: float,
    second_exit_price: float,
    tp1_fraction: float = 0.5,
    entry_fee_pct: float = 0.0,
    tp1_exit_fee_pct: float = 0.0,
    second_exit_fee_pct: float = 0.0,
    entry_slippage_pct: float = 0.0,
    tp1_slippage_pct: float = 0.0,
    second_slippage_pct: float = 0.0,
) -> Tuple[float, float]:
    """
    Compute combined (gross_r, net_r) when tp1_fraction exits at TP1 and
    (1 - tp1_fraction) exits later at second_exit_price (e.g. BE or TP2).
    """
    f1 = max(0.0, min(1.0, tp1_fraction))
    f2 = 1.0 - f1
    g1, n1 = compute_leg_r(
        direction, entry_price, stop_loss, tp1_price,
        fraction=f1,
        entry_fee_pct=entry_fee_pct, exit_fee_pct=tp1_exit_fee_pct,
        entry_slippage_pct=entry_slippage_pct, exit_slippage_pct=tp1_slippage_pct,
    )
    g2, n2 = compute_leg_r(
        direction, entry_price, stop_loss, second_exit_price,
        fraction=f2,
        entry_fee_pct=entry_fee_pct, exit_fee_pct=second_exit_fee_pct,
        entry_slippage_pct=entry_slippage_pct, exit_slippage_pct=second_slippage_pct,
    )
    return round(g1 + g2, 4), round(n1 + n2, 4)


def build_signal_record(
    smc_sig: SmcSignal,
    symbol: str,
    timeframe: str,
    now_ts: int,
    regime_name: str = "UNKNOWN",
    expiry_bars: int = 48,
    created_price: Optional[float] = None,
    atr_at_created: Optional[float] = None,
) -> Dict[str, Any]:
    """Create standardized signal dictionary from an actionable SmcSignal."""
    direction = str(smc_sig.action).upper()
    iso_now = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
    bar_secs = 3600 if timeframe == "1h" else 900
    expiry_ts = int(now_ts) + max(1, int(expiry_bars)) * bar_secs
    return {
        "id": f"sig_{now_ts}_{direction}",
        "symbol": symbol,
        "timeframe": timeframe,
        "direction": direction,
        "status": "ACTIVE" if smc_sig.entry_touched else "PENDING_ENTRY",
        "setup_type": smc_sig.setup_type,
        "htf_bias": smc_sig.htf_bias,
        "regime": regime_name,
        "session": smc_sig.session,
        "entry_price": smc_sig.entry_price,
        "entry_zone": smc_sig.entry_zone,
        "entry_touched": smc_sig.entry_touched,
        "entry_touched_ts": now_ts if smc_sig.entry_touched else None,
        "stop_loss": smc_sig.stop_loss,
        "tp1": smc_sig.take_profit,
        "tp2": smc_sig.tp2,
        "rr_ratio": smc_sig.rr_ratio,
        "rr_tp2": smc_sig.rr_tp2,
        "reason": smc_sig.reason,
        "created_ts": now_ts,
        "created_iso": iso_now,
        "expiry_ts": expiry_ts,
        "created_price": round(float(created_price), 2) if created_price is not None else None,
        "atr_at_created": round(float(atr_at_created), 4) if atr_at_created is not None else None,
        "tp1_hit": False,
        "tp1_hit_ts": None,
        "closed_ts": None,
        "closed_price": None,
        "outcome": None,
        "realized_r": None,
        "gross_r": None,
    }


def evaluate_limit_order_plan(
    smc_sig: SmcSignal,
    live_price: Optional[float],
    bid: Optional[float],
    ask: Optional[float],
    atr_val: float,
    min_distance_to_zone_atr: float = 0.25,
) -> Tuple[bool, str]:
    """
    Validate manual limit-order plan alert conditions:
    - Price must still be on the approach side of the zone (never already touched or passed entry).
    - Price must be farther than min_distance_to_zone_atr * ATR from entry.
    Returns (allowed, reason_code).
    """
    if smc_sig.action not in ("long", "short") or smc_sig.entry_price is None:
        return False, "SKIPPED_NO_ACTION"
    if smc_sig.entry_touched:
        return False, "SKIPPED_ALREADY_TOUCHED"
    if live_price is None or live_price <= 0:
        return False, "STALE FEED"

    entry = float(smc_sig.entry_price)
    zone = smc_sig.entry_zone or [entry, entry]
    zone_bottom = float(zone[0])
    zone_top = float(zone[1])
    min_dist = max(0.0, float(min_distance_to_zone_atr)) * max(0.0, float(atr_val))

    if smc_sig.action == "long":
        touch_ref = min(live_price, ask) if (ask is not None and ask > 0) else live_price
        if touch_ref <= zone_top or live_price <= entry:
            return False, "SKIPPED_ALREADY_TOUCHED"
        dist_to_entry = live_price - entry
        if min_dist > 0.0 and dist_to_entry <= min_dist:
            return False, "SKIPPED_TOO_CLOSE_TO_ZONE"
        return True, "OK"

    # short
    touch_ref = max(live_price, bid) if (bid is not None and bid > 0) else live_price
    if touch_ref >= zone_bottom or live_price >= entry:
        return False, "SKIPPED_ALREADY_TOUCHED"
    dist_to_entry = entry - live_price
    if min_dist > 0.0 and dist_to_entry <= min_dist:
        return False, "SKIPPED_TOO_CLOSE_TO_ZONE"
    return True, "OK"


def advance_signal_lifecycle(
    active: Dict[str, Any],
    bar_high: float,
    bar_low: float,
    bar_close: float,
    now_ts: int,
    cooldown_bars: int = 4,
    expiry_bars: int = 48,
    tp1_fraction: float = 0.5,
    taker_fee_pct: float = 0.0,
    maker_fee_pct: float = 0.0,
    slippage_pct: float = 0.0,
    entry_order_type: str = "market",
    limit_fill_ticks: int = 1,
    tick_size: float = 0.5,
    bar_secs: int = 900,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    last_price: Optional[float] = None,
    is_tick: bool = False,
    chase_protection_enabled: bool = False,
    chase_protection_r: float = 0.5,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """
    Advance a single PENDING_ENTRY or ACTIVE signal conservatively for one candle or live tick.
    Position accounting:
    - SL_HIT before TP1: 100% closed at SL (-1R minus entry+SL taker fee & slippage).
    - TP1 hit -> remaining (1 - tp1_fraction) stopped at BE (entry_price):
        tp1_fraction closed at TP1 + (1 - tp1_fraction) closed at entry_price.
        If tp1_fraction == 0.0, 100% closes at BE (0 gross R minus costs).
    - TP2_HIT: tp1_fraction closed at TP1 + (1 - tp1_fraction) closed at TP2.
    - Fees/slippage: entry uses maker_fee & 0 slip when entry_order_type='limit', else taker_fee & slip.
      TP uses maker_fee & 0 slip when entry_order_type='limit', else taker_fee & slip.
      SL/BE stop always uses taker_fee & slip.
    - Limit fill realism: when entry_order_type='limit', entry fills only if price trades
      THROUGH entry_price by >= limit_fill_ticks * tick_size (using ask for long, bid for short when available).
    - Optional chase protection: cancels PENDING_ENTRY as CANCELLED if price moves > chase_protection_r * R
      beyond entry toward TP without filling.
    """
    direction = str(active["direction"]).upper()
    is_long = direction == "LONG"
    sl = float(active["stop_loss"])
    tp1 = float(active["tp1"])
    tp2 = float(active["tp2"])
    entry_price = float(active["entry_price"])
    zone = active.get("entry_zone") or [entry_price, entry_price]
    zone_bottom, zone_top = float(zone[0]), float(zone[1])
    step_secs = max(60, int(bar_secs))
    cooldown_secs = max(1, cooldown_bars) * step_secs
    max_pending_secs = max(1, expiry_bars) * step_secs

    is_limit_mode = entry_order_type.lower() == "limit"
    entry_fee = maker_fee_pct if is_limit_mode else taker_fee_pct
    entry_slip = 0.0 if is_limit_mode else slippage_pct
    tp_fee = maker_fee_pct if is_limit_mode else taker_fee_pct
    tp_slip = 0.0 if is_limit_mode else slippage_pct

    # Directional quote references when live tick / bid-ask are supplied
    long_buy_px = ask if (ask is not None and ask > 0) else (last_price if (last_price is not None and last_price > 0) else None)
    short_sell_px = bid if (bid is not None and bid > 0) else (last_price if (last_price is not None and last_price > 0) else None)
    entry_fill_ref = long_buy_px if is_long else short_sell_px
    exit_ref = short_sell_px if is_long else long_buy_px

    # 1. Pending Entry lifecycle
    if active["status"] == "PENDING_ENTRY":
        if is_limit_mode:
            penetration = max(0, int(limit_fill_ticks)) * max(0.0, float(tick_size))
            if is_tick and entry_fill_ref is not None:
                if penetration > 0.0:
                    touched = (entry_fill_ref <= entry_price - penetration) if is_long else (entry_fill_ref >= entry_price + penetration)
                else:
                    touched = (entry_fill_ref <= entry_price) if is_long else (entry_fill_ref >= entry_price)
            else:
                if penetration > 0.0:
                    touched = (bar_low <= entry_price - penetration) if is_long else (bar_high >= entry_price + penetration)
                else:
                    touched = bar_low <= entry_price <= bar_high
                if not touched and entry_fill_ref is not None:
                    if penetration > 0.0:
                        touched = (entry_fill_ref <= entry_price - penetration) if is_long else (entry_fill_ref >= entry_price + penetration)
                    else:
                        touched = (entry_fill_ref <= entry_price) if is_long else (entry_fill_ref >= entry_price)
        else:
            if is_tick and entry_fill_ref is not None:
                touched = (zone_bottom <= entry_fill_ref <= zone_top) or (entry_fill_ref <= zone_top if is_long else entry_fill_ref >= zone_bottom)
            else:
                touched = bar_low <= zone_top and bar_high >= zone_bottom

        if is_tick and exit_ref is not None:
            hit_sl_price = (exit_ref <= sl) if is_long else (exit_ref >= sl)
            hit_tp_before_entry = (exit_ref >= tp1 and not touched) if is_long else (exit_ref <= tp1 and not touched)
        else:
            hit_sl_price = (bar_low <= sl) if is_long else (bar_high >= sl)
            hit_tp_before_entry = (bar_high >= tp1 and not touched) if is_long else (bar_low <= tp1 and not touched)

        invalid_close = (not is_tick) and (not touched) and ((bar_close < zone_bottom) if is_long else (bar_close > zone_top))

        # If limit/zone filled AND SL hit on same bar/tick -> conservatively SL_HIT
        if touched and hit_sl_price:
            g_r, n_r = compute_leg_r(
                direction, entry_price, sl, sl, fraction=1.0,
                entry_fee_pct=entry_fee, exit_fee_pct=taker_fee_pct,
                entry_slippage_pct=entry_slip, exit_slippage_pct=slippage_pct,
            )
            active["status"] = "SL_HIT"
            active["outcome"] = "SL_HIT"
            active["entry_touched"] = True
            active["entry_touched_ts"] = now_ts
            active["closed_ts"] = now_ts
            active["closed_price"] = sl
            active["gross_r"] = round(g_r, 4)
            active["realized_r"] = round(n_r, 4)
            return {
                "action": "signal_sl_hit",
                "signal": active,
                "event": "SL_HIT",
                "cooldown_until_ts": now_ts + cooldown_secs,
            }, {"event": "SL_HIT", "detail": f"Entry zone touched and stop loss hit at {sl:,.0f}"}

        if hit_sl_price or invalid_close:
            active["status"] = "INVALIDATED"
            active["outcome"] = "INVALIDATED"
            active["closed_ts"] = now_ts
            active["closed_price"] = exit_ref if (is_tick and exit_ref is not None) else bar_close
            active["gross_r"] = 0.0
            active["realized_r"] = 0.0
            return {
                "action": "signal_invalidated",
                "signal": active,
                "event": "INVALIDATED",
                "cooldown_until_ts": now_ts + cooldown_secs,
            }, {"event": "INVALIDATED", "detail": "Setup invalidated / SL breached before entry"}

        if touched:
            active["status"] = "ACTIVE"
            active["entry_touched"] = True
            active["entry_touched_ts"] = now_ts
            fill_px = entry_fill_ref if entry_fill_ref is not None else entry_price
            return {
                "action": "monitoring_active",
                "signal": active,
                "event": "ENTRY_TOUCHED",
            }, {"event": "ENTRY_TOUCHED", "detail": f"ENTRY ZONE TOUCHED at {fill_px:,.2f} [{zone_bottom:,.0f} - {zone_top:,.0f}]"}

        # Optional chase protection: price moved > chase_protection_r * R beyond entry toward TP without fill
        if chase_protection_enabled and chase_protection_r > 0:
            risk_dist = abs(entry_price - sl)
            chase_ref = exit_ref if exit_ref is not None else bar_close
            if risk_dist > 0 and chase_ref is not None:
                favorable_move = (chase_ref - entry_price) if is_long else (entry_price - chase_ref)
                if favorable_move > chase_protection_r * risk_dist:
                    active["status"] = "CANCELLED"
                    active["outcome"] = "CANCELLED"
                    active["closed_ts"] = now_ts
                    active["closed_price"] = chase_ref
                    active["gross_r"] = 0.0
                    active["realized_r"] = 0.0
                    return {
                        "action": "signal_cancelled",
                        "signal": active,
                        "event": "CANCELLED",
                        "cooldown_until_ts": now_ts + cooldown_secs,
                    }, {"event": "CANCELLED", "detail": f"CANCELLED - missed (moved {favorable_move / risk_dist:.2f}R beyond entry without fill)"}

        if hit_tp_before_entry:
            active["status"] = "EXPIRED"
            active["outcome"] = "EXPIRED"
            active["closed_ts"] = now_ts
            active["closed_price"] = exit_ref if (is_tick and exit_ref is not None) else bar_close
            active["gross_r"] = 0.0
            active["realized_r"] = 0.0
            return {
                "action": "signal_expired",
                "signal": active,
                "event": "EXPIRED",
                "cooldown_until_ts": now_ts + cooldown_secs,
            }, {"event": "EXPIRED", "detail": "TP1 reached before entry zone retracement"}

        expiry_ts = int(active.get("expiry_ts") or (int(active.get("created_ts", now_ts)) + max_pending_secs))
        if now_ts >= expiry_ts:
            active["status"] = "EXPIRED"
            active["outcome"] = "EXPIRED"
            active["closed_ts"] = now_ts
            active["closed_price"] = exit_ref if (is_tick and exit_ref is not None) else bar_close
            active["gross_r"] = 0.0
            active["realized_r"] = 0.0
            return {
                "action": "signal_expired",
                "signal": active,
                "event": "EXPIRED",
                "cooldown_until_ts": now_ts + cooldown_secs,
            }, {"event": "EXPIRED", "detail": "Max pending window elapsed without entry"}

        return {"action": "monitoring_pending", "signal": active}, None

    # 2. Active Signal lifecycle
    if active["status"] == "ACTIVE":
        tp1_already_hit = bool(active.get("tp1_hit", False))
        effective_sl = entry_price if tp1_already_hit else sl
        if is_tick and exit_ref is not None:
            hit_sl = (exit_ref <= effective_sl) if is_long else (exit_ref >= effective_sl)
            hit_tp2 = (exit_ref >= tp2) if is_long else (exit_ref <= tp2)
            hit_tp1 = (exit_ref >= tp1) if is_long else (exit_ref <= tp1)
        else:
            hit_sl = (bar_low <= effective_sl) if is_long else (bar_high >= effective_sl)
            hit_tp2 = (bar_high >= tp2) if is_long else (bar_low <= tp2)
            hit_tp1 = (bar_high >= tp1) if is_long else (bar_low <= tp1)

        if hit_sl:
            if tp1_already_hit:
                g_r, n_r = compute_partial_exit_r(
                    direction, entry_price, sl, tp1, entry_price,
                    tp1_fraction=tp1_fraction,
                    entry_fee_pct=entry_fee, tp1_exit_fee_pct=tp_fee, second_exit_fee_pct=taker_fee_pct,
                    entry_slippage_pct=entry_slip, tp1_slippage_pct=tp_slip, second_slippage_pct=slippage_pct,
                )
                detail = f"Partial {tp1_fraction*100:.0f}% TP1 + remainder stopped at breakeven"
                event_name = "TP1_HIT"
                active["status"] = "TP1_HIT"
                active["outcome"] = "TP1_HIT"
            else:
                g_r, n_r = compute_leg_r(
                    direction, entry_price, sl, sl, fraction=1.0,
                    entry_fee_pct=entry_fee, exit_fee_pct=taker_fee_pct,
                    entry_slippage_pct=entry_slip, exit_slippage_pct=slippage_pct,
                )
                detail = f"Stop loss hit at {sl:,.0f}"
                event_name = "SL_HIT"
                active["status"] = "SL_HIT"
                active["outcome"] = "SL_HIT"

            active["gross_r"] = round(g_r, 4)
            active["realized_r"] = round(n_r, 4)
            active["closed_ts"] = now_ts
            active["closed_price"] = effective_sl
            return {
                "action": f"signal_{event_name.lower()}",
                "signal": active,
                "event": event_name,
                "cooldown_until_ts": now_ts + cooldown_secs,
            }, {"event": event_name, "detail": detail}

        if hit_tp2:
            active["tp1_hit"] = True
            if not active.get("tp1_hit_ts"):
                active["tp1_hit_ts"] = now_ts
            g_r, n_r = compute_partial_exit_r(
                direction, entry_price, sl, tp1, tp2,
                tp1_fraction=tp1_fraction,
                entry_fee_pct=entry_fee, tp1_exit_fee_pct=tp_fee, second_exit_fee_pct=tp_fee,
                entry_slippage_pct=entry_slip, tp1_slippage_pct=tp_slip, second_slippage_pct=tp_slip,
            )
            active["status"] = "TP2_HIT"
            active["outcome"] = "TP2_HIT"
            active["closed_ts"] = now_ts
            active["closed_price"] = tp2
            active["gross_r"] = g_r
            active["realized_r"] = n_r
            return {
                "action": "signal_tp2_hit",
                "signal": active,
                "event": "TP2_HIT",
                "cooldown_until_ts": now_ts + cooldown_secs,
            }, {"event": "TP2_HIT", "detail": f"Final liquidity pool target {tp2:,.0f} reached"}

        if hit_tp1 and not tp1_already_hit:
            active["tp1_hit"] = True
            active["tp1_hit_ts"] = now_ts
            # Book floating partial realized if closed later at BE
            g_r, n_r = compute_partial_exit_r(
                direction, entry_price, sl, tp1, entry_price,
                tp1_fraction=tp1_fraction,
                entry_fee_pct=entry_fee, tp1_exit_fee_pct=tp_fee, second_exit_fee_pct=taker_fee_pct,
                entry_slippage_pct=entry_slip, tp1_slippage_pct=tp_slip, second_slippage_pct=slippage_pct,
            )
            active["gross_r"] = g_r
            active["realized_r"] = n_r
            return {
                "action": "signal_tp1_hit",
                "signal": active,
                "event": "TP1_HIT",
            }, {"event": "TP1_HIT", "detail": f"TP1 {tp1:,.0f} reached; SL moved to BE, tracking TP2 {tp2:,.0f}"}

        return {"action": "monitoring_active", "signal": active}, None

    return {"action": "idle"}, None


class SignalOnlyEngine:
    def __init__(
        self,
        cfg: AppConfig,
        client: DeltaClient,
        logger: Optional[SignalLogger] = None,
        notifier: Optional[TelegramNotifier] = None,
        bucket_stats: Optional[BucketStatsTracker] = None,
        price_feed: Optional[PriceFeed] = None,
    ):
        self.cfg = cfg
        self.client = client
        self.signal_logger = logger or SignalLogger(cfg.signals_log_file)
        self.notifier = notifier or telegram_notifier
        self.price_feed = price_feed
        self.smc_strategy = SmcStrategy(cfg.strategy, cfg.risk)
        if bucket_stats is not None:
            self.bucket_stats = bucket_stats
        else:
            default_bucket_path = (
                self.signal_logger.log_path.parent / "bucket_stats.json"
                if logger is not None
                else cfg.stats.bucket_stats_file
            )
            self.bucket_stats = BucketStatsTracker(cfg.stats, storage_path=default_bucket_path, auto_load=True)

        self.btc_product_id: Optional[int] = None
        self.btc_symbol: str = cfg.strategy.symbol or "BTCUSD"
        self.last_cooldown_until_ts: int = 0
        self.last_price: Optional[float] = None
        self.last_diagnostic: Dict[str, Any] = {}
        self._last_slow_candle_ts: Optional[int] = None

    def initialize(self):
        """Read-only initialization (discovers BTCUSD product ID without auth calls)."""
        self.btc_product_id = self.client.get_btc_product_id()
        self.btc_symbol = self.client._btc_symbol
        if self.price_feed is not None:
            self.price_feed.symbol = self.btc_symbol
        log.info(
            "SignalOnlyEngine initialized (product_id=%d, symbol=%s, execution_enabled=%s)",
            self.btc_product_id,
            self.btc_symbol,
            self.cfg.execution_enabled,
        )

    def _safe_notify_new(self, sig_doc: Dict[str, Any]) -> None:
        text = self.notifier.format_new_signal(sig_doc)
        self.notifier.send_message(text)

    def _safe_notify_followup(self, sig_doc: Dict[str, Any], event: str, detail: str = "") -> None:
        text = self.notifier.format_followup(sig_doc, event, detail=detail)
        self.notifier.send_message(text)

    def _read_live_quotes(self, now_ts: Optional[float] = None) -> Tuple[Optional[float], Optional[float], Optional[float], bool]:
        """Read (last_price, bid, ask, is_stale) from single price source of truth."""
        if self.price_feed is not None:
            m = self.price_feed.get_metrics(now_ts=now_ts)
            lp = m.get("last_price")
            if lp is not None:
                self.last_price = float(lp)
            return lp, m.get("bid"), m.get("ask"), bool(m.get("is_stale"))

        try:
            ticker = self.client.get_ticker(self.btc_symbol)
            quotes = ticker.get("quotes") if isinstance(ticker.get("quotes"), dict) else {}
            bid_val = quotes.get("best_bid") or ticker.get("best_bid")
            ask_val = quotes.get("best_ask") or ticker.get("best_ask")
            lp_raw = ticker.get("close") or ticker.get("last_price") or ticker.get("mark_price")
            lp = float(lp_raw) if lp_raw is not None else None
            bid = float(bid_val) if bid_val is not None else None
            ask = float(ask_val) if ask_val is not None else None
            if lp is not None:
                self.last_price = lp
            return lp, bid, ask, (lp is None)
        except Exception:
            return None, None, None, True

    def _evaluate_active_signal(
        self,
        active: Dict[str, Any],
        bar_high: float,
        bar_low: float,
        bar_close: float,
        now_ts: int,
        bid: Optional[float] = None,
        ask: Optional[float] = None,
        last_price: Optional[float] = None,
        is_tick: bool = False,
    ) -> Dict[str, Any]:
        """Advance PENDING_ENTRY or ACTIVE signal state and persist/notify on transitions."""
        update, notif = advance_signal_lifecycle(
            active=active,
            bar_high=bar_high,
            bar_low=bar_low,
            bar_close=bar_close,
            now_ts=now_ts,
            cooldown_bars=self.cfg.strategy.signal_cooldown_bars,
            expiry_bars=self.cfg.strategy.signal_expiry_bars,
            tp1_fraction=self.cfg.risk.tp1_fraction,
            taker_fee_pct=self.cfg.risk.taker_fee_pct,
            maker_fee_pct=self.cfg.risk.maker_fee_pct,
            slippage_pct=self.cfg.risk.slippage_pct,
            entry_order_type=self.cfg.strategy.entry_order_type,
            limit_fill_ticks=self.cfg.strategy.limit_fill_ticks,
            tick_size=self.cfg.strategy.tick_size,
            bar_secs=3600 if self.cfg.strategy.timeframe == "1h" else 900,
            bid=bid,
            ask=ask,
            last_price=last_price,
            is_tick=is_tick,
            chase_protection_enabled=bool(getattr(self.cfg.strategy, "chase_protection_enabled", False)),
            chase_protection_r=float(getattr(self.cfg.strategy, "chase_protection_r", 0.5)),
        )
        if "cooldown_until_ts" in update:
            self.last_cooldown_until_ts = update.pop("cooldown_until_ts")
        if notif is not None:
            self.signal_logger.upsert_signal(active)
            if active.get("status") in ("TP1_HIT", "TP2_HIT", "SL_HIT", "EXPIRED", "INVALIDATED", "CANCELLED"):
                try:
                    if self.bucket_stats is not None:
                        self.bucket_stats.update_from_signal(active, save=True)
                except Exception as e:
                    log.warning("Incremental bucket stats update skipped: %s", e)
            self._safe_notify_followup(active, notif["event"], notif["detail"])
        return update

    def run_fast_tick(self, now_ts: Optional[int] = None) -> Dict[str, Any]:
        """
        Fast path: runs ONLY while a signal is PENDING_ENTRY or ACTIVE.
        Evaluates live WebSocket tick (bid/ask/last_price) for zone touch/fill,
        TP1, TP2, SL, chase protection, invalidation, and expiry.
        """
        ts_now = int(time.time() if now_ts is None else now_ts)
        active_sig = self.signal_logger.get_active_signal()
        if active_sig is None:
            return {"timestamp": ts_now, "status": "ok", "action": "idle", "mode": "SIGNAL_ONLY"}

        live_p, bid, ask, is_stale = self._read_live_quotes(now_ts=ts_now)
        if live_p is None:
            return {
                "timestamp": ts_now,
                "status": "ok",
                "action": "stale_feed",
                "reason": "STALE FEED",
                "mode": "SIGNAL_ONLY",
            }

        hi = max(v for v in (live_p, bid, ask) if v is not None)
        lo = min(v for v in (live_p, bid, ask) if v is not None)
        update = self._evaluate_active_signal(
            active=active_sig,
            bar_high=hi,
            bar_low=lo,
            bar_close=live_p,
            now_ts=ts_now,
            bid=bid,
            ask=ask,
            last_price=live_p,
            is_tick=True,
        )
        diag = dict(self.last_diagnostic or {})
        diag.update({
            "timestamp": ts_now,
            "price": live_p,
            "bid": bid,
            "ask": ask,
            "feed_status": "STALE FEED" if is_stale else "LIVE",
            "active_signal_id": active_sig.get("id"),
            "status": active_sig.get("status"),
            "loop_path": "fast_tick",
        })
        self.last_diagnostic = diag
        return {
            "timestamp": ts_now,
            "status": "ok",
            "mode": "SIGNAL_ONLY",
            **update,
            "diagnostic": diag,
        }

    def run_slow_scan(
        self,
        now_ts: Optional[int] = None,
        closed_candle_ts: Optional[int] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Slow path: triggered on 15m candle close (WS candlestick event or HH:MM:03 UTC).
        Uses strictly closed 15m/1h/4h candles from PriceFeed cache, pauses if feed age > 5s,
        and enforces manual Limit-Order Plan distance/approach checks before alerting.
        """
        if self.btc_product_id is None:
            self.initialize()

        ts_now = int(time.time() if now_ts is None else now_ts)
        result: Dict[str, Any] = {"timestamp": ts_now, "status": "ok", "action": "none", "mode": "SIGNAL_ONLY"}

        active_sig = self.signal_logger.get_active_signal()
        if active_sig is not None:
            return self.run_fast_tick(now_ts=ts_now)

        live_p, bid, ask, is_stale = self._read_live_quotes(now_ts=ts_now)
        if self.price_feed is not None and is_stale:
            result["action"] = "stale_feed"
            result["reason"] = "STALE FEED"
            self.last_diagnostic = {
                **(self.last_diagnostic or {}),
                "timestamp": ts_now,
                "price": live_p,
                "feed_status": "STALE FEED",
                "reason": "STALE FEED",
                "loop_path": "slow_scan",
            }
            return result

        if self.price_feed is not None:
            self.price_feed.ensure_candles_fresh(now_ts=ts_now)
            df_15m = self.price_feed.get_closed_candles("15m", now_ts=ts_now)
            df_1h = self.price_feed.get_closed_candles("1h", now_ts=ts_now)
            df_4h = self.price_feed.get_closed_candles("4h", now_ts=ts_now)
            if df_4h is not None and len(df_4h) < 25:
                df_4h = None
        else:
            df_15m = self.client.get_candles(symbol=self.btc_symbol, resolution="15m", limit=250)
            df_1h = self.client.get_candles(symbol=self.btc_symbol, resolution="1h", limit=150)
            df_4h = None

        if df_15m is None or df_15m.empty:
            result["status"] = "error"
            result["reason"] = "Empty closed 15m candle data"
            return result

        latest_bar_ts = int(df_15m["time"].iloc[-1]) if "time" in df_15m.columns else (closed_candle_ts or ts_now)
        if not force and self._last_slow_candle_ts == latest_bar_ts:
            result["action"] = "already_scanned"
            result["reason"] = f"Closed candle {latest_bar_ts} already scanned"
            return result
        self._last_slow_candle_ts = latest_bar_ts

        regime = detect_regime(df_15m)
        adx_val = float(adx(df_15m, 14).iloc[-1]) if len(df_15m) >= 15 else 0.0
        atr_val = float(atr(df_15m, 14).iloc[-1]) if len(df_15m) >= 15 else 0.0

        if live_p is None:
            live_p = float(df_15m["close"].iloc[-1])
            self.last_price = live_p

        if ts_now < self.last_cooldown_until_ts:
            rem = self.last_cooldown_until_ts - ts_now
            result["action"] = "cooldown"
            result["reason"] = f"Cooldown active ({rem}s remaining)"
            self.last_diagnostic = {
                "timestamp": ts_now,
                "price": live_p,
                "regime": regime.value,
                "adx": round(adx_val, 2),
                "atr": round(atr_val, 2),
                "cooldown_sec": rem,
                "feed_status": "STALE FEED" if is_stale else "LIVE",
                "loop_path": "slow_scan",
            }
            return result

        if regime in (MarketRegime.CHAOS, MarketRegime.UNKNOWN):
            result["action"] = "stay_flat"
            result["reason"] = f"Regime is {regime.value} (Blocked)"
            self.last_diagnostic = {
                "timestamp": ts_now,
                "price": live_p,
                "regime": regime.value,
                "adx": round(adx_val, 2),
                "atr": round(atr_val, 2),
                "reason": result["reason"],
                "feed_status": "STALE FEED" if is_stale else "LIVE",
                "loop_path": "slow_scan",
            }
            return result

        smc_sig = self.smc_strategy.evaluate(df_15m, df_1h, df_4h=df_4h, allow_pending_zone=True)
        result["smc"] = smc_sig.to_dict()

        if smc_sig.action == "flat":
            result["action"] = "stay_flat"
            result["reason"] = smc_sig.reason
            self.last_diagnostic = {
                "timestamp": ts_now,
                "price": live_p,
                "regime": regime.value,
                "adx": round(adx_val, 2),
                "atr": round(atr_val, 2),
                "smc": smc_sig.to_dict(),
                "feed_status": "STALE FEED" if is_stale else "LIVE",
                "loop_path": "slow_scan",
            }
            return result

        plan_ok, plan_reason = evaluate_limit_order_plan(
            smc_sig=smc_sig,
            live_price=live_p,
            bid=bid,
            ask=ask,
            atr_val=atr_val,
            min_distance_to_zone_atr=float(getattr(self.cfg.strategy, "min_distance_to_zone_atr", 0.25)),
        )
        if not plan_ok:
            log.info("Limit-order plan skipped: %s (live=%.2f entry=%.2f zone=%s)", plan_reason, live_p, smc_sig.entry_price or 0.0, smc_sig.entry_zone)
            result["action"] = "stay_flat"
            result["reason"] = plan_reason
            self.last_diagnostic = {
                "timestamp": ts_now,
                "price": live_p,
                "regime": regime.value,
                "adx": round(adx_val, 2),
                "atr": round(atr_val, 2),
                "smc": smc_sig.to_dict(),
                "plan_skip_reason": plan_reason,
                "feed_status": "STALE FEED" if is_stale else "LIVE",
                "loop_path": "slow_scan",
            }
            return result

        sig_doc = build_signal_record(
            smc_sig=smc_sig,
            symbol=self.btc_symbol,
            timeframe=self.cfg.strategy.timeframe,
            now_ts=ts_now,
            regime_name=regime.value,
            expiry_bars=self.cfg.strategy.signal_expiry_bars,
            created_price=live_p,
            atr_at_created=atr_val,
        )

        self.signal_logger.upsert_signal(sig_doc)
        self._safe_notify_new(sig_doc)

        result["action"] = "new_signal"
        result["signal"] = sig_doc
        self.last_diagnostic = {
            "timestamp": ts_now,
            "price": live_p,
            "regime": regime.value,
            "adx": round(adx_val, 2),
            "atr": round(atr_val, 2),
            "smc": smc_sig.to_dict(),
            "active_signal_id": sig_doc["id"],
            "feed_status": "STALE FEED" if is_stale else "LIVE",
            "loop_path": "slow_scan",
        }
        return result

    def run_cycle(self) -> Dict[str, Any]:
        """Synchronous compatibility cycle (used by legacy tests & direct callers)."""
        if self.btc_product_id is None:
            self.initialize()

        now_ts = int(time.time())
        result: Dict[str, Any] = {"timestamp": now_ts, "status": "ok", "action": "none", "mode": "SIGNAL_ONLY"}

        try:
            if self.price_feed is not None:
                active_sig = self.signal_logger.get_active_signal()
                if active_sig is not None:
                    return self.run_fast_tick(now_ts=now_ts)
                return self.run_slow_scan(now_ts=now_ts, force=True)

            df_15m = self.client.get_candles(symbol=self.btc_symbol, resolution="15m", limit=200)
            df_1h = self.client.get_candles(symbol=self.btc_symbol, resolution="1h", limit=120)

            if df_15m.empty:
                result["status"] = "error"
                result["reason"] = "Empty 15m candle data"
                return result

            bar_high = float(df_15m["high"].iloc[-1])
            bar_low = float(df_15m["low"].iloc[-1])
            bar_close = float(df_15m["close"].iloc[-1])

            live_p, bid, ask, _ = self._read_live_quotes(now_ts=now_ts)
            if live_p is not None:
                self.last_price = live_p
                bar_high = max(bar_high, live_p)
                bar_low = min(bar_low, live_p)
                bar_close = live_p
            else:
                live_p = bar_close
                self.last_price = bar_close

            regime = detect_regime(df_15m)
            adx_val = float(adx(df_15m, 14).iloc[-1]) if len(df_15m) >= 15 else 0.0
            atr_val = float(atr(df_15m, 14).iloc[-1]) if len(df_15m) >= 15 else 0.0

            active_sig = self.signal_logger.get_active_signal()
            if active_sig is not None:
                update = self._evaluate_active_signal(
                    active_sig, bar_high, bar_low, bar_close, now_ts,
                    bid=bid, ask=ask, last_price=live_p, is_tick=False,
                )
                result.update(update)
                result["diagnostic"] = {
                    "timestamp": now_ts,
                    "price": self.last_price,
                    "regime": regime.value,
                    "adx": round(adx_val, 2),
                    "atr": round(atr_val, 2),
                    "active_signal_id": active_sig.get("id"),
                    "status": active_sig.get("status"),
                }
                self.last_diagnostic = result["diagnostic"]
                return result

            if now_ts < self.last_cooldown_until_ts:
                rem = self.last_cooldown_until_ts - now_ts
                result["action"] = "cooldown"
                result["reason"] = f"Cooldown active ({rem}s remaining)"
                result["diagnostic"] = {"timestamp": now_ts, "price": self.last_price, "regime": regime.value, "cooldown_sec": rem}
                self.last_diagnostic = result["diagnostic"]
                return result

            if regime in (MarketRegime.CHAOS, MarketRegime.UNKNOWN):
                result["action"] = "stay_flat"
                result["reason"] = f"Regime is {regime.value} (Blocked)"
                self.last_diagnostic = {"timestamp": now_ts, "price": self.last_price, "regime": regime.value, "reason": result["reason"]}
                return result

            smc_sig = self.smc_strategy.evaluate(df_15m, df_1h, allow_pending_zone=True)
            result["smc"] = smc_sig.to_dict()

            if smc_sig.action == "flat":
                result["action"] = "stay_flat"
                result["reason"] = smc_sig.reason
                self.last_diagnostic = {
                    "timestamp": now_ts,
                    "price": self.last_price,
                    "regime": regime.value,
                    "adx": round(adx_val, 2),
                    "atr": round(atr_val, 2),
                    "smc": smc_sig.to_dict(),
                }
                return result

            plan_ok, plan_reason = evaluate_limit_order_plan(
                smc_sig=smc_sig,
                live_price=live_p,
                bid=bid,
                ask=ask,
                atr_val=atr_val,
                min_distance_to_zone_atr=float(getattr(self.cfg.strategy, "min_distance_to_zone_atr", 0.25)),
            )
            if not plan_ok:
                result["action"] = "stay_flat"
                result["reason"] = plan_reason
                self.last_diagnostic = {
                    "timestamp": ts_now if "ts_now" in locals() else now_ts,
                    "price": self.last_price,
                    "regime": regime.value,
                    "adx": round(adx_val, 2),
                    "atr": round(atr_val, 2),
                    "smc": smc_sig.to_dict(),
                    "plan_skip_reason": plan_reason,
                }
                return result

            sig_doc = build_signal_record(
                smc_sig=smc_sig,
                symbol=self.btc_symbol,
                timeframe=self.cfg.strategy.timeframe,
                now_ts=now_ts,
                regime_name=regime.value,
                expiry_bars=self.cfg.strategy.signal_expiry_bars,
                created_price=live_p,
                atr_at_created=atr_val,
            )

            self.signal_logger.upsert_signal(sig_doc)
            self._safe_notify_new(sig_doc)

            result["action"] = "new_signal"
            result["signal"] = sig_doc
            self.last_diagnostic = {
                "timestamp": now_ts,
                "price": self.last_price,
                "regime": regime.value,
                "adx": round(adx_val, 2),
                "atr": round(atr_val, 2),
                "smc": smc_sig.to_dict(),
                "active_signal_id": sig_doc["id"],
            }
            return result

        except Exception as e:
            log.error("Error in SignalOnlyEngine cycle: %s", e)
            result["status"] = "error"
            result["reason"] = str(e)
            return result
