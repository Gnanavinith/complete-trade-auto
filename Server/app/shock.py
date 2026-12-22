"""
Reactive Volatility-Shock Guard (Self-Contained / Portable).

Triggers SHOCK when any configured condition holds:
  1) Last closed 15m candle range >= SHOCK_RANGE_ATR (default 3.0) * ATR(14)
  2) Price moved >= SHOCK_PCT (default 2.0%) within the last 4 bars
  3) (Live-only, if available) Open interest changed >= SHOCK_OI_PCT (default 5.0%) in 1 hour
  4) (Live-only, if available) |funding_rate| >= SHOCK_FUNDING (default 0.05%)

Unavailable live fields are skipped cleanly and logged in `fields_in_use`.
On trigger, blocks new signals for SHOCK_COOLDOWN_BARS (default 8 bars) with reason VOLATILITY_SHOCK.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import logging
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from app.config import ShockConfig, config as app_config
from app.indicators import atr

log = logging.getLogger("shock")


@dataclass
class ShockStatus:
    active: bool
    newly_triggered: bool
    reason_code: Optional[str]
    triggers: List[str]
    fields_in_use: List[str]
    fields_skipped: List[str]
    cooldown_until_ts: int
    range_atr_ratio: Optional[float] = None
    move_pct: Optional[float] = None
    oi_change_1h_pct: Optional[float] = None
    funding_rate_pct: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class VolatilityShockGuard:
    """Causal, reactive volatility-shock detector with bar-based cooldown."""

    def __init__(self, cfg: Optional[ShockConfig] = None):
        self.cfg = cfg or app_config.shock
        self.cooldown_until_ts: int = 0
        self.triggered_at_bar: Optional[int] = None
        self.last_triggers: List[str] = []
        self.last_fields_in_use: List[str] = []
        self._logged_fields_signature: Optional[tuple[str, ...]] = None
        self._oi_shock_latched: bool = False
        self._oi_shock_bar_ts: Optional[int] = None
        self._oi_shock_ref_oi: Optional[float] = None

    def reset(self) -> None:
        self.cooldown_until_ts = 0
        self.triggered_at_bar = None
        self.last_triggers = []
        self.last_fields_in_use = []
        self._oi_shock_latched = False
        self._oi_shock_bar_ts = None
        self._oi_shock_ref_oi = None

    def hydrate_from_state(self, shock_doc: Optional[Dict[str, Any]], now_ts: Optional[int] = None) -> None:
        if not isinstance(shock_doc, dict):
            self.reset()
            return
        until_ts = int(shock_doc.get("until_bar_ts") or 0)
        active = bool(shock_doc.get("active"))
        self._oi_shock_latched = bool(shock_doc.get("oi_shock_latched", False))
        self._oi_shock_bar_ts = shock_doc.get("oi_shock_bar_ts")
        self._oi_shock_ref_oi = shock_doc.get("oi_shock_ref_oi")
        if not active or until_ts <= 0 or (now_ts is not None and int(now_ts) >= until_ts):
            self.cooldown_until_ts = 0
            self.triggered_at_bar = None
            self.last_triggers = []
            return
        self.cooldown_until_ts = until_ts
        self.triggered_at_bar = shock_doc.get("triggered_at_bar")
        self.last_triggers = list(shock_doc.get("triggers") or [])

    def evaluate(
        self,
        df_15m: Optional[pd.DataFrame],
        bar_ts: int,
        bar_secs: int = 900,
        atr_val: Optional[float] = None,
        oi_change_1h_pct: Optional[float] = None,
        funding_rate_pct: Optional[float] = None,
        open_interest: Optional[float] = None,
        oi_window_sec: int = 3600,
    ) -> ShockStatus:
        """
        Evaluate volatility-shock rules on the latest closed candle in `df_15m`
        (plus optional live OI 1h % change and funding rate %).
        """
        if not self.cfg.enabled:
            return ShockStatus(
                active=False,
                newly_triggered=False,
                reason_code=None,
                triggers=[],
                fields_in_use=[],
                fields_skipped=["disabled"],
                cooldown_until_ts=0,
            )

        fields_in_use: List[str] = []
        fields_skipped: List[str] = []
        triggers: List[str] = []
        range_atr_ratio: Optional[float] = None
        move_pct_val: Optional[float] = None

        if df_15m is not None and not df_15m.empty:
            hi = float(df_15m["high"].iloc[-1])
            lo = float(df_15m["low"].iloc[-1])
            bar_range = max(0.0, hi - lo)

            if atr_val is None and len(df_15m) >= 15:
                atr_val = float(atr(df_15m, 14).iloc[-1])

            if atr_val is not None and np.isfinite(atr_val) and atr_val > 0:
                fields_in_use.append("candle_range_atr")
                range_atr_ratio = bar_range / float(atr_val)
                if range_atr_ratio >= float(self.cfg.range_atr_mult):
                    triggers.append(
                        f"range={range_atr_ratio:.2f}x ATR (>= {self.cfg.range_atr_mult:.1f}x)"
                    )
            else:
                fields_skipped.append("candle_range_atr")

            lb = max(1, int(self.cfg.move_lookback_bars))
            if len(df_15m) >= 2:
                fields_in_use.append("price_move_4bar_pct")
                closes = df_15m["close"].iloc[max(0, len(df_15m) - lb - 1) :].to_numpy(dtype=float)
                curr_c = closes[-1]
                prev_c = closes[:-1]
                valid_prev = prev_c[prev_c > 0]
                if len(valid_prev) > 0:
                    moves = np.abs(curr_c - valid_prev) / valid_prev * 100.0
                    move_pct_val = float(np.max(moves))
                    if move_pct_val >= float(self.cfg.move_pct):
                        triggers.append(
                            f"move={move_pct_val:.2f}% in <={lb} bars (>= {self.cfg.move_pct:.1f}%)"
                        )
            else:
                fields_skipped.append("price_move_4bar_pct")
        else:
            fields_skipped.extend(["candle_range_atr", "price_move_4bar_pct"])

        if oi_change_1h_pct is not None and np.isfinite(oi_change_1h_pct):
            fields_in_use.append("oi_1h_pct")
            oi_pct_val = float(oi_change_1h_pct)
            win_sec = max(60, int(oi_window_sec or getattr(self.cfg, "oi_window_sec", 3600)))
            if abs(oi_pct_val) >= float(self.cfg.oi_pct):
                is_new_oi_shock = False
                if not self._oi_shock_latched:
                    is_new_oi_shock = True
                elif self._oi_shock_bar_ts is not None and int(bar_ts) >= int(self._oi_shock_bar_ts) + win_sec:
                    # Previous shock has aged completely out of the rolling 1h window
                    is_new_oi_shock = True
                elif (
                    open_interest is not None
                    and self._oi_shock_ref_oi is not None
                    and float(self._oi_shock_ref_oi) > 0
                ):
                    delta_from_ref = abs(float(open_interest) - float(self._oi_shock_ref_oi)) / float(self._oi_shock_ref_oi) * 100.0
                    if delta_from_ref >= float(self.cfg.oi_pct):
                        is_new_oi_shock = True

                if is_new_oi_shock:
                    triggers.append(
                        f"oi_1h={oi_pct_val:+.2f}% (>= {self.cfg.oi_pct:.1f}%)"
                    )
                    self._oi_shock_latched = True
                    self._oi_shock_bar_ts = int(bar_ts)
                    self._oi_shock_ref_oi = float(open_interest) if (open_interest is not None and float(open_interest) > 0) else None
            else:
                self._oi_shock_latched = False
                self._oi_shock_bar_ts = None
                self._oi_shock_ref_oi = None
        else:
            fields_skipped.append("oi_1h_pct")

        if funding_rate_pct is not None and np.isfinite(funding_rate_pct):
            fields_in_use.append("funding_rate")
            if abs(float(funding_rate_pct)) >= float(self.cfg.funding_pct):
                triggers.append(
                    f"funding={float(funding_rate_pct):+.4f}% (>= {self.cfg.funding_pct:.2f}%)"
                )
        else:
            fields_skipped.append("funding_rate")

        sig = tuple(fields_in_use)
        if sig != self._logged_fields_signature:
            self._logged_fields_signature = sig
            log.info(
                "VolatilityShockGuard active fields=%s | skipped=%s",
                fields_in_use,
                fields_skipped,
            )

        was_active = int(bar_ts) < int(self.cooldown_until_ts)
        newly_triggered = False

        if triggers:
            new_cd = int(bar_ts) + max(1, int(self.cfg.cooldown_bars)) * max(60, int(bar_secs))
            if not was_active:
                newly_triggered = True
                self.triggered_at_bar = int(bar_ts)
            if new_cd > self.cooldown_until_ts:
                self.cooldown_until_ts = new_cd
            self.last_triggers = list(triggers)

        active = bool(triggers) or (int(bar_ts) < int(self.cooldown_until_ts))
        if not active:
            self.last_triggers = []
            self.triggered_at_bar = None

        self.last_fields_in_use = list(fields_in_use)
        return ShockStatus(
            active=active,
            newly_triggered=newly_triggered,
            reason_code="VOLATILITY_SHOCK" if active else None,
            triggers=list(self.last_triggers),
            fields_in_use=fields_in_use,
            fields_skipped=fields_skipped,
            cooldown_until_ts=self.cooldown_until_ts if active else 0,
            range_atr_ratio=round(range_atr_ratio, 3) if range_atr_ratio is not None else None,
            move_pct=round(move_pct_val, 3) if move_pct_val is not None else None,
            oi_change_1h_pct=round(float(oi_change_1h_pct), 3) if oi_change_1h_pct is not None else None,
            funding_rate_pct=round(float(funding_rate_pct), 5) if funding_rate_pct is not None else None,
        )
