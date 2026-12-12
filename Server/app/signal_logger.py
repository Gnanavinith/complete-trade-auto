"""
Signal Logger & Performance Stats Calculator.
Persists every SMC signal and its outcome (TP1_HIT, TP2_HIT, SL_HIT, EXPIRED, INVALIDATED)
to a local JSON file (and MongoDB when connected) so performance can be audited in Phase 1.
"""
import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import config

log = logging.getLogger("signal_logger")


class SignalLogger:
    def __init__(self, log_file: Optional[str] = None):
        self.log_path = Path(log_file or config.signals_log_file)
        self._lock = threading.Lock()
        self._signals: List[Dict[str, Any]] = []
        self._load()

    def _load(self):
        with self._lock:
            if not self.log_path.exists():
                self._signals = []
                return
            try:
                raw = json.loads(self.log_path.read_text(encoding="utf-8"))
                self._signals = raw if isinstance(raw, list) else []
            except Exception as e:
                log.warning("Could not read signals log %s: %s", self.log_path, e)
                self._signals = []

    def _flush(self):
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.log_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(self._signals, indent=2), encoding="utf-8")
            tmp_path.replace(self.log_path)
        except Exception as e:
            log.error("Failed to persist signals to %s: %s", self.log_path, e)

    def upsert_signal(self, signal_doc: Dict[str, Any]):
        """Insert a new signal or update an existing one by id."""
        with self._lock:
            sig_id = signal_doc.get("id")
            for idx, existing in enumerate(self._signals):
                if existing.get("id") == sig_id:
                    self._signals[idx] = dict(signal_doc)
                    self._flush()
                    return
            self._signals.insert(0, dict(signal_doc))
            self._flush()

    def get_active_signal(self) -> Optional[Dict[str, Any]]:
        """Return the active (PENDING_ENTRY or ACTIVE) signal if one exists."""
        with self._lock:
            for s in self._signals:
                if s.get("status") in ("PENDING_ENTRY", "ACTIVE"):
                    return dict(s)
        return None

    def get_latest_signal(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self._signals[0]) if self._signals else None

    def list_signals(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(s) for s in self._signals[:limit]]

    def compute_stats(self) -> Dict[str, Any]:
        """Compute Phase 1 win rate, average RR, net R, and max drawdown (in R)."""
        with self._lock:
            all_sigs = [dict(s) for s in self._signals]

        total = len(all_sigs)
        active = [s for s in all_sigs if s.get("status") in ("PENDING_ENTRY", "ACTIVE")]
        closed_outcomes = ("TP1_HIT", "TP2_HIT", "SL_HIT")
        resolved_trades = [s for s in all_sigs if s.get("status") in closed_outcomes]
        expired = [s for s in all_sigs if s.get("status") in ("EXPIRED", "INVALIDATED", "CANCELLED")]

        wins = [s for s in resolved_trades if float(s.get("realized_r") or 0.0) > 0]
        losses = [s for s in resolved_trades if float(s.get("realized_r") or 0.0) <= 0]

        win_rate = (len(wins) / len(resolved_trades) * 100.0) if resolved_trades else 0.0
        avg_realized_r = (
            sum(float(s.get("realized_r") or 0.0) for s in resolved_trades) / len(resolved_trades)
            if resolved_trades
            else 0.0
        )
        avg_planned_rr = (
            sum(float(s.get("rr_ratio") or 0.0) for s in all_sigs) / total
            if total
            else 0.0
        )

        # Chronological R-curve for max drawdown calculation
        chronological = sorted(resolved_trades, key=lambda s: s.get("closed_ts") or s.get("created_ts") or 0)
        cum_r = 0.0
        peak_r = 0.0
        max_dd_r = 0.0
        for s in chronological:
            cum_r += float(s.get("realized_r") or 0.0)
            if cum_r > peak_r:
                peak_r = cum_r
            dd = peak_r - cum_r
            if dd > max_dd_r:
                max_dd_r = dd

        return {
            "total_signals": total,
            "active_count": len(active),
            "resolved_trades": len(resolved_trades),
            "wins": len(wins),
            "losses": len(losses),
            "expired_or_invalidated": len(expired),
            "win_rate_pct": round(win_rate, 2),
            "average_rr": round(avg_realized_r, 2),
            "average_planned_rr": round(avg_planned_rr, 2),
            "net_r": round(cum_r, 2),
            "max_drawdown_r": round(max_dd_r, 2),
        }
