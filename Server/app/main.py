"""
Main FastAPI application for Complete Trade Auto — Phase 1: Signal-Only Mode (BTC Only).
Analyses Delta Exchange India read-only BTCUSD market data via SMC,
logs signals + performance stats, pushes updates via WebSocket, and sends Telegram alerts.
Order placement is hard-disabled via EXECUTION_ENABLED=false.
"""
import os
import sys

# Ensure 'Server' root is in sys.path regardless of execution directory
_server_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _server_dir not in sys.path:
    sys.path.insert(0, _server_dir)

import asyncio
import hmac
import logging
import time
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import config
from app.delta_client import make_delta_client
from app.events import MongoEventSource
from app.price_feed import PriceFeed
from app.signal_engine import SignalOnlyEngine
from app.backtest import Backtester, compute_cost_diagnostics
from app.telegram import telegram_notifier
from app.db import (
    connect_mongo,
    close_mongo,
    db_manager,
    save_signal_to_db,
    save_scan_log_to_db,
    get_signals_from_db,
    upsert_telegram_subscriber,
    remove_telegram_subscriber,
    get_telegram_subscribers,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("main")

# Force paper/read-only client in Phase 1
client = make_delta_client(config.delta)
price_feed = PriceFeed(config, client, notifier=telegram_notifier, symbol=config.strategy.symbol)
signal_engine = SignalOnlyEngine(config, client, price_feed=price_feed)

log.info(
    "Phase 1 Signal-Only Mode active | Delta env=%s base_url=%s ws_url=%s execution_enabled=%s telegram_configured=%s",
    config.delta.env,
    config.delta.base_url,
    config.delta.ws_url,
    config.execution_enabled,
    telegram_notifier.is_configured(),
)

_ws_clients: list[WebSocket] = []
engine_task: asyncio.Task | None = None
_started_at: float = time.time()
_last_cycle_at: float | None = None
_engine_lock: asyncio.Lock | None = None
_candle_close_event: asyncio.Event | None = None
_pending_closed_candle_ts: int | None = None


def _get_engine_lock() -> asyncio.Lock:
    global _engine_lock
    if _engine_lock is None:
        _engine_lock = asyncio.Lock()
    return _engine_lock


def _get_candle_close_event() -> asyncio.Event:
    global _candle_close_event
    if _candle_close_event is None:
        _candle_close_event = asyncio.Event()
    return _candle_close_event


def seconds_until_next_15m_close(now_ts: float | None = None, offset_sec: int = 3) -> float:
    """Return seconds until next HH:MM:03 UTC for :00/:15/:30/:45."""
    now = time.time() if now_ts is None else float(now_ts)
    current_bucket = int(now // 900) * 900
    target = current_bucket + offset_sec
    if now >= target:
        target += 900
    return max(0.5, target - now)


async def _persist_if_signal(cycle_result: dict):
    sig = cycle_result.get("signal")
    if sig and cycle_result.get("action") in (
        "new_signal",
        "signal_tp1_hit",
        "signal_tp2_hit",
        "signal_sl_hit",
        "signal_invalidated",
        "signal_expired",
        "signal_cancelled",
        "monitoring_active",
    ):
        await save_signal_to_db(sig)


def attach_mongo_stores(sync_db) -> None:
    """Attach MongoDB collections as single source of truth across engine and API."""
    if sync_db is None:
        return
    signal_engine.state_store.set_collection(sync_db[config.collection_name(config.mongodb_engine_state_collection)])
    signal_engine.lock_manager.set_collections(
        prod_collection=sync_db[config.mongodb_engine_lock_collection],
        dev_collection=sync_db[config.collection_name(config.mongodb_engine_lock_collection)],
    )
    signal_engine.signal_logger.set_collection(
        sync_db[config.collection_name(config.mongodb_signals_collection)],
        is_test=config.is_dev,
    )
    if signal_engine.scan_logger is not None:
        signal_engine.scan_logger.set_collection(
            sync_db[config.collection_name(config.mongodb_scan_log_collection)],
            is_test=config.is_dev,
        )
    if signal_engine.event_calendar is not None:
        ev_source = MongoEventSource(sync_db[config.collection_name(config.mongodb_events_collection)])
        signal_engine.event_calendar.set_source(ev_source)


def _require_admin_token(request: Request) -> None:
    expected = os.getenv("ADMIN_TOKEN", config.admin_token).strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="ADMIN_TOKEN is not configured on the server.",
        )
    provided = request.headers.get("X-Admin-Token", "").strip()
    if not provided:
        auth_hdr = request.headers.get("Authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            provided = auth_hdr[7:].strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing admin token.")


async def _run_slow_scan_async(closed_candle_ts: int | None = None, force: bool = False) -> dict:
    global _last_cycle_at
    if not signal_engine.lock_manager.is_writer:
        return {
            "timestamp": int(time.time()),
            "status": "ok",
            "action": "standby",
            "reason": f"STANDBY (writer lock held by {signal_engine.lock_manager.current_status.lock_holder})",
            "mode": "SIGNAL_ONLY",
        }
    async with _get_engine_lock():
        cycle_result = await asyncio.to_thread(
            signal_engine.run_slow_scan,
            None,
            closed_candle_ts,
            force,
        )
        _last_cycle_at = time.time()
        log.info("Slow SMC scan: action=%s reason=%s", cycle_result.get("action"), cycle_result.get("reason", ""))
        if signal_engine.signal_logger._col is None:
            await _persist_if_signal(cycle_result)
        if signal_engine.scan_logger is not None and signal_engine.scan_logger.storage_backend != "mongodb":
            latest_scans = signal_engine.scan_logger.query(limit=1)
            if latest_scans:
                await save_scan_log_to_db(latest_scans[0])
        await _broadcast({"type": "signal_update", "result": cycle_result})
        return cycle_result


async def _on_price_tick(snap: dict):
    global _last_cycle_at
    if signal_engine.lock_manager.is_writer and signal_engine.signal_logger.get_active_signal() is not None:
        async with _get_engine_lock():
            tick_result = await asyncio.to_thread(signal_engine.run_fast_tick)
            _last_cycle_at = time.time()
            if tick_result.get("event"):
                log.info("Fast path event: %s | action=%s", tick_result.get("event"), tick_result.get("action"))
                if signal_engine.signal_logger._col is None:
                    await _persist_if_signal(tick_result)
                await _broadcast({"type": "signal_update", "result": tick_result})
    if _ws_clients:
        await _broadcast({"type": "price_tick", "feed": price_feed.get_metrics()})


async def _on_15m_candle_close(closed_ts: int):
    global _pending_closed_candle_ts
    _pending_closed_candle_ts = closed_ts
    _get_candle_close_event().set()


async def signal_loop():
    """
    Two-speed engine coordinator with single-writer lock lease:
    - Slow path runs on 15m candle close (WS candlestick event or HH:MM:03 UTC at :00/:15/:30/:45).
    - Fast path runs on throttled WS ticks (<=1/s) while PENDING_ENTRY or ACTIVE, with 1s safety check.
    - Non-writer STANDBY instances renew/monitor lock heartbeat cleanly and take over on expiry.
    """
    global _last_cycle_at, _pending_closed_candle_ts
    log.info(
        "Starting Two-Speed SignalOnlyEngine loop (instance=%s, role=%s, state_source=%s)...",
        signal_engine.lock_manager.instance_name,
        signal_engine.lock_manager.configured_role,
        signal_engine.state_store.state_source,
    )
    try:
        await asyncio.to_thread(signal_engine.lock_manager.acquire_or_renew)
        await asyncio.to_thread(signal_engine.initialize)
    except Exception as e:
        log.error("Signal engine initialization error: %s", e)

    # Wait briefly for initial WS price before running boot scan
    for _ in range(30):
        if price_feed.last_price is not None:
            break
        await asyncio.sleep(0.1)

    if signal_engine.lock_manager.is_writer:
        try:
            await _run_slow_scan_async(force=True)
        except Exception as e:
            log.error("Initial slow scan error: %s", e)

    evt = _get_candle_close_event()
    last_reminder_check = 0.0
    last_lock_refresh = 0.0
    was_writer = signal_engine.lock_manager.is_writer
    while True:
        try:
            now_m = time.monotonic()
            if (now_m - last_lock_refresh) >= 10.0:
                last_lock_refresh = now_m
                lock_stat = await asyncio.to_thread(signal_engine.lock_manager.acquire_or_renew)
                if lock_stat.is_writer and not was_writer:
                    log.info("Lock acquired by '%s'; reconciling shared state before scanning.", lock_stat.instance_name)
                    await asyncio.to_thread(signal_engine.reconcile_state)
                was_writer = lock_stat.is_writer

            if not signal_engine.lock_manager.is_writer:
                evt.clear()
                await asyncio.sleep(5.0)
                continue

            if (now_m - last_reminder_check) >= 25.0 and signal_engine.event_calendar is not None:
                last_reminder_check = now_m
                due_msgs = await asyncio.to_thread(signal_engine.event_calendar.check_notifications, None)
                for msg_txt in due_msgs:
                    await asyncio.to_thread(telegram_notifier.send_message, msg_txt)

            has_active = signal_engine.signal_logger.get_active_signal() is not None
            wait_sec = 1.0 if has_active else min(30.0, seconds_until_next_15m_close(offset_sec=3))
            triggered_by_ws = False
            try:
                await asyncio.wait_for(evt.wait(), timeout=wait_sec)
                triggered_by_ws = True
            except asyncio.TimeoutError:
                pass

            if triggered_by_ws:
                evt.clear()
                closed_ts = _pending_closed_candle_ts
                _pending_closed_candle_ts = None
                await _run_slow_scan_async(closed_candle_ts=closed_ts, force=False)
            elif has_active:
                # 1s safety fast-path check for expiry/stale feed/event block when active signal exists
                async with _get_engine_lock():
                    tick_result = await asyncio.to_thread(signal_engine.run_fast_tick)
                    _last_cycle_at = time.time()
                    if tick_result.get("event"):
                        if signal_engine.signal_logger._col is None:
                            await _persist_if_signal(tick_result)
                        await _broadcast({"type": "signal_update", "result": tick_result})
                # Check if 15m boundary also arrived
                if seconds_until_next_15m_close(offset_sec=3) > 895:
                    await _run_slow_scan_async(force=False)
            elif seconds_until_next_15m_close(offset_sec=3) > 895 or seconds_until_next_15m_close(offset_sec=3) <= 1.0:
                # HH:MM:03 UTC boundary reached
                await _run_slow_scan_async(force=False)

        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error("Error in two-speed signal loop: %s", e)
            await asyncio.sleep(2.0)


async def _broadcast(payload: dict):
    dead = []
    for ws in _ws_clients:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in _ws_clients:
            _ws_clients.remove(ws)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_mongo()
    if db_manager.sync_db is not None:
        attach_mongo_stores(db_manager.sync_db)

    # Hydrate Telegram subscribers from MongoDB & ensure env seed IDs are persisted
    try:
        db_subs = await get_telegram_subscribers()
        telegram_notifier.merge_subscribers([s.get("chat_id") for s in db_subs if s.get("chat_id")])
        if signal_engine.lock_manager.acquire_or_renew().is_writer:
            for seed_id in telegram_notifier._parse_env_chat_ids():
                await upsert_telegram_subscriber(seed_id, {"chat_type": "seed", "subscribed_ts": int(time.time())})
    except Exception as e:
        log.warning("Could not hydrate Telegram subscribers from MongoDB: %s", e)

    global engine_task
    price_feed.set_callbacks(
        on_tick=_on_price_tick,
        on_candle_close=_on_15m_candle_close,
        tick_throttle_sec=1.0,
    )
    await price_feed.start()
    engine_task = asyncio.create_task(signal_loop())
    yield
    if engine_task:
        engine_task.cancel()
        try:
            await engine_task
        except asyncio.CancelledError:
            pass
    signal_engine.lock_manager.release()
    await price_feed.stop()
    await close_mongo()


_default_cors_origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:3000",
    "https://complete-trade-auto-8hhe.onrender.com",
    "https://complete-trade-auto.onrender.com",
    "https://cerulean-pastelito-d34ce8.netlify.app",
]
_extra_cors_origins = [
    o.strip().rstrip("/")
    for o in config.cors_origins.split(",")
    if o.strip() and o.strip() != "*"
]
_allowed_cors_origins = list(dict.fromkeys([*_default_cors_origins, *_extra_cors_origins]))
_cors_origin_regex = (
    r"^https?://.*$"
    if config.cors_allow_all
    else r"https://.*\.netlify\.app|https://.*\.onrender\.com"
)

