"""
MongoDB database connector and synchronous + asynchronous helpers for persisting
signals, trades, equity logs, subscribers, scan_log, events, engine_state, and engine_lock.
Respects `ENGINE_ROLE=dev` collection prefixing via `config.collection_name(...)`.
"""
import logging
from typing import Optional, Dict, Any, List
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ASCENDING, DESCENDING, MongoClient
from app.config import config

log = logging.getLogger("db")


class Database:
    client: Optional[AsyncIOMotorClient] = None
    db = None
    sync_client: Optional[MongoClient] = None
    sync_db = None


db_manager = Database()


def _clean_mongo_uri() -> tuple[str, str]:
    clean_uri = config.mongodb_uri.strip().strip('"').strip("'")
    if "MONGO_URI=" in clean_uri:
        clean_uri = clean_uri.split("MONGO_URI=")[-1]

    masked_uri = clean_uri
    if "@" in clean_uri and "://" in clean_uri:
        prefix, rest = clean_uri.split("://", 1)
        if "@" in rest:
            credentials, host_part = rest.split("@", 1)
            if ":" in credentials:
                user = credentials.split(":", 1)[0]
                masked_uri = f"{prefix}://{user}:****@{host_part}"
    return clean_uri, masked_uri


def ensure_sync_indexes(sync_db: Any) -> None:
    """Create required unique, query, and TTL indexes on synchronous MongoDB collections."""
    if sync_db is None:
        return
    try:
        sig_col = sync_db[config.collection_name(config.mongodb_signals_collection)]
        sig_col.create_index("id", unique=True)
        sig_col.create_index([("created_ts", DESCENDING)])

        sub_col = sync_db[config.collection_name(config.mongodb_subscribers_collection)]
        sub_col.create_index("chat_id", unique=True)

        scan_col = sync_db[config.collection_name(config.mongodb_scan_log_collection)]
        scan_col.create_index("bar_ts", unique=True)
        scan_col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)

        ev_col = sync_db[config.collection_name(config.mongodb_events_collection)]
        ev_col.create_index("id", unique=True)
        ev_col.create_index([("timestamp", ASCENDING)])

        # Production engine_lock and dev_engine_lock TTL indexes (30s lease expiry)
        prod_lock_col = sync_db[config.mongodb_engine_lock_collection]
        prod_lock_col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
        if config.is_dev:
            dev_lock_col = sync_db[config.collection_name(config.mongodb_engine_lock_collection)]
            dev_lock_col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    except Exception as idx_exc:
        log.debug("Sync index creation skipped/partial on Mongo collections: %s", idx_exc)


def connect_sync_mongo() -> Any:
    """Connect synchronous PyMongo client for engine threads & sync read endpoints."""
    if db_manager.sync_db is not None:
        return db_manager.sync_db
    clean_uri, masked_uri = _clean_mongo_uri()
    try:
        client = MongoClient(clean_uri, serverSelectionTimeoutMS=5000)
        client.admin.command("ping")
        db_manager.sync_client = client
        db_manager.sync_db = client[config.mongodb_db_name]
        ensure_sync_indexes(db_manager.sync_db)
        log.info(
            "Connected sync MongoDB client (%s, db=%s, role=%s, dev_prefix=%s)",
            masked_uri,
            config.mongodb_db_name,
            config.engine_role,
            config.is_dev,
        )
        return db_manager.sync_db
    except Exception as e:
        db_manager.sync_db = None
        log.warning("Could not connect sync MongoDB (%s): %s", masked_uri, e)
        return None


def close_sync_mongo() -> None:
    if db_manager.sync_client is not None:
        try:
            db_manager.sync_client.close()
        except Exception:
            pass
        db_manager.sync_client = None
        db_manager.sync_db = None


