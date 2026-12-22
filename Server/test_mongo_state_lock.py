"""
Task 6 Verification Suite:
- StateStore round-trip (atomic $set + version counter)
- Restart preserves manual_pause and unexpired shock; discards expired shock
- loss_guard and cooldown rebuilt cleanly from closed signals in MongoDB signals collection
- Single-writer lock: second primary becomes standby; standby never writes signals or sends Telegram
- Standby automatic lock takeover after heartbeat expiry
- ENGINE_ROLE=dev uses dev_ collections, tags is_test=True, suppresses Telegram unless DEV_TELEGRAM_ENABLED=true,
  and never acquires the production lock
- TTL indexes created on engine_lock and scan_log
- DB-backed events CRUD + manual pause/resume admin endpoints & /status shared fields
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import logging
import os
import sys
import tempfile
import types
import pandas as pd
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.config import AppConfig
from app.events import EventCalendar, MongoEventSource
from app.scan_log import ScanLogStore
from app.shock import VolatilityShockGuard
from app.signal_engine import SignalOnlyEngine
from app.signal_logger import SignalLogger
from app.state_store import EngineLockManager, StateStore
from app.telegram import TelegramNotifier


# ---------------------------------------------------------------------------
# Minimal faithful in-memory PyMongo Collection & Database double
# ---------------------------------------------------------------------------

def _matches(doc: dict, filt: dict) -> bool:
    if not filt:
        return True
    for k, v in filt.items():
        if k == "$or":
            if not any(_matches(doc, sub) for sub in v):
                return False
            continue
        val = doc.get(k)
        if isinstance(v, dict):
            for op, target in v.items():
                if op == "$lte":
                    if val is None or not (val <= target):
                        return False
                elif op == "$gte":
                    if val is None or not (val >= target):
                        return False
                elif op == "$in":
                    if isinstance(val, list):
                        if not any(x in target for x in val):
                            return False
                    elif val not in target:
                        return False
                elif op == "$ne":
                    if val == target:
                        return False
                else:
                    raise ValueError(f"Unsupported operator {op}")
        else:
            if isinstance(val, list):
                if v not in val and val != v:
                    return False
            elif val != v:
                return False
    return True


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key, direction=1):
        reverse = direction == DESCENDING or direction == -1
        self._docs.sort(key=lambda d: d.get(key) or 0, reverse=reverse)
        return self

    def limit(self, n: int):
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


class FakeCollection:
    def __init__(self, name: str):
        self.name = name
        self._docs = {}
        self.indexes = []

    def create_index(self, keys, **kwargs):
        self.indexes.append({"keys": keys, **kwargs})
        return str(keys)

    def find_one(self, filt=None, projection=None):
        for d in self._docs.values():
            if _matches(d, filt or {}):
                return self._project(d, projection)
        return None

    def find(self, filt=None, projection=None):
        matched = [self._project(d, projection) for d in self._docs.values() if _matches(d, filt or {})]
        return _FakeCursor(matched)

    def count_documents(self, filt=None):
        return sum(1 for d in self._docs.values() if _matches(d, filt or {}))

    def insert_one(self, doc: dict):
        doc_copy = deepcopy(doc)
        key = doc_copy.get("_id") or doc_copy.get("id") or doc_copy.get("bar_ts") or len(self._docs) + 1
        doc_copy.setdefault("_id", key)
        if key in self._docs:
            raise DuplicateKeyError(f"Duplicate key {key}")
        self._docs[key] = doc_copy
        return types.SimpleNamespace(inserted_id=key)

    def update_one(self, filt: dict, update: dict, upsert: bool = False):
        return self._apply_update(filt, update, upsert=upsert)

    def find_one_and_update(self, filt: dict, update: dict, upsert: bool = False, return_document=None):
        res, doc = self._apply_update(filt, update, upsert=upsert, return_doc=True)
        return deepcopy(doc) if doc is not None else None

    def delete_one(self, filt: dict):
        for k, d in list(self._docs.items()):
            if _matches(d, filt):
                del self._docs[k]
                return types.SimpleNamespace(deleted_count=1)
        return types.SimpleNamespace(deleted_count=0)

    def _apply_update(self, filt: dict, update: dict, upsert: bool = False, return_doc: bool = False):
        target_key = None
        for k, d in self._docs.items():
            if _matches(d, filt):
                target_key = k
                break

        if target_key is None:
            if not upsert:
                return (types.SimpleNamespace(matched_count=0, modified_count=0), None) if return_doc else types.SimpleNamespace(matched_count=0, modified_count=0)
            new_doc = {}
            if "_id" in filt:
                new_doc["_id"] = filt["_id"]
            if "id" in filt:
                new_doc["id"] = filt["id"]
            if "bar_ts" in filt:
                new_doc["bar_ts"] = filt["bar_ts"]
            for k, v in (update.get("$setOnInsert") or {}).items():
                new_doc[k] = deepcopy(v)
            for k, v in (update.get("$set") or {}).items():
                new_doc[k] = deepcopy(v)
            for k, inc in (update.get("$inc") or {}).items():
                new_doc[k] = int(new_doc.get(k, 0)) + int(inc)
            key = new_doc.get("_id") or new_doc.get("id") or new_doc.get("bar_ts") or len(self._docs) + 1
            new_doc.setdefault("_id", key)
            self._docs[key] = new_doc
            res = types.SimpleNamespace(matched_count=0, modified_count=1, upserted_id=key)
            return (res, deepcopy(new_doc)) if return_doc else res

        doc = self._docs[target_key]
        for k, v in (update.get("$set") or {}).items():
            doc[k] = deepcopy(v)
        for k, inc in (update.get("$inc") or {}).items():
            doc[k] = doc.get(k, 0) + inc
        res = types.SimpleNamespace(matched_count=1, modified_count=1)
        return (res, deepcopy(doc)) if return_doc else res

    @staticmethod
    def _project(doc: dict, projection):
        out = deepcopy(doc)
        if projection and projection.get("_id") == 0:
            out.pop("_id", None)
        return out


class FakeDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self.collections:
            self.collections[name] = FakeCollection(name)
        return self.collections[name]


# ---------------------------------------------------------------------------
# Dummy Delta Client & Candle Helpers
# ---------------------------------------------------------------------------

class _DummyClient:
    def __init__(self, df_15m, df_1h):
        self.df_15m = df_15m
        self.df_1h = df_1h
        self._btc_symbol = "BTCUSD"

    def get_btc_product_id(self):
        return 27

    def get_candles(self, symbol="BTCUSD", resolution="15m", limit=200):
        return self.df_15m if resolution == "15m" else self.df_1h

    def get_ticker(self, symbol="BTCUSD"):
        px = float(self.df_15m["close"].iloc[-1])
        return {"mark_price": px, "close": px, "quotes": {"best_bid": px - 0.5, "best_ask": px + 0.5}}


def _sample_candles(n=60, base_ts=1798000000, spike_last=False):
    rows = []
    px = 50000.0
    for i in range(n):
        ts = base_ts + i * 900
        lo = px - 30.0
        hi = px + 30.0
        close = px + (5.0 if i % 2 == 0 else -5.0)
        if spike_last and i == n - 1:
            lo = px - 600.0
            hi = px + 600.0
            close = px + 500.0
        rows.append({"time": ts, "open": px, "high": hi, "low": lo, "close": close, "volume": 100.0})
        px = close
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_state_store_round_trip_and_restart_reconcile():
    db = FakeDatabase()
    store1 = StateStore(symbol="BTCUSD", collection=db["engine_state"], instance_name="inst-a")
    s1 = store1.set_manual_pause(active=True, by="vinith", note="Deploy pause", now_ts=1798010000)
    assert s1["_id"] == "BTCUSD"
    assert s1["version"] >= 1
    assert s1["updated_by"] == "inst-a"
    assert s1["manual_pause"]["active"] is True
    assert s1["manual_pause"]["by"] == "vinith"

    v_before = s1["version"]
    s2 = store1.set_shock(
        {
            "active": True,
            "triggered_at_bar": 1798009100,
            "until_bar_ts": 1798016300,
            "triggers": ["range=3.50x ATR (>= 3.0x)"],
            "last_oi": 12345.0,
            "last_funding": 0.012,
            "last_checked_ts": 1798010000,
        },
        now_ts=1798010000,
    )
    assert s2["version"] == v_before + 1

    # Simulated restart on another instance reading the same DB before shock expiry
    store2 = StateStore(symbol="BTCUSD", collection=db["engine_state"], instance_name="inst-b")
    reconciled_live = store2.load_and_reconcile(signals=[], cooldown_bars=0, now_ts=1798012000, persist=True)
    assert reconciled_live["manual_pause"]["active"] is True
    assert reconciled_live["manual_pause"]["by"] == "vinith"
    assert reconciled_live["shock"]["active"] is True
    assert reconciled_live["shock"]["until_bar_ts"] == 1798016300

    # Hydrate VolatilityShockGuard from surviving DB state
    guard = VolatilityShockGuard()
    guard.hydrate_from_state(reconciled_live["shock"], now_ts=1798012000)
    assert guard.cooldown_until_ts == 1798016300

    # Simulated restart AFTER shock until_bar_ts has passed -> expired shock discarded!
    reconciled_expired = store2.load_and_reconcile(signals=[], cooldown_bars=0, now_ts=1798016500, persist=True)
    assert reconciled_expired["manual_pause"]["active"] is True
    assert reconciled_expired["shock"]["active"] is False
    assert reconciled_expired["shock"]["until_bar_ts"] == 0
    assert reconciled_expired["shock"]["triggers"] == []
    assert reconciled_expired["shock"]["last_oi"] == 12345.0


def test_loss_guard_and_cooldown_rebuilt_from_closed_signals():
    db = FakeDatabase()
    now_ts = 1798020000  # 2026-12-22 10:00 UTC approx
    today_early = now_ts - 3600
    today_mid = now_ts - 1800
    today_last = now_ts - 300

    signals = [
        {"id": "s1", "status": "TP1_HIT", "realized_r": 1.0, "closed_ts": today_early - 86400},  # yesterday UTC
        {"id": "s2", "status": "TP2_HIT", "realized_r": 2.0, "closed_ts": today_early},
        {"id": "s3", "status": "SL_HIT", "realized_r": -1.0, "closed_ts": today_mid},
        {"id": "s4", "status": "SL_HIT", "realized_r": -1.0, "closed_ts": today_last},
    ]

    store = StateStore(symbol="BTCUSD", collection=db["engine_state"], instance_name="inst-primary")
    # Seed stale/drifted values first
    store.set_loss_guard({"utc_day": "2020-01-01", "consecutive_sl": 99, "daily_net_r": 50.0}, now_ts=now_ts)

    reconciled = store.load_and_reconcile(signals=signals, cooldown_bars=2, bar_secs=900, now_ts=now_ts, persist=True)
    lg = reconciled["loss_guard"]
    cd = reconciled["cooldown"]

    assert lg["consecutive_sl"] == 2
    assert lg["daily_net_r"] == 0.0  # +2.0 - 1.0 - 1.0 today
    assert cd["last_close_ts"] == today_last
    assert cd["until_bar_ts"] == today_last + 1800


def test_single_writer_lock_second_primary_standby_and_takeover(caplog):
    db = FakeDatabase()
    t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)

    lock_a = EngineLockManager(
        symbol="BTCUSD",
        instance_name="render-1",
        configured_role="primary",
        ttl_seconds=30,
        prod_collection=db["engine_lock"],
    )
    lock_a.ensure_indexes()
    # Verify TTL index on engine_lock.expires_at
    assert any(idx["keys"] == [("expires_at", 1)] and idx.get("expireAfterSeconds") == 0 for idx in db["engine_lock"].indexes)

    st_a = lock_a.acquire_or_renew(now_dt=t0)
    assert st_a.is_writer is True
    assert st_a.effective_role == "primary"
    assert st_a.lock_holder == "render-1"

    # Second primary starts while render-1 lock is alive -> demoted to standby with warning
    lock_b = EngineLockManager(
        symbol="BTCUSD",
        instance_name="render-2",
        configured_role="primary",
        ttl_seconds=30,
        prod_collection=db["engine_lock"],
    )
    with caplog.at_level(logging.WARNING):
        st_b = lock_b.acquire_or_renew(now_dt=t0 + timedelta(seconds=5))
    assert st_b.is_writer is False
    assert st_b.effective_role == "standby"
    assert st_b.lock_holder == "render-1"
    assert any("demoting" in rec.message.lower() or "standby" in rec.message.lower() for rec in caplog.records)

    # Configured standby stays standby while render-1 is active
    lock_c = EngineLockManager(
        symbol="BTCUSD",
        instance_name="standby-local",
        configured_role="standby",
        ttl_seconds=30,
        prod_collection=db["engine_lock"],
    )
    st_c = lock_c.acquire_or_renew(now_dt=t0 + timedelta(seconds=10))
    assert st_c.is_writer is False
    assert st_c.effective_role == "standby"

    # Heartbeat expires after 30s -> standby automatically takes over writer lock!
    st_c_takeover = lock_c.acquire_or_renew(now_dt=t0 + timedelta(seconds=35))
    assert st_c_takeover.is_writer is True
    assert st_c_takeover.effective_role == "primary"
    assert st_c_takeover.lock_holder == "standby-local"


def test_standby_never_writes_signals_or_sends_telegram():
    db = FakeDatabase()
    cfg = AppConfig()
    df_15m = _sample_candles(60)
    df_1h = _sample_candles(40)
    client = _DummyClient(df_15m, df_1h)

    sent_msgs = []

    class _SpyNotifier(TelegramNotifier):
        def send_to_chat(self, chat_id, text, timeout=10.0):
            sent_msgs.append(text)
            return True, "OK"

    notifier = _SpyNotifier(min_interval_seconds=0.0)
    notifier._subscribers = ["12345"]

    # Production lock held by remote render-primary
    remote_lock = EngineLockManager("BTCUSD", "render-primary", "primary", 30, prod_collection=db["engine_lock"])
    remote_lock.acquire_or_renew(now_dt=datetime.now(timezone.utc))

    standby_lock = EngineLockManager("BTCUSD", "local-standby", "standby", 30, prod_collection=db["engine_lock"])
    standby_lock.acquire_or_renew(now_dt=datetime.now(timezone.utc))

    with tempfile.TemporaryDirectory() as td:
        store = StateStore("BTCUSD", collection=db["engine_state"], instance_name="local-standby")
        sig_logger = SignalLogger(os.path.join(td, "sig.json"), mongo_collection=db["signals"])
        scan_logger = ScanLogStore(cfg.scan_log, mongo_collection=db["scan_log"])

        # Verify TTL index on scan_log.expires_at
        assert any(idx["keys"] == [("expires_at", 1)] and idx.get("expireAfterSeconds") == 0 for idx in db["scan_log"].indexes)

        engine = SignalOnlyEngine(
            cfg,
            client,
            logger=sig_logger,
            notifier=notifier,
            scan_logger=scan_logger,
            state_store=store,
            lock_manager=standby_lock,
        )
        res = engine.run_slow_scan(force=True)
        assert res["action"] == "standby"
        assert db["signals"].count_documents({}) == 0
        assert db["scan_log"].count_documents({}) == 0

        # TelegramNotifier blocks sends in standby mode even if invoked directly
        notifier.bot_token_override = "dummy"
        ok, detail = notifier.send_message("Should not be sent on standby")
        assert ok is False
        assert "standby" in detail.lower() or "token" in detail.lower()
        assert sent_msgs == []


def test_dev_role_isolation_and_production_lock_guard(monkeypatch):
    db = FakeDatabase()
    # Active production lock on prod collection
    t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)
    prod_lock = EngineLockManager("BTCUSD", "render-primary", "primary", 30, prod_collection=db["engine_lock"])
    prod_lock.acquire_or_renew(now_dt=t0)

    monkeypatch.setenv("ENGINE_ROLE", "dev")
    monkeypatch.setenv("DEV_TELEGRAM_ENABLED", "false")
    import app.config as cfg_mod
    monkeypatch.setattr(cfg_mod.config, "engine_role", "dev")
    monkeypatch.setattr(cfg_mod.config, "dev_telegram_enabled", False)

    assert cfg_mod.config.is_dev is True
    assert cfg_mod.config.collection_name("signals") == "dev_signals"
    assert cfg_mod.config.collection_name("scan_log") == "dev_scan_log"
    assert cfg_mod.config.collection_name("engine_state") == "dev_engine_state"
    assert cfg_mod.config.collection_name("events") == "dev_events"

    # Dev lock uses dev_engine_lock ONLY and never alters production engine_lock
    dev_lock = EngineLockManager(
        "BTCUSD",
        "local-dev",
        "dev",
        30,
        prod_collection=db["engine_lock"],
        dev_collection=db["dev_engine_lock"],
    )
    st_dev = dev_lock.acquire_or_renew(now_dt=t0 + timedelta(seconds=100))  # even far later
    assert st_dev.is_production_lock is False
    assert st_dev.effective_role == "dev"
    assert db["engine_lock"].find_one({"_id": "BTCUSD"})["owner"] == "render-primary"

    # Dev data tagged is_test=True
    dev_store = StateStore("BTCUSD", collection=db["dev_engine_state"], instance_name="local-dev", is_test=True)
    dev_doc = dev_store.set_last_scan_bar_ts(1798000000)
    assert dev_doc["is_test"] is True

    dev_scan = ScanLogStore(cfg_mod.config.scan_log, mongo_collection=db["dev_scan_log"], is_test=True)
    dev_scan.record_scan(1798000000, "RANGE", "NEUTRAL", "LONDON", 50000.0, 200.0, "SCANNED", ["NO_STRUCTURE_SHIFT"])
    assert db["dev_scan_log"].find_one({"bar_ts": 1798000000})["is_test"] is True
    assert db["scan_log"].count_documents({}) == 0

    # Telegram suppressed in dev unless DEV_TELEGRAM_ENABLED=true
    notifier = TelegramNotifier(min_interval_seconds=0.0)
    ok, msg = notifier.send_message("Dev test message")
    assert ok is False
    assert "dev mode" in msg.lower()


def test_admin_endpoints_and_db_events_pause(monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main_mod
    import app.config as cfg_mod
    from app.events import ManualJsonEventSource

    db = FakeDatabase()
    monkeypatch.setenv("ADMIN_TOKEN", "secret-admin-123")
    monkeypatch.setattr(cfg_mod.config, "admin_token", "secret-admin-123")
    monkeypatch.setattr(cfg_mod.config, "engine_role", "primary")

    orig_state_col = main_mod.signal_engine.state_store._col
    orig_sig_col = main_mod.signal_engine.signal_logger._col
    orig_scan_col = main_mod.signal_engine.scan_logger._col if main_mod.signal_engine.scan_logger else None
    orig_ev_source = main_mod.signal_engine.event_calendar.source if main_mod.signal_engine.event_calendar else None

    try:
        import time as _time
        # Seed fresh price feed timestamp so STALE_FEED doesn't trigger during offline TestClient test
        monkeypatch.setattr(main_mod.price_feed, "last_update_ts", _time.time())
        monkeypatch.setattr(main_mod.price_feed, "last_price", 50000.0)
        # Wire main_mod singletons onto isolated FakeDatabase
        main_mod.attach_mongo_stores(db)
        main_mod.signal_engine.lock_manager.acquire_or_renew(now_dt=datetime.now(timezone.utc))

        tc = TestClient(main_mod.app)

        # Unauthorized without admin token
        r_unauth = tc.post("/pause", json={"by": "tester"})
        assert r_unauth.status_code == 401

        # Pause with admin token persists in engine_state and reflects on /status
        r_pause = tc.post(
            "/pause",
            headers={"X-Admin-Token": "secret-admin-123"},
            json={"by": "ops@vinith", "note": "Risk review"},
        )
        assert r_pause.status_code == 200
        assert r_pause.json()["state_source"] == "database"
        assert r_pause.json()["pause_state"]["paused"] is True
        assert r_pause.json()["pause_state"]["by"] == "ops@vinith"

        status_doc = tc.get("/status").json()
        assert status_doc["state_source"] == "database"
        assert status_doc["pause_state"]["reason_code"] == "PAUSED_MANUAL"
        assert status_doc["pause_state"]["by"] == "ops@vinith"
        assert "instance" in status_doc and "lock_holder" in status_doc["instance"]

        # DB starts empty -> calendar stale warning reads DB cleanly
        ev_empty = tc.get("/events").json()
        assert ev_empty["events_loaded"] == 0
        assert ev_empty["stale_calendar"] is True

        # POST /events adds upcoming event in DB -> stale_calendar becomes False
        future_ts = int(datetime.now(timezone.utc).timestamp()) + 3 * 86400
        r_add = tc.post(
            "/events",
            headers={"Authorization": "Bearer secret-admin-123"},
            json={
                "id": "fomc_test_db",
                "label": "FOMC Policy Decision",
                "type": "FOMC",
                "impact": "HIGH",
                "timestamp": future_ts,
                "notes": "Seeded via API",
            },
        )
        assert r_add.status_code == 200
        ev_loaded = tc.get("/events").json()
        assert ev_loaded["events_loaded"] == 1
        assert ev_loaded["stale_calendar"] is False

        # DELETE /events/{id} removes event from DB
        r_del = tc.delete("/events/fomc_test_db", headers={"X-Admin-Token": "secret-admin-123"})
        assert r_del.status_code == 200
        assert tc.get("/events").json()["events_loaded"] == 0

        # Resume clears pause cleanly
        r_res = tc.post("/resume", headers={"X-Admin-Token": "secret-admin-123"}, json={"by": "ops@vinith"})
        assert r_res.status_code == 200
        assert r_res.json()["pause_state"]["paused"] is False
    finally:
        main_mod.signal_engine.state_store.set_collection(orig_state_col)
        main_mod.signal_engine.lock_manager.set_collections(None, None)
        main_mod.signal_engine.signal_logger.set_collection(orig_sig_col)
        if main_mod.signal_engine.scan_logger is not None:
            main_mod.signal_engine.scan_logger.set_collection(orig_scan_col)
        if main_mod.signal_engine.event_calendar is not None:
            main_mod.signal_engine.event_calendar.set_source(
                orig_ev_source or ManualJsonEventSource(cfg_mod.config.events.events_file)
            )