app = FastAPI(title="Complete Trade Auto — Phase 1 Signal-Only SMC Engine", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_cors_origins,
    allow_origin_regex=_cors_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_policy():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Privacy Policy - Complete Trade Auto</title>
        <style>
            body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; line-height: 1.6; color: #333; max-width: 800px; margin: 40px auto; padding: 0 20px; background: #f9fafb; }
            .container { background: #fff; padding: 40px; border: 1px solid #e5e7eb; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
            h1 { font-size: 28px; margin-bottom: 8px; color: #111; }
            h2 { font-size: 18px; margin-top: 24px; color: #1f2937; }
            p, li { font-size: 14px; color: #4b5563; }
        </style>
    </head>
    <body>
        <div class="container">
            <h1>Privacy Policy</h1>
            <p>Welcome to <strong>Complete Trade Auto</strong>. In Phase 1 (Signal-Only Mode), the system uses read-only BTC market data to deliver SMC trade signals via Telegram and the web dashboard without executing any exchange orders.</p>
        </div>
    </body>
    </html>
    """


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    now = time.time()
    loop_stopped = engine_task is not None and engine_task.done()
    stale_cycle = (
        (_last_cycle_at is not None and (now - _last_cycle_at) > 1200)
        or (engine_task is not None and _last_cycle_at is None and (now - _started_at) > 1200)
    )
    if loop_stopped or stale_cycle:
        return JSONResponse(
            status_code=503,
            content={
                "status": "stalled",
                "mode": "SIGNAL_ONLY",
                "execution_enabled": config.execution_enabled,
                "loop_stopped": loop_stopped,
                "seconds_since_last_cycle": round(now - (_last_cycle_at or _started_at), 1),
            },
        )
    return {
        "status": "ok",
        "mode": "SIGNAL_ONLY",
        "execution_enabled": config.execution_enabled,
        "env": config.delta.env,
        "symbol": signal_engine.btc_symbol,
        "telegram_configured": telegram_notifier.is_configured(),
        "seconds_since_last_cycle": round(now - _last_cycle_at, 1) if _last_cycle_at else None,
    }


@app.get("/status")
def get_status():
    active_signal = signal_engine.signal_logger.get_active_signal()
    latest_signal = signal_engine.signal_logger.get_latest_signal()
    stats = signal_engine.signal_logger.compute_stats()

    manual_amt = float(os.getenv("MANUAL_AMOUNT", config.manual_amount))
    manual_ccy = os.getenv("MANUAL_AMOUNT_CURRENCY", config.manual_amount_currency).strip().upper() or "INR"
    account_balance = {
        "source": "env_manual",
        "amount": manual_amt,
        "currency": manual_ccy,
        "usd": manual_amt if manual_ccy == "USD" else config.reference_balance_usd,
        "inr": manual_amt if manual_ccy == "INR" else config.reference_balance_inr,
    }
    if config.show_delta_balance and config.delta.api_key and config.delta.api_secret:
        try:
            bals = client.get_wallet_balances()
            usd_bal = next(
                (b for b in bals if (b.get("asset_symbol") or b.get("asset") or "").upper() in ("USD", "USDT", "USDC")),
                None,
            )
            if usd_bal is not None:
                usd_val = round(float(usd_bal.get("balance", 0.0)), 4)
                inr_val = round(float(usd_bal.get("balance_inr", 0.0)), 2)
                account_balance = {
                    "source": "delta_live",
                    "amount": usd_val,
                    "currency": "USD",
                    "usd": usd_val,
                    "inr": inr_val,
                }
        except Exception:
            pass

    target_sig = active_signal or latest_signal
    bucket_estimate = None
    if target_sig and signal_engine.bucket_stats is not None:
        try:
            bucket_estimate = signal_engine.bucket_stats.lookup_signal_bucket(target_sig)
        except Exception:
            bucket_estimate = None

    feed_metrics = price_feed.get_metrics()
    live_price = feed_metrics.get("last_price")
    if live_price is not None:
        signal_engine.last_price = float(live_price)

    diag = dict(signal_engine.last_diagnostic or {})
    if feed_metrics.get("is_stale"):
        diag.setdefault("feed_status", "STALE FEED")

    now_ts = int(time.time())
    shared_st = signal_engine.state_store.get_state(now_ts=now_ts)
    pause_state = signal_engine.get_pause_state(now_ts=now_ts)
    events_state = signal_engine.event_calendar.summary_state(now_ts=now_ts) if signal_engine.event_calendar else None

    sh_raw = dict(shared_st.get("shock") or {})
    sh_until = int(sh_raw.get("until_bar_ts") or 0)
    sh_active = bool(sh_raw.get("active") and (sh_until <= 0 or now_ts < sh_until))
    shock_state = {
        "active": sh_active,
        "triggered_at_bar": sh_raw.get("triggered_at_bar"),
        "until_bar_ts": sh_until if sh_active else 0,
        "cooldown_until_ts": sh_until if sh_active else 0,
        "triggers": list(sh_raw.get("triggers") or []) if sh_active else [],
        "last_oi": sh_raw.get("last_oi"),
        "last_funding": sh_raw.get("last_funding"),
        "last_checked_ts": sh_raw.get("last_checked_ts"),
        "range_atr_ratio": sh_raw.get("range_atr_ratio"),
        "move_pct": sh_raw.get("move_pct"),
        "oi_change_1h_pct": sh_raw.get("oi_change_1h_pct"),
        "funding_rate_pct": sh_raw.get("funding_rate_pct"),
        "fields_in_use": list(signal_engine.shock_guard.last_fields_in_use),
    }

    lock_info = signal_engine.lock_manager.read_lock_info().to_dict(now_ts=now_ts)

    return {
        "mode": "SIGNAL_ONLY",
        "loop_mode": "TWO_SPEED",
        "execution_enabled": config.execution_enabled,
        "state_source": signal_engine.state_store.state_source,
        "is_test": config.is_dev,
        "instance": {
            "name": lock_info["instance_name"],
            "configured_role": lock_info["configured_role"],
            "effective_role": lock_info["effective_role"],
            "is_writer": lock_info["is_writer"],
            "lock_holder": lock_info["lock_holder"],
            "heartbeat_ts": lock_info["heartbeat_ts"],
            "heartbeat_age_sec": lock_info["heartbeat_age_sec"],
            "expires_at_ts": lock_info["expires_at_ts"],
            "is_production_lock": lock_info["is_production_lock"],
        },
        "symbol": signal_engine.btc_symbol,
        "price": live_price,
        "bid": feed_metrics.get("bid"),
        "ask": feed_metrics.get("ask"),
        "mark_price": feed_metrics.get("mark_price"),
        "feed": feed_metrics,
        "pause_state": pause_state,
        "events": events_state,
        "shock": shock_state,
        "loss_guard": dict(shared_st.get("loss_guard") or {}),
        "cooldown": dict(shared_st.get("cooldown") or {}),
        "last_scan_bar_ts": shared_st.get("last_scan_bar_ts"),
        "engine_state_version": shared_st.get("version"),
        "active_signal": active_signal,
        "latest_signal": latest_signal,
        "bucket_estimate": bucket_estimate,
        "stats": stats,
        "smc": signal_engine.smc_strategy.last_signal.to_dict() if signal_engine.smc_strategy.last_signal else None,
        "diagnostic": diag,
        "telegram_configured": telegram_notifier.is_configured(),
        "cooldown_until_ts": signal_engine.last_cooldown_until_ts,
        "seconds_since_last_cycle": round(time.time() - _last_cycle_at, 1) if _last_cycle_at else None,
        "account_balance": account_balance,
    }


@app.get("/config")
def get_config():
    """Return active Phase 1 Signal-Only SMC configuration (no martingale, execution disabled)."""
    return {
        "mode": "SIGNAL_ONLY",
        "execution_enabled": config.execution_enabled,
        "signal": {
            "symbol": signal_engine.btc_symbol,
            "timeframe": config.strategy.timeframe,
            "ema_fast": 9,
            "ema_slow": 21,
            "ema_filter": config.strategy.smc_ema_filter,
        },
        "smc": {
            "bias_timeframes": ["4H", "1H"],
            "entry_timeframe": config.strategy.timeframe,
            "entry_zones": ["FVG", "OB", "IFVG", "BREAKER"],
            "entry_order_type": config.strategy.entry_order_type,
            "tick_size": config.strategy.tick_size,
            "limit_fill_ticks": config.strategy.limit_fill_ticks,
            "stop_buffer_atr": config.strategy.smc_stop_buffer_atr,
            "sessions_utc": [
                f"{config.strategy.london_start_utc}-{config.strategy.london_end_utc} (London)",
                f"{config.strategy.ny_start_utc}-{config.strategy.ny_end_utc} (New York)",
            ],
            "session_filter": config.strategy.smc_session_filter,
            "news_filter": config.strategy.smc_news_filter,
            "min_rr_ratio": config.risk.min_rr_ratio,
            "preferred_rr_ratio": config.risk.preferred_rr_ratio,
            "tp1_fraction": config.risk.tp1_fraction,
            "risk_per_trade_pct": round(config.risk.risk_per_trade_pct * 100.0, 3),
            "taker_fee_pct": config.risk.taker_fee_pct,
            "maker_fee_pct": config.risk.maker_fee_pct,
            "slippage_pct": config.risk.slippage_pct,
            "max_cost_r": config.risk.max_cost_r,
            "cooldown_bars": config.strategy.signal_cooldown_bars,
            "expiry_bars": config.strategy.signal_expiry_bars,
            "min_distance_to_zone_atr": config.strategy.min_distance_to_zone_atr,
            "chase_protection_enabled": config.strategy.chase_protection_enabled,
            "chase_protection_r": config.strategy.chase_protection_r,
        },
        "feed": {
            "ws_url": config.delta.ws_url,
            "stale_threshold_sec": config.delta.feed_stale_sec,
            "rest_fallback_sec": config.delta.ws_rest_fallback_sec,
            "heartbeat_timeout_sec": config.delta.ws_heartbeat_timeout_sec,
        },
        "events": {
            "enabled": config.events.enabled,
            "stale_warning_days": config.events.stale_warning_days,
            "daily_brief_utc": config.events.daily_brief_utc,
            "reminder_minutes": list(config.events.reminder_minutes),
            "rules": {
                k: {
                    "minutes_before": v.minutes_before,
                    "minutes_after": v.minutes_after,
                    "action": v.action,
                }
                for k, v in config.events.rules.items()
            },
        },
        "shock": {
            "enabled": config.shock.enabled,
            "range_atr_mult": config.shock.range_atr_mult,
            "move_pct": config.shock.move_pct,
            "move_lookback_bars": config.shock.move_lookback_bars,
            "oi_pct": config.shock.oi_pct,
            "funding_pct": config.shock.funding_pct,
            "cooldown_bars": config.shock.cooldown_bars,
        },
        "telegram": {
            "configured": telegram_notifier.is_configured(),
            "has_token": bool(telegram_notifier.bot_token),
            "has_chat_id": bool(telegram_notifier.chat_id),
            "subscriber_count": len(telegram_notifier.get_target_chat_ids()),
        },
        "delta": {
            "env": config.delta.env,
            "base_url": config.delta.base_url,
            "read_only": True,
        },
    }


@app.get("/signals")
def list_signals(limit: int = 100):
    """Return persisted SMC signal history."""
    return signal_engine.signal_logger.list_signals(limit=limit)


@app.get("/signals/stats")
def signal_stats():
    """Return signal win rate, average RR, net R, and max drawdown stats."""
    return signal_engine.signal_logger.compute_stats()


@app.post("/signals/scan")
async def scan_signals_now():
    """Trigger an immediate read-only SMC market analysis cycle (never executes orders)."""
    if price_feed.last_price is None:
        try:
            ticker = await asyncio.to_thread(client.get_ticker, signal_engine.btc_symbol)
            price_feed.ingest_rest_ticker(ticker)
        except Exception:
            pass
    cycle_result = await _run_slow_scan_async(force=True)
    return cycle_result


@app.post("/test-telegram")
def test_telegram(message: str = "Complete Trade Auto (Phase 1 Signal-Only): Telegram bot connected!"):
    """Send a test notification via Telegram Bot API."""
    success, detail = telegram_notifier.send_message(message)
    return {
        "success": success,
        "detail": detail,
        "configured": telegram_notifier.is_configured(),
        "has_token": bool(telegram_notifier.bot_token),
        "has_chat_id": bool(telegram_notifier.chat_id),
        "chat_id": telegram_notifier.chat_id,
        "subscriber_count": len(telegram_notifier.get_target_chat_ids()),
    }


@app.get("/telegram/subscribers")
async def list_telegram_subscribers():
    """Return active Telegram subscribers (MongoDB + env seed + local fallback)."""
    db_subs = await get_telegram_subscribers()
    return {
        "target_chat_ids": telegram_notifier.get_target_chat_ids(),
        "count": len(telegram_notifier.get_target_chat_ids()),
        "db_subscribers": db_subs,
    }


@app.post("/telegram/webhook")
async def telegram_webhook(update: dict):
    """Handle Telegram bot webhook updates: auto-subscribe on /start or group join, unsubscribe on /stop."""
    now_ts = int(time.time())
    msg = update.get("message") or update.get("edited_message") or update.get("channel_post") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")

    if chat_id is not None:
        text = str(msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        sender = msg.get("from") or {}
        meta = {
            "chat_type": chat.get("type"),
            "username": sender.get("username") or chat.get("username"),
            "first_name": sender.get("first_name") or chat.get("first_name"),
            "last_name": sender.get("last_name") or chat.get("last_name"),
            "title": chat.get("title"),
            "subscribed_ts": now_ts,
        }

        if cmd == "/start":
            telegram_notifier.add_subscriber(chat_id)
            await upsert_telegram_subscriber(str(chat_id), meta)
            telegram_notifier.send_to_chat(
                chat_id,
                f"✅ Subscribed to Complete Trade Auto ({config.strategy.symbol}) signals.\nSend /stop anytime to unsubscribe.",
            )
            return {"ok": True, "action": "subscribed", "chat_id": str(chat_id)}

        if cmd == "/stop":
            telegram_notifier.remove_subscriber(chat_id)
            await remove_telegram_subscriber(str(chat_id))
            telegram_notifier.send_to_chat(
                chat_id,
                "🛑 Unsubscribed from signals. Send /start anytime to resubscribe.",
            )
            return {"ok": True, "action": "unsubscribed", "chat_id": str(chat_id)}

    member_upd = update.get("my_chat_member") or {}
    m_chat = member_upd.get("chat") or {}
    m_chat_id = m_chat.get("id")
    new_status = str((member_upd.get("new_chat_member") or {}).get("status") or "").lower()
    if m_chat_id is not None:
        if new_status in ("member", "administrator"):
            telegram_notifier.add_subscriber(m_chat_id)
            await upsert_telegram_subscriber(
                str(m_chat_id),
                {
                    "chat_type": m_chat.get("type"),
                    "title": m_chat.get("title"),
                    "subscribed_ts": now_ts,
                },
            )
            telegram_notifier.send_to_chat(
                m_chat_id,
                f"✅ Complete Trade Auto ({config.strategy.symbol}) bot connected to this chat.",
            )
            return {"ok": True, "action": "subscribed_member", "chat_id": str(m_chat_id)}
        if new_status in ("left", "kicked"):
            telegram_notifier.remove_subscriber(m_chat_id)
            await remove_telegram_subscriber(str(m_chat_id))
            return {"ok": True, "action": "unsubscribed_member", "chat_id": str(m_chat_id)}

    return {"ok": True, "action": "ignored"}


@app.get("/symbols")
def symbols():
    """Read-only BTCUSD price feed for chart/header display (single price source of truth)."""
    feed_metrics = price_feed.get_metrics()
    active = signal_engine.signal_logger.get_active_signal()
    return [{
        "symbol": signal_engine.btc_symbol,
        "price": feed_metrics.get("last_price"),
        "bid": feed_metrics.get("bid"),
        "ask": feed_metrics.get("ask"),
        "mark_price": feed_metrics.get("mark_price"),
        "feed_age_sec": feed_metrics.get("feed_age_sec"),
        "is_stale": feed_metrics.get("is_stale"),
        "active_signal": 1 if active else 0,
    }]


@app.get("/stats/buckets")
def stats_buckets():
    """Return hierarchical Bayesian bucket posteriors & credible intervals (read-only)."""
    if signal_engine.bucket_stats is None:
        return {"meta": {}, "buckets": {}}
    data = signal_engine.bucket_stats.to_dict()
    return {
        "meta": data.get("meta", {}),
        "buckets": data.get("buckets", {}),
    }


@app.get("/backtest")
def run_backtest(
    entry_order_type: str | None = Query(default=None, pattern="^(market|limit)$"),
    max_cost_r: float | None = Query(default=None, ge=0.0, le=2.0),
    timeframe: str | None = Query(default=None, pattern="^(15m|1h)$"),
    limit: int = Query(default=500, ge=150, le=1500),
):
    """Run historical SMC walk-forward validation on read-only Delta candles."""
    from dataclasses import replace
    try:
        btc_id = client.get_btc_product_id()
        btc_symbol = client._btc_symbol
        tf = timeframe or config.strategy.timeframe
        df_1h = client.get_candles(symbol=btc_symbol, resolution="1h", limit=max(240, limit if tf == "1h" else 200))
        df_primary = df_1h if tf == "1h" else client.get_candles(symbol=btc_symbol, resolution="15m", limit=limit)

        s_cfg = replace(
            config.strategy,
            symbol=btc_symbol,
            timeframe=tf,
            entry_order_type=(entry_order_type or config.strategy.entry_order_type),
        )
        r_cfg = replace(
            config.risk,
            max_cost_r=(config.risk.max_cost_r if max_cost_r is None else float(max_cost_r)),
        )
        backtester = Backtester(
            df_15m=df_primary,
            df_1h=df_1h,
            initial_equity=10000.0,
            strategy_cfg=s_cfg,
            risk_cfg=r_cfg,
        )
        results = backtester.run()
        results["cost_diagnostics"] = compute_cost_diagnostics(
            results.get("signals") or [],
            taker_fee_pct=r_cfg.taker_fee_pct,
            maker_fee_pct=r_cfg.maker_fee_pct,
            slippage_pct=r_cfg.slippage_pct,
        )
        results["entry_order_type"] = s_cfg.entry_order_type
        results["max_cost_r"] = r_cfg.max_cost_r
        return results
    except Exception as e:
        log.error("Backtest error: %s", e)
        return {"error": str(e)}


# --- Execution Endpoints Disabled in Phase 1 ---

def _raise_execution_disabled():
    raise HTTPException(
        status_code=403,
        detail="Trade execution is disabled in Phase 1 Signal-Only Mode (EXECUTION_ENABLED=false).",
    )


@app.post("/start")
def start_disabled():
    _raise_execution_disabled()


@app.post("/stop")
def stop_disabled():
    _raise_execution_disabled()


@app.post("/stop-all")
def stop_all_disabled():
    _raise_execution_disabled()


@app.post("/test-entry")
def test_entry_disabled():
    _raise_execution_disabled()


@app.get("/debug/last-decision")
def get_last_decision():
    """Return diagnostics from the latest SMC signal scan."""
    return signal_engine.last_diagnostic if signal_engine.last_diagnostic else {"status": "no_cycle_run_yet"}


@app.get("/events")
def get_events():
    """Return upcoming 7-day macro events and active window state (reads from DB when connected)."""
    if signal_engine.event_calendar is None:
        return {"enabled": False, "events_loaded": 0, "stale_calendar": True, "active_window": {"action": "NONE", "in_window": False}, "upcoming_7d": []}
    if isinstance(signal_engine.event_calendar.source, MongoEventSource):
        signal_engine.event_calendar.reload()
    return signal_engine.event_calendar.summary_state()


@app.post("/events")
def create_or_update_event(request: Request, payload: dict = Body(...)):
    """Create or update a macro event in MongoDB `events` collection (admin token required)."""
    _require_admin_token(request)
    if signal_engine.event_calendar is None or not isinstance(signal_engine.event_calendar.source, MongoEventSource):
        raise HTTPException(status_code=503, detail="Events database collection is not connected.")
    try:
        saved = signal_engine.event_calendar.source.upsert_event(payload)
        signal_engine.event_calendar.reload()
        return {"ok": True, "event": saved}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/events/{event_id}")
def delete_event(event_id: str, request: Request):
    """Delete a macro event from MongoDB `events` collection (admin token required)."""
    _require_admin_token(request)
    if signal_engine.event_calendar is None or not isinstance(signal_engine.event_calendar.source, MongoEventSource):
        raise HTTPException(status_code=503, detail="Events database collection is not connected.")
    deleted = signal_engine.event_calendar.source.delete_event(event_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found.")
    signal_engine.event_calendar.reload()
    return {"ok": True, "deleted": event_id}


@app.post("/pause")
def admin_pause(request: Request, payload: dict | None = Body(default=None)):
    """Set persistent manual pause in shared engine_state (admin token required)."""
    _require_admin_token(request)
    body = payload or {}
    by = str(body.get("by") or "admin").strip()
    note = body.get("note")
    updated = signal_engine.state_store.set_manual_pause(active=True, by=by, note=note)
    return {
        "ok": True,
        "state_source": signal_engine.state_store.state_source,
        "manual_pause": updated.get("manual_pause"),
        "pause_state": signal_engine.get_pause_state(),
    }


@app.post("/resume")
def admin_resume(request: Request, payload: dict | None = Body(default=None)):
    """Clear persistent manual pause in shared engine_state (admin token required)."""
    _require_admin_token(request)
    body = payload or {}
    by = str(body.get("by") or "admin").strip()
    note = body.get("note")
    updated = signal_engine.state_store.set_manual_pause(active=False, by=by, note=note)
    return {
        "ok": True,
        "state_source": signal_engine.state_store.state_source,
        "manual_pause": updated.get("manual_pause"),
        "pause_state": signal_engine.get_pause_state(),
    }


@app.get("/scan-log")
def get_scan_log(
    from_ts: int | None = Query(default=None, alias="from"),
    to_ts: int | None = Query(default=None, alias="to"),
    reason: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=2000),
):
    """Return closed 15m scan reject-reason log rows."""
    if signal_engine.scan_logger is None:
        return []
    return signal_engine.scan_logger.query(from_ts=from_ts, to_ts=to_ts, reason=reason, limit=limit)


@app.get("/scan-log/summary")
def get_scan_log_summary(
    from_ts: int | None = Query(default=None, alias="from"),
    to_ts: int | None = Query(default=None, alias="to"),
):
    """Return counts per reason_code per UTC day."""
    if signal_engine.scan_logger is None:
        return {"total_bars": 0, "totals": {}, "by_day": {}}
    return signal_engine.scan_logger.summary(from_ts=from_ts, to_ts=to_ts)


def _compute_ai_analysis():
    from app.ai_analyst import ai_analyst
    from app.indicators import rsi, adx, atr, ema
    from app.regime import detect_regime

    df_15m = price_feed.get_closed_candles("15m")
    if df_15m.empty:
        df_15m = client.get_candles(symbol=signal_engine.btc_symbol, resolution="15m", limit=50)

    price = price_feed.last_price
    if price is None and not df_15m.empty:
        price = float(df_15m["close"].iloc[-1])
    if price is None or price <= 0:
        raise RuntimeError("Live price feed unavailable; cannot run AI analysis.")

    rsi_val = float(rsi(df_15m["close"], 14).iloc[-1]) if len(df_15m) >= 15 else 50.0
    adx_val = float(adx(df_15m, 14).iloc[-1]) if len(df_15m) >= 15 else 25.0
    atr_val = float(atr(df_15m, 14).iloc[-1]) if len(df_15m) >= 15 else 0.0
    ema9 = float(ema(df_15m["close"], 9).iloc[-1]) if len(df_15m) >= 9 else price
    ema21 = float(ema(df_15m["close"], 21).iloc[-1]) if len(df_15m) >= 21 else price
    regime = detect_regime(df_15m).value if len(df_15m) >= 30 else "UNKNOWN"

    now_ts = int(time.time())
    ev_state = signal_engine.event_calendar.summary_state(now_ts=now_ts) if signal_engine.event_calendar else {}
    shock_state = (
        signal_engine.last_shock_status.to_dict()
        if signal_engine.last_shock_status is not None
        else {"active": False, "triggers": []}
    )

    return ai_analyst.analyze_market(
        symbol=signal_engine.btc_symbol,
        price=price,
        regime=regime,
        rsi=rsi_val,
        adx=adx_val,
        ema_fast=ema9,
        ema_slow=ema21,
        trend_1h="NEUTRAL",
        atr_val=atr_val,
        upcoming_events=ev_state.get("upcoming_7d", []),
        event_state=ev_state.get("active_window", {}),
        shock_state=shock_state,
    )


@app.get("/ai-analysis")
def get_ai_analysis():
    """Returns the latest Google Gemini market intelligence analysis."""
    from app.ai_analyst import ai_analyst
    if ai_analyst.latest_analysis:
        return {"success": True, "analysis": ai_analyst.latest_analysis}

    try:
        analysis = _compute_ai_analysis()
        return {"success": True, "analysis": analysis}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/ai-analysis/generate")
def generate_ai_analysis(send_notifications: bool = False):
    """Generates fresh Google Gemini market analysis."""
    from app.ai_analyst import ai_analyst
    try:
        analysis = _compute_ai_analysis()

        dispatch_result = None
        if send_notifications:
            dispatch_result = ai_analyst.dispatch_notifications(analysis)

        return {
            "success": True,
            "analysis": analysis,
            "dispatch": dispatch_result,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    _ws_clients.append(websocket)
    try:
        await websocket.send_json({
            "type": "init",
            "status": get_status(),
        })
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if websocket in _ws_clients:
            _ws_clients.remove(websocket)
    except Exception:
        if websocket in _ws_clients:
            _ws_clients.remove(websocket)