async def connect_mongo():
    clean_uri, masked_uri = _clean_mongo_uri()
    log.info("Attempting to connect to MongoDB at %s...", masked_uri)
    try:
        db_manager.client = AsyncIOMotorClient(clean_uri, serverSelectionTimeoutMS=5000)
        db_manager.db = db_manager.client[config.mongodb_db_name]
        await db_manager.client.admin.command("ping")

        col_names = (
            config.collection_name(config.mongodb_signals_collection),
            config.collection_name(config.mongodb_trades_collection),
            config.collection_name(config.mongodb_equity_collection),
            config.collection_name(config.mongodb_subscribers_collection),
            config.collection_name(config.mongodb_scan_log_collection),
            config.collection_name(config.mongodb_engine_state_collection),
            config.collection_name(config.mongodb_engine_lock_collection),
            config.collection_name(config.mongodb_events_collection),
        )
        existing_cols = set(await db_manager.db.list_collection_names())
        for col_name in col_names:
            if col_name and col_name not in existing_cols:
                try:
                    await db_manager.db.create_collection(col_name)
                except Exception:
                    pass

        try:
            sig_col = db_manager.db[config.collection_name(config.mongodb_signals_collection)]
            await sig_col.create_index("id", unique=True)
            await sig_col.create_index([("created_ts", -1)])

            sub_col = db_manager.db[config.collection_name(config.mongodb_subscribers_collection)]
            await sub_col.create_index("chat_id", unique=True)

            scan_col = db_manager.db[config.collection_name(config.mongodb_scan_log_collection)]
            await scan_col.create_index("bar_ts", unique=True)
            await scan_col.create_index([("expires_at", 1)], expireAfterSeconds=0)

            ev_col = db_manager.db[config.collection_name(config.mongodb_events_collection)]
            await ev_col.create_index("id", unique=True)
            await ev_col.create_index([("timestamp", 1)])

            lock_col = db_manager.db[config.collection_name(config.mongodb_engine_lock_collection)]
            await lock_col.create_index([("expires_at", 1)], expireAfterSeconds=0)
        except Exception as idx_exc:
            log.debug("Index creation skipped on Mongo collections: %s", idx_exc)

        connect_sync_mongo()
        log.info(
            "Connected to MongoDB successfully (DB: %s, role=%s, signals=%s, state=%s)",
            config.mongodb_db_name,
            config.engine_role,
            config.collection_name(config.mongodb_signals_collection),
            config.collection_name(config.mongodb_engine_state_collection),
        )
    except Exception as e:
        db_manager.db = None
        log.warning("Could not connect to MongoDB (running without DB persistence): %s", e)


async def close_mongo():
    close_sync_mongo()
    if db_manager.client:
        db_manager.client.close()
        log.info("Closed MongoDB connection.")


async def save_trade(trade_doc: Dict[str, Any]):
    if db_manager.db is not None:
        try:
            doc = dict(trade_doc)
            if config.is_dev:
                doc["is_test"] = True
            await db_manager.db[config.collection_name(config.mongodb_trades_collection)].insert_one(doc)
            log.info("Trade entry stored in MongoDB (%s) successfully.", config.collection_name(config.mongodb_trades_collection))
        except Exception as e:
            log.error("Failed to save trade to MongoDB: %s", e)


async def save_trade_exit(filter_query: Dict[str, Any], exit_doc: Dict[str, Any]):
    if db_manager.db is not None:
        try:
            doc = dict(exit_doc)
            if config.is_dev:
                doc["is_test"] = True
            await db_manager.db[config.collection_name(config.mongodb_trades_collection)].update_one(
                filter_query, {"$set": doc}, upsert=True
            )
            log.info("Trade exit & PnL stored in MongoDB (%s) successfully.", config.collection_name(config.mongodb_trades_collection))
        except Exception as e:
            log.error("Failed to save trade exit to MongoDB: %s", e)


async def save_equity_snapshot(snapshot_doc: Dict[str, Any]):
    if db_manager.db is not None:
        try:
            doc = dict(snapshot_doc)
            if config.is_dev:
                doc["is_test"] = True
            await db_manager.db[config.collection_name(config.mongodb_equity_collection)].insert_one(doc)
        except Exception as e:
            log.error("Failed to save equity snapshot to MongoDB: %s", e)


async def get_recent_trades_from_db(limit: int = 100) -> List[Dict[str, Any]]:
    if db_manager.db is not None:
        try:
            cursor = db_manager.db[config.collection_name(config.mongodb_trades_collection)].find({}, {"_id": 0}).sort("ts", -1).limit(limit)
            return await cursor.to_list(length=limit)
        except Exception as e:
            log.error("Failed to fetch trades from MongoDB: %s", e)
    return []


