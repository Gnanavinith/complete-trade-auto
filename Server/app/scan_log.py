"""
Scan Reject-Reason Log ("why no signal") — Self-Contained / Portable.

- In shared MongoDB mode (`mongo_collection` provided): persists one document per closed
  15m scan in MongoDB `scan_log` / `dev_scan_log` with a 7-day TTL index on `expires_at`
  (expireAfterSeconds=0) and unique index on `bar_ts`.
- In offline/backtest mode without MongoDB: falls back to SQLite `scan_log` table via
  Server/app/migrations/001_create_scan_log.sql.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from pymongo import ASCENDING, DESCENDING

from app.config import ScanLogConfig, config as app_config

log = logging.getLogger("scan_log")

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def apply_scan_log_migration(db_path: str | Path) -> None:
    """Apply SQLite schema migration for the scan_log table."""
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    sql_path = MIGRATIONS_DIR / "001_create_scan_log.sql"
    sql = sql_path.read_text(encoding="utf-8")
    conn = sqlite3.connect(str(target))
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


class ScanLogStore:
    """Thread-safe store for closed 15m scan reject-reason telemetry (MongoDB TTL primary, SQLite offline fallback)."""

    def __init__(
        self,
        cfg: Optional[ScanLogConfig] = None,
        db_path: Optional[str | Path] = None,
        mongo_collection: Any = None,
        is_test: bool = False,
    ):
        self.cfg = cfg or app_config.scan_log
        self.db_path = Path(db_path or self.cfg.db_path)
        self.retention_days = max(1, int(self.cfg.retention_days))
        self.is_test = bool(is_test)
        self._col = mongo_collection
        self._lock = threading.RLock()
        if self._col is not None:
            self._ensure_mongo_indexes()
        else:
            apply_scan_log_migration(self.db_path)

    @property
    def storage_backend(self) -> str:
        return "mongodb" if self._col is not None else "sqlite"

    def set_collection(self, collection: Any, is_test: Optional[bool] = None) -> None:
        with self._lock:
            self._col = collection
            if is_test is not None:
                self.is_test = bool(is_test)
            if self._col is not None:
                self._ensure_mongo_indexes()
            else:
                apply_scan_log_migration(self.db_path)

    def _ensure_mongo_indexes(self) -> None:
        if self._col is None:
            return
        try:
            self._col.create_index("bar_ts", unique=True)
            self._col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
        except Exception as e:
            log.debug("ScanLogStore index creation skipped: %s", e)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def record_scan(
        self,
        bar_ts: int,
        regime: str,
        htf_bias: str,
        session: str,
        price: Optional[float],
        atr: Optional[float],
        status: str,
        reason_codes: List[str],
        scanned_at_ts: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Upsert one row per closed 15m bar and retain `retention_days` of history."""
        ts_now = int(time.time() if scanned_at_ts is None else scanned_at_ts)
        b_ts = int(bar_ts)
        deduped_codes: List[str] = []
        for c in reason_codes:
            code = str(c or "").strip().upper()
            if code and code not in deduped_codes:
                deduped_codes.append(code)

        row_dict: Dict[str, Any] = {
            "bar_ts": b_ts,
            "bar_iso": datetime.fromtimestamp(b_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "scanned_at_ts": ts_now,
            "regime": str(regime or "UNKNOWN"),
            "htf_bias": str(htf_bias or "NEUTRAL"),
            "session": str(session or "NONE"),
            "price": round(float(price), 2) if price is not None else None,
            "atr": round(float(atr), 4) if atr is not None else None,
            "status": str(status or "SCANNED"),
            "reason_codes": deduped_codes,
            "details": details or {},
        }
        if self.is_test:
            row_dict["is_test"] = True

        with self._lock:
            if self._col is not None:
                mongo_doc = {
                    **row_dict,
                    "expires_at": datetime.fromtimestamp(b_ts, tz=timezone.utc) + timedelta(days=self.retention_days),
                }
                self._col.update_one({"bar_ts": b_ts}, {"$set": mongo_doc}, upsert=True)
                return row_dict

            cutoff_ts = b_ts - self.retention_days * 86400
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO scan_log (
                        bar_ts, scanned_at_ts, regime, htf_bias, session,
                        price, atr, status, reason_codes, details
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bar_ts) DO UPDATE SET
                        scanned_at_ts = excluded.scanned_at_ts,
                        regime = excluded.regime,
                        htf_bias = excluded.htf_bias,
                        session = excluded.session,
                        price = excluded.price,
                        atr = excluded.atr,
                        status = excluded.status,
                        reason_codes = excluded.reason_codes,
                        details = excluded.details
                    """,
                    (
                        row_dict["bar_ts"],
                        row_dict["scanned_at_ts"],
                        row_dict["regime"],
                        row_dict["htf_bias"],
                        row_dict["session"],
                        row_dict["price"],
                        row_dict["atr"],
                        row_dict["status"],
                        json.dumps(deduped_codes),
                        json.dumps(row_dict["details"]),
                    ),
                )
                conn.execute("DELETE FROM scan_log WHERE bar_ts < ?", (cutoff_ts,))
                conn.commit()
            finally:
                conn.close()
        return row_dict

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        codes_raw = row["reason_codes"]
        details_raw = row["details"]
        try:
            codes = json.loads(codes_raw) if codes_raw else []
        except Exception:
            codes = []
        try:
            details = json.loads(details_raw) if details_raw else {}
        except Exception:
            details = {}
        return {
            "id": row["id"],
            "bar_ts": row["bar_ts"],
            "bar_iso": datetime.fromtimestamp(int(row["bar_ts"]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "scanned_at_ts": row["scanned_at_ts"],
            "regime": row["regime"],
            "htf_bias": row["htf_bias"],
            "session": row["session"],
            "price": row["price"],
            "atr": row["atr"],
            "status": row["status"],
            "reason_codes": codes,
            "details": details,
        }

    @staticmethod
    def _mongo_doc_to_dict(doc: Dict[str, Any]) -> Dict[str, Any]:
        b_ts = int(doc.get("bar_ts") or 0)
        return {
            "bar_ts": b_ts,
            "bar_iso": doc.get("bar_iso") or datetime.fromtimestamp(b_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "scanned_at_ts": doc.get("scanned_at_ts"),
            "regime": doc.get("regime"),
            "htf_bias": doc.get("htf_bias"),
            "session": doc.get("session"),
            "price": doc.get("price"),
            "atr": doc.get("atr"),
            "status": doc.get("status"),
            "reason_codes": list(doc.get("reason_codes") or []),
            "details": dict(doc.get("details") or {}),
            **({"is_test": bool(doc.get("is_test"))} if "is_test" in doc else {}),
        }

    def query(
        self,
        from_ts: Optional[int] = None,
        to_ts: Optional[int] = None,
        reason: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        lim = max(1, int(limit))
        with self._lock:
            if self._col is not None:
                filt: Dict[str, Any] = {}
                ts_range: Dict[str, Any] = {}
                if from_ts is not None:
                    ts_range["$gte"] = int(from_ts)
                if to_ts is not None:
                    ts_range["$lte"] = int(to_ts)
                if ts_range:
                    filt["bar_ts"] = ts_range
                if reason:
                    filt["reason_codes"] = reason.strip().upper()
                cursor = self._col.find(filt, {"_id": 0}).sort("bar_ts", DESCENDING).limit(lim)
                return [self._mongo_doc_to_dict(d) for d in cursor]

            clauses: List[str] = []
            params: List[Any] = []
            if from_ts is not None:
                clauses.append("bar_ts >= ?")
                params.append(int(from_ts))
            if to_ts is not None:
                clauses.append("bar_ts <= ?")
                params.append(int(to_ts))
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"SELECT * FROM scan_log {where_sql} ORDER BY bar_ts DESC LIMIT ?"
            params.append(lim)

            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()

        out = [self._row_to_dict(r) for r in rows]
        if reason:
            target = reason.strip().upper()
            out = [r for r in out if target in (r.get("reason_codes") or [])]
        return out

    def summary(
        self,
        from_ts: Optional[int] = None,
        to_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Return counts per reason_code per UTC day plus totals."""
        rows = self.query(from_ts=from_ts, to_ts=to_ts, limit=5000)
        by_day: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        totals: Dict[str, int] = defaultdict(int)

        for r in rows:
            day = datetime.fromtimestamp(int(r["bar_ts"]), tz=timezone.utc).strftime("%Y-%m-%d")
            codes = r.get("reason_codes") or []
            if not codes:
                by_day[day]["NONE"] += 1
                totals["NONE"] += 1
            for code in codes:
                by_day[day][code] += 1
                totals[code] += 1

        return {
            "total_bars": len(rows),
            "totals": dict(sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))),
            "by_day": {day: dict(sorted(cnts.items(), key=lambda kv: (-kv[1], kv[0]))) for day, cnts in sorted(by_day.items(), reverse=True)},
        }
