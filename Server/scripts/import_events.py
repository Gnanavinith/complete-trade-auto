"""
One-time / Idempotent Event Calendar Seed Script.
Imports validated macro events from `Server/data/events.json` (or `--file`) into MongoDB
(`events` or `dev_events` collection depending on `ENGINE_ROLE`).

Usage:
    python Server/scripts/import_events.py
    python Server/scripts/import_events.py --file Server/data/events_historical_2022_2026.json --overwrite
"""
import argparse
import logging
from pathlib import Path
import sys

_SERVER_DIR = Path(__file__).resolve().parent.parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from app.config import config
from app.db import close_sync_mongo, connect_sync_mongo
from app.events import MongoEventSource

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("import_events")


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed MongoDB events collection from JSON file")
    parser.add_argument("--file", default=str(config.events.events_file), help="Path to events JSON file")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing event documents by id")
    args = parser.parse_args()

    sync_db = connect_sync_mongo()
    if sync_db is None:
        log.error("Cannot connect to MongoDB; verify MONGODB_URI.")
        return 1

    try:
        col_name = config.collection_name(config.mongodb_events_collection)
        src = MongoEventSource(sync_db[col_name])
        imported = src.seed_from_json(args.file, overwrite=args.overwrite)
        total = sync_db[col_name].count_documents({})
        log.info("Imported %d event(s) into '%s' (total now: %d).", imported, col_name, total)
        return 0
    finally:
        close_sync_mongo()


if __name__ == "__main__":
    raise SystemExit(main())