async def save_signal_to_db(signal_doc: Dict[str, Any]):
    if db_manager.db is not None:
        try:
            doc = dict(signal_doc)
            if config.is_dev:
                doc["is_test"] = True
            await db_manager.db[config.collection_name(config.mongodb_signals_collection)].update_one(
                {"id": doc["id"]},
                {"$set": doc},
                upsert=True,
            )
        except Exception as e:
            log.error("Failed to save signal to MongoDB: %s", e)


async def get_signals_from_db(limit: int = 200) -> List[Dict[str, Any]]:
    if db_manager.db is not None:
        try:
            cursor = (
                db_manager.db[config.collection_name(config.mongodb_signals_collection)]
                .find({}, {"_id": 0})
                .sort("created_ts", -1)
                .limit(limit)
            )
            return await cursor.to_list(length=limit)
        except Exception as e:
            log.error("Failed to fetch signals from MongoDB: %s", e)
    return []


def sync_get_signals_from_db(limit: int = 200) -> List[Dict[str, Any]]:
    if db_manager.sync_db is not None:
        try:
            col = db_manager.sync_db[config.collection_name(config.mongodb_signals_collection)]
            return list(col.find({}, {"_id": 0}).sort("created_ts", DESCENDING).limit(limit))
        except Exception as e:
            log.error("Failed to fetch signals from sync MongoDB: %s", e)
    return []


def sync_upsert_signal_to_db(signal_doc: Dict[str, Any]) -> None:
    if db_manager.sync_db is not None and signal_doc.get("id"):
        try:
            doc = dict(signal_doc)
            if config.is_dev:
                doc["is_test"] = True
            col = db_manager.sync_db[config.collection_name(config.mongodb_signals_collection)]
            col.update_one({"id": doc["id"]}, {"$set": doc}, upsert=True)
        except Exception as e:
            log.error("Failed to upsert signal to sync MongoDB: %s", e)


async def upsert_telegram_subscriber(chat_id: str, meta: Optional[Dict[str, Any]] = None):
    if db_manager.db is not None:
        try:
            doc: Dict[str, Any] = {"chat_id": str(chat_id), "active": True}
            if config.is_dev:
                doc["is_test"] = True
            if meta:
                for k in ("chat_type", "username", "first_name", "last_name", "title", "subscribed_ts"):
                    if meta.get(k) is not None:
                        doc[k] = meta[k]
            await db_manager.db[config.collection_name(config.mongodb_subscribers_collection)].update_one(
                {"chat_id": str(chat_id)},
                {"$set": doc},
                upsert=True,
            )
        except Exception as e:
            log.error("Failed to save Telegram subscriber to MongoDB: %s", e)


async def remove_telegram_subscriber(chat_id: str):
    if db_manager.db is not None:
        try:
            await db_manager.db[config.collection_name(config.mongodb_subscribers_collection)].update_one(
                {"chat_id": str(chat_id)},
                {"$set": {"active": False}},
            )
        except Exception as e:
            log.error("Failed to deactivate Telegram subscriber in MongoDB: %s", e)


async def save_scan_log_to_db(scan_doc: Dict[str, Any]):
    if db_manager.db is not None and scan_doc.get("bar_ts") is not None:
        try:
            doc = dict(scan_doc)
            if config.is_dev:
                doc["is_test"] = True
            await db_manager.db[config.collection_name(config.mongodb_scan_log_collection)].update_one(
                {"bar_ts": int(doc["bar_ts"])},
                {"$set": doc},
                upsert=True,
            )
        except Exception as e:
            log.error("Failed to save scan_log row to MongoDB: %s", e)


async def get_telegram_subscribers() -> List[Dict[str, Any]]:
    if db_manager.db is not None:
        try:
            cursor = db_manager.db[config.collection_name(config.mongodb_subscribers_collection)].find(
                {"active": {"$ne": False}},
                {"_id": 0},
            )
            return await cursor.to_list(length=500)
        except Exception as e:
            log.error("Failed to fetch Telegram subscribers from MongoDB: %s", e)
    return []
