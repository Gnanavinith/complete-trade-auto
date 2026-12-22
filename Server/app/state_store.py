"""
Shared MongoDB Runtime State (`engine_state`) & Single-Writer Lock (`engine_lock`).

- `StateStore`: single source of truth per trading symbol (`_id = symbol`) with
  atomic `find_one_and_update` + `$set` + `$inc: {"version": 1}` write-through,
  startup expiry cleanup (expired volatility shock / cooldown), and deterministic
  rebuilding of `loss_guard` & `cooldown` from closed signals.
- `EngineLockManager`: single-writer MongoDB lease (`_id = symbol`, 30s TTL index
  on `expires_at`) so two primaries cannot execute concurrently and a standby takes
  over automatically on heartbeat expiry. `ENGINE_ROLE=dev` is strictly isolated to
  `dev_*` collections and never acquires the production lock.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import logging
import threading
import time
from typing import Any, Dict, List, Optional

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

log = logging.getLogger("state_store")

_RESOLVED_OUTCOMES = ("TP1_HIT", "TP2_HIT", "SL_HIT")
_ALL_CLOSED_STATUSES = ("TP1_HIT", "TP2_HIT", "SL_HIT", "EXPIRED", "INVALIDATED", "CANCELLED")


def _utc_day(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def _default_state(symbol: str, instance_name: str = "local", is_test: bool = False, now_ts: Optional[int] = None) -> Dict[str, Any]:
    ts = int(time.time() if now_ts is None else now_ts)
    return {
        "_id": symbol,
        "symbol": symbol,
        "version": 1,
        "manual_pause": {
            "active": False,
            "by": None,
            "at": None,
            "note": None,
        },
        "shock": {
            "active": False,
            "triggered_at_bar": None,
            "until_bar_ts": 0,
            "triggers": [],
            "last_oi": None,
            "last_funding": None,
            "last_checked_ts": None,
            "range_atr_ratio": None,
            "move_pct": None,
            "oi_change_1h_pct": None,
            "funding_rate_pct": None,
        },
        "loss_guard": {
            "utc_day": _utc_day(ts),
            "consecutive_sl": 0,
            "daily_net_r": 0.0,
            "paused_until": 0,
            "reason_code": None,
            "detail": None,
        },
        "cooldown": {
            "last_close_ts": 0,
            "until_bar_ts": 0,
            "reason": None,
        },
        "last_scan_bar_ts": None,
        "telegram_dedupe": {
            "daily_brief_dates": [],
            "event_reminders": [],
        },
        "price_metrics": {},
        "updated_at": ts,
        "updated_by": instance_name,
        "is_test": bool(is_test),
    }


def _normalize_doc(raw: Optional[Dict[str, Any]], symbol: str, instance_name: str, is_test: bool, now_ts: Optional[int] = None) -> Dict[str, Any]:
    base = _default_state(symbol, instance_name=instance_name, is_test=is_test, now_ts=now_ts)
    if not isinstance(raw, dict):
        return base
    for top_key in ("_id", "symbol", "version", "last_scan_bar_ts", "updated_at", "updated_by", "is_test"):
        if top_key in raw:
            base[top_key] = raw[top_key]
    for sub_key in ("manual_pause", "shock", "loss_guard", "cooldown", "telegram_dedupe", "price_metrics"):
        if isinstance(raw.get(sub_key), dict):
            base[sub_key] = {**base[sub_key], **raw[sub_key]}
    return base


class StateStore:
    """
    Single shared runtime state manager backed by MongoDB `engine_state` (or `dev_engine_state`).
    Every guard check and /status read goes through this class.
    """

    def __init__(
        self,
        symbol: str = "BTCUSD",
        collection: Any = None,
        instance_name: str = "local",
        is_test: bool = False,
        initial_manual_pause: bool = False,
    ):
        self.symbol = symbol
        self._col = collection
        self.instance_name = instance_name
        self.is_test = bool(is_test)
        self._lock = threading.RLock()
        self._mem_state: Dict[str, Any] = _default_state(symbol, instance_name=instance_name, is_test=is_test)
        if initial_manual_pause:
            self._mem_state["manual_pause"] = {
                "active": True,
                "by": "env:MANUAL_PAUSE",
                "at": int(time.time()),
                "note": "Initialized from MANUAL_PAUSE=true",
            }

    @property
    def is_db_backed(self) -> bool:
        return self._col is not None

    @property
    def state_source(self) -> str:
        return "database" if self._col is not None else "memory"

    def set_collection(self, collection: Any) -> None:
        with self._lock:
            self._col = collection

    def get_state(self, now_ts: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            if self._col is None:
                return deepcopy(self._mem_state)
            try:
                doc = self._col.find_one({"_id": self.symbol})
                if doc is None:
                    init_doc = _default_state(self.symbol, instance_name=self.instance_name, is_test=self.is_test, now_ts=ts)
                    # Upsert atomically without clobbering if another writer raced us
                    res = self._col.find_one_and_update(
                        {"_id": self.symbol},
                        {"$setOnInsert": init_doc},
                        upsert=True,
                        return_document=ReturnDocument.AFTER,
                    )
                    doc = res if res is not None else init_doc
                norm = _normalize_doc(doc, self.symbol, self.instance_name, self.is_test, now_ts=ts)
                self._mem_state = deepcopy(norm)
                return norm
            except Exception as e:
                log.warning("StateStore.get_state DB error (falling back to cached state): %s", e)
                return deepcopy(self._mem_state)

    def _atomic_update(self, updates: Dict[str, Any], now_ts: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time() if now_ts is None else now_ts)
        payload = {
            **updates,
            "symbol": self.symbol,
            "updated_at": ts,
            "updated_by": self.instance_name,
            "is_test": self.is_test,
        }
        with self._lock:
            if self._col is None:
                next_state = deepcopy(self._mem_state)
                for k, v in payload.items():
                    next_state[k] = deepcopy(v)
                next_state["version"] = int(next_state.get("version", 0)) + 1
                self._mem_state = next_state
                return deepcopy(next_state)

            existing = self._col.find_one({"_id": self.symbol})
            if existing is None:
                base = _default_state(self.symbol, instance_name=self.instance_name, is_test=self.is_test, now_ts=ts)
                base.update(payload)
                base["version"] = 1
                try:
                    self._col.insert_one(base)
                    self._mem_state = deepcopy(base)
                    return deepcopy(base)
                except DuplicateKeyError:
                    pass

            updated = self._col.find_one_and_update(
                {"_id": self.symbol},
                {"$set": payload, "$inc": {"version": 1}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            norm = _normalize_doc(updated, self.symbol, self.instance_name, self.is_test, now_ts=ts)
            self._mem_state = deepcopy(norm)
            return norm

    def set_manual_pause(
        self,
        active: bool,
        by: str,
        note: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        ts = int(time.time() if now_ts is None else now_ts)
        pause_doc = {
            "active": bool(active),
            "by": str(by or self.instance_name),
            "at": ts,
            "note": note,
        }
        return self._atomic_update({"manual_pause": pause_doc}, now_ts=ts)

    def set_shock(self, shock_doc: Dict[str, Any], now_ts: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time() if now_ts is None else now_ts)
        norm = {**_default_state(self.symbol)["shock"], **shock_doc}
        return self._atomic_update({"shock": norm}, now_ts=ts)

    def set_cooldown(
        self,
        last_close_ts: int,
        until_bar_ts: int,
        reason: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        return self._atomic_update(
            {
                "cooldown": {
                    "last_close_ts": int(last_close_ts),
                    "until_bar_ts": int(until_bar_ts),
                    "reason": reason,
                }
            },
            now_ts=now_ts,
        )

    def set_loss_guard(self, loss_guard_doc: Dict[str, Any], now_ts: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time() if now_ts is None else now_ts)
        norm = {**_default_state(self.symbol, now_ts=ts)["loss_guard"], **loss_guard_doc}
        return self._atomic_update({"loss_guard": norm}, now_ts=ts)

    def set_last_scan_bar_ts(
        self,
        bar_ts: int,
        price_metrics: Optional[Dict[str, Any]] = None,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        upd: Dict[str, Any] = {"last_scan_bar_ts": int(bar_ts)}
        if price_metrics is not None:
            upd["price_metrics"] = dict(price_metrics)
        return self._atomic_update(upd, now_ts=now_ts)

    def set_telegram_dedupe(
        self,
        daily_brief_dates: List[str],
        event_reminders: List[str],
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        return self._atomic_update(
            {
                "telegram_dedupe": {
                    "daily_brief_dates": sorted(set(daily_brief_dates))[-30:],
                    "event_reminders": sorted(set(event_reminders))[-100:],
                }
            },
            now_ts=now_ts,
        )

    @staticmethod
    def compute_guards_from_signals(
        signals: List[Dict[str, Any]],
        cooldown_bars: int = 0,
        bar_secs: int = 900,
        now_ts: Optional[int] = None,
        existing_loss_guard: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """Deterministically rebuild loss_guard metrics and post-signal cooldown from closed signals."""
        ts = int(time.time() if now_ts is None else now_ts)
        today = _utc_day(ts)

        closed_sigs = [
            s for s in (signals or [])
            if str(s.get("status") or "").upper() in _ALL_CLOSED_STATUSES
        ]
        closed_sigs.sort(key=lambda s: int(s.get("closed_ts") or s.get("created_ts") or 0))

        resolved = [
            s for s in closed_sigs
            if str(s.get("status") or "").upper() in _RESOLVED_OUTCOMES
        ]

        consecutive_sl = 0
        daily_net_r = 0.0
        for s in resolved:
            st = str(s.get("status") or "").upper()
            r_val = float(s.get("realized_r") or 0.0)
            c_ts = int(s.get("closed_ts") or s.get("created_ts") or 0)
            if c_ts > 0 and _utc_day(c_ts) == today:
                daily_net_r += r_val
            if st == "SL_HIT":
                consecutive_sl += 1
            else:
                consecutive_sl = 0

        last_close_ts = 0
        if closed_sigs:
            last_close_ts = max(int(s.get("closed_ts") or s.get("created_ts") or 0) for s in closed_sigs)

        cd_bars = max(0, int(cooldown_bars))
        until_bar_ts = 0
        cd_reason = None
        if cd_bars > 0 and last_close_ts > 0:
            candidate_until = last_close_ts + cd_bars * max(60, int(bar_secs))
            if candidate_until > ts:
                until_bar_ts = candidate_until
                cd_reason = "POST_SIGNAL_COOLDOWN"

        paused_until = int((existing_loss_guard or {}).get("paused_until") or 0)
        reason_code = (existing_loss_guard or {}).get("reason_code")
        detail = (existing_loss_guard or {}).get("detail")
        if paused_until <= ts:
            paused_until = 0
            reason_code = None
            detail = None

        loss_guard = {
            "utc_day": today,
            "consecutive_sl": consecutive_sl,
            "daily_net_r": round(daily_net_r, 4),
            "paused_until": paused_until,
            "reason_code": reason_code,
            "detail": detail,
        }
        cooldown = {
            "last_close_ts": last_close_ts,
            "until_bar_ts": until_bar_ts,
            "reason": cd_reason,
        }
        return loss_guard, cooldown

    def load_and_reconcile(
        self,
        signals: List[Dict[str, Any]],
        cooldown_bars: int = 0,
        bar_secs: int = 900,
        now_ts: Optional[int] = None,
        persist: bool = True,
    ) -> Dict[str, Any]:
        """
        Startup reconciliation:
        1) Load engine_state (keeping manual_pause and unexpired shock).
        2) Discard expired shock / cooldown items.
        3) Rebuild loss_guard and cooldown from closed signals in `signals`.
        """
        ts = int(time.time() if now_ts is None else now_ts)
        state = self.get_state(now_ts=ts)

        shock = dict(state.get("shock") or {})
        shock_until = int(shock.get("until_bar_ts") or 0)
        if shock.get("active") and (shock_until <= 0 or ts >= shock_until):
            log.info("Startup reconciliation: discarding expired volatility shock (until_bar_ts=%s <= now=%s).", shock_until, ts)
            shock = {
                **_default_state(self.symbol, now_ts=ts)["shock"],
                "last_oi": shock.get("last_oi"),
                "last_funding": shock.get("last_funding"),
                "last_checked_ts": shock.get("last_checked_ts"),
            }

        loss_guard, cooldown = self.compute_guards_from_signals(
            signals=signals,
            cooldown_bars=cooldown_bars,
            bar_secs=bar_secs,
            now_ts=ts,
            existing_loss_guard=state.get("loss_guard"),
        )

        if not persist:
            merged = deepcopy(state)
            merged["shock"] = shock
            merged["loss_guard"] = loss_guard
            merged["cooldown"] = cooldown
            return merged

        return self._atomic_update(
            {
                "shock": shock,
                "loss_guard": loss_guard,
                "cooldown": cooldown,
            },
            now_ts=ts,
        )


@dataclass
class LockStatus:
    symbol: str
    instance_name: str
    configured_role: str
    effective_role: str  # "primary" | "standby" | "dev"
    is_writer: bool
    lock_holder: Optional[str]
    heartbeat_ts: Optional[int]
    expires_at_ts: Optional[int]
    is_production_lock: bool

    def to_dict(self, now_ts: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time() if now_ts is None else now_ts)
        d = asdict(self)
        d["heartbeat_age_sec"] = max(0, ts - int(self.heartbeat_ts)) if self.heartbeat_ts else None
        return d


class EngineLockManager:
    """
    MongoDB single-writer lease (`engine_lock` collection, `_id = symbol`, 30s TTL on `expires_at`).
    - `primary`: acquires/renews production lock; if another live primary already holds it,
      demotes itself to `standby` with a warning.
    - `standby`: serves read-only API from shared DB; takes over automatically if holder's TTL expires.
    - `dev`: uses `dev_engine_lock` only and NEVER competes for or acquires the production lock.
    """

    def __init__(
        self,
        symbol: str = "BTCUSD",
        instance_name: str = "local",
        configured_role: str = "primary",
        ttl_seconds: int = 30,
        prod_collection: Any = None,
        dev_collection: Any = None,
    ):
        self.symbol = symbol
        self.instance_name = instance_name
        role = (configured_role or "primary").strip().lower()
        self.configured_role = role if role in ("primary", "standby", "dev") else "primary"
        self.ttl_seconds = max(5, int(ttl_seconds))
        self._prod_col = prod_collection
        self._dev_col = dev_collection
        self._lock = threading.RLock()
        self._demote_warned = False
        self._last_status = LockStatus(
            symbol=self.symbol,
            instance_name=self.instance_name,
            configured_role=self.configured_role,
            effective_role="dev" if self.configured_role == "dev" else ("standby" if self.configured_role == "standby" else "primary"),
            is_writer=(self.configured_role in ("primary", "dev") and prod_collection is None),
            lock_holder=self.instance_name if self.configured_role != "standby" and prod_collection is None else None,
            heartbeat_ts=None,
            expires_at_ts=None,
            is_production_lock=self.configured_role != "dev",
        )

    def _active_col(self) -> Any:
        # Dev mode is strictly barred from ever touching the production lock collection
        if self.configured_role == "dev":
            return self._dev_col
        return self._prod_col

    def set_collections(self, prod_collection: Any = None, dev_collection: Any = None) -> None:
        with self._lock:
            self._prod_col = prod_collection
            self._dev_col = dev_collection
            self.ensure_indexes()

    def ensure_indexes(self) -> None:
        for col in (self._prod_col, self._dev_col):
            if col is not None:
                try:
                    col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
                except Exception as e:
                    log.debug("Could not ensure TTL index on lock collection: %s", e)

    @property
    def current_status(self) -> LockStatus:
        with self._lock:
            return self._last_status

    @property
    def is_writer(self) -> bool:
        with self._lock:
            return self._last_status.is_writer

    def acquire_or_renew(self, now_dt: Optional[datetime] = None) -> LockStatus:
        now = now_dt or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now_ts = int(now.timestamp())
        exp_dt = now + timedelta(seconds=self.ttl_seconds)
        exp_ts = int(exp_dt.timestamp())

        with self._lock:
            col = self._active_col()

            if col is None:
                # Offline/no-Mongo mode: allow writer unless explicitly standby
                eff = "dev" if self.configured_role == "dev" else ("standby" if self.configured_role == "standby" else "primary")
                is_w = eff in ("primary", "dev")
                self._last_status = LockStatus(
                    symbol=self.symbol,
                    instance_name=self.instance_name,
                    configured_role=self.configured_role,
                    effective_role=eff,
                    is_writer=is_w,
                    lock_holder=self.instance_name if is_w else None,
                    heartbeat_ts=now_ts if is_w else None,
                    expires_at_ts=exp_ts if is_w else None,
                    is_production_lock=self.configured_role != "dev",
                )
                return self._last_status

            # Dev instances use dev_engine_lock only and never acquire the production lock
            if self.configured_role == "dev":
                doc = self._try_acquire_lease(col, now, exp_dt, role_tag="dev")
                won = bool(doc and doc.get("owner") == self.instance_name)
                self._last_status = LockStatus(
                    symbol=self.symbol,
                    instance_name=self.instance_name,
                    configured_role="dev",
                    effective_role="dev",
                    is_writer=won,
                    lock_holder=doc.get("owner") if doc else None,
                    heartbeat_ts=doc.get("heartbeat_ts") if doc else None,
                    expires_at_ts=int(doc["expires_at"].timestamp()) if doc and isinstance(doc.get("expires_at"), datetime) else exp_ts,
                    is_production_lock=False,
                )
                return self._last_status

            # Standby does not actively race a healthy holder; only takes over if missing or expired
            existing = col.find_one({"_id": self.symbol})
            if existing is not None:
                holder = existing.get("owner")
                ex_exp = existing.get("expires_at")
                if isinstance(ex_exp, datetime) and ex_exp.tzinfo is None:
                    ex_exp = ex_exp.replace(tzinfo=timezone.utc)
                not_expired = isinstance(ex_exp, datetime) and ex_exp > now

                if holder != self.instance_name and not_expired:
                    if self.configured_role == "primary" and not self._demote_warned:
                        self._demote_warned = True
                        log.warning(
                            "Single-writer lock for %s already held by '%s' (expires in %ds); demoting '%s' to STANDBY.",
                            self.symbol,
                            holder,
                            max(0, int((ex_exp - now).total_seconds())),
                            self.instance_name,
                        )
                    self._last_status = LockStatus(
                        symbol=self.symbol,
                        instance_name=self.instance_name,
                        configured_role=self.configured_role,
                        effective_role="standby",
                        is_writer=False,
                        lock_holder=holder,
                        heartbeat_ts=existing.get("heartbeat_ts"),
                        expires_at_ts=int(ex_exp.timestamp()) if isinstance(ex_exp, datetime) else None,
                        is_production_lock=True,
                    )
                    return self._last_status

            # Lock is unheld, held by us, or expired -> try atomic takeover/renewal
            doc = self._try_acquire_lease(col, now, exp_dt, role_tag=self.configured_role)
            won = bool(doc and doc.get("owner") == self.instance_name)
            if won:
                if existing is not None and existing.get("owner") != self.instance_name:
                    log.warning(
                        "Instance '%s' (configured=%s) took over writer lock for %s after '%s' expired.",
                        self.instance_name,
                        self.configured_role,
                        self.symbol,
                        existing.get("owner"),
                    )
                self._demote_warned = False
                self._last_status = LockStatus(
                    symbol=self.symbol,
                    instance_name=self.instance_name,
                    configured_role=self.configured_role,
                    effective_role="primary",
                    is_writer=True,
                    lock_holder=self.instance_name,
                    heartbeat_ts=doc.get("heartbeat_ts"),
                    expires_at_ts=exp_ts,
                    is_production_lock=True,
                )
            else:
                winner = doc.get("owner") if doc else None
                w_exp = doc.get("expires_at") if doc else None
                if isinstance(w_exp, datetime) and w_exp.tzinfo is None:
                    w_exp = w_exp.replace(tzinfo=timezone.utc)
                if self.configured_role == "primary" and not self._demote_warned:
                    self._demote_warned = True
                    log.warning(
                        "Single-writer lock race lost for %s (winner='%s'); '%s' running as STANDBY.",
                        self.symbol,
                        winner,
                        self.instance_name,
                    )
                self._last_status = LockStatus(
                    symbol=self.symbol,
                    instance_name=self.instance_name,
                    configured_role=self.configured_role,
                    effective_role="standby",
                    is_writer=False,
                    lock_holder=winner,
                    heartbeat_ts=doc.get("heartbeat_ts") if doc else None,
                    expires_at_ts=int(w_exp.timestamp()) if isinstance(w_exp, datetime) else None,
                    is_production_lock=True,
                )
            return self._last_status

    def _try_acquire_lease(self, col: Any, now: datetime, exp_dt: datetime, role_tag: str) -> Optional[Dict[str, Any]]:
        now_ts = int(now.timestamp())
        lease_fields = {
            "symbol": self.symbol,
            "owner": self.instance_name,
            "role": role_tag,
            "heartbeat_ts": now_ts,
            "expires_at": exp_dt,
        }
        updated = col.find_one_and_update(
            {
                "_id": self.symbol,
                "$or": [
                    {"owner": self.instance_name},
                    {"expires_at": {"$lte": now}},
                ],
            },
            {"$set": lease_fields},
            upsert=False,
            return_document=ReturnDocument.AFTER,
        )
        if updated is not None:
            return updated

        existing = col.find_one({"_id": self.symbol})
        if existing is None:
            try:
                col.insert_one({"_id": self.symbol, **lease_fields})
                return {"_id": self.symbol, **lease_fields}
            except DuplicateKeyError:
                return col.find_one({"_id": self.symbol})
        return existing

    def read_lock_info(self) -> LockStatus:
        """Read current lock status from DB without attempting takeover (for status endpoints)."""
        with self._lock:
            col = self._active_col()
            if col is None:
                return self._last_status
            doc = col.find_one({"_id": self.symbol})
            if doc is None:
                return self._last_status
            ex_exp = doc.get("expires_at")
            if isinstance(ex_exp, datetime) and ex_exp.tzinfo is None:
                ex_exp = ex_exp.replace(tzinfo=timezone.utc)
            return LockStatus(
                symbol=self.symbol,
                instance_name=self.instance_name,
                configured_role=self.configured_role,
                effective_role=self._last_status.effective_role,
                is_writer=self._last_status.is_writer and doc.get("owner") == self.instance_name,
                lock_holder=doc.get("owner"),
                heartbeat_ts=doc.get("heartbeat_ts"),
                expires_at_ts=int(ex_exp.timestamp()) if isinstance(ex_exp, datetime) else None,
                is_production_lock=self.configured_role != "dev",
            )

    def release(self) -> None:
        with self._lock:
            col = self._active_col()
            if col is not None:
                try:
                    col.delete_one({"_id": self.symbol, "owner": self.instance_name})
                except Exception as e:
                    log.debug("Lock release error (ignored): %s", e)
            self._last_status = LockStatus(
                symbol=self.symbol,
                instance_name=self.instance_name,
                configured_role=self.configured_role,
                effective_role="dev" if self.configured_role == "dev" else "standby",
                is_writer=False,
                lock_holder=None,
                heartbeat_ts=None,
                expires_at_ts=None,
                is_production_lock=self.configured_role != "dev",
            )
