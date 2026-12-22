"""
Central configuration for BTC-only Signal-Only SMC Trading System on Delta Exchange India.
Phase 1: Signal-Only Mode (EXECUTION_ENABLED=false by default).
All values are overridable via environment variables.
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
import socket

# auto-load .env next to Server/ or parent
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env")
except Exception:
    pass


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _b(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).lower() in ("1", "true", "yes")


def _normalize_engine_role(raw: str) -> str:
    val = (raw or "primary").strip().lower()
    if val in ("primary", "standby", "dev"):
        return val
    return "primary"


def _env_first(*names: str, default: str = "") -> str:
    for n in names:
        v = os.getenv(n)
        if v not in (None, ""):
            return v
    return default


@dataclass
class DeltaConfig:
    env: str = os.getenv("DELTA_ENV", "production").lower()  # "testnet" or "production"
    api_key: str = _env_first("DELTA_API_KEY", "API_KEY", default="")
    api_secret: str = _env_first("DELTA_API_SECRET", "API_SECRET", default="")
    live_trading: bool = _b("LIVE_TRADING", False)

    # Base URLs per Delta Exchange India rules
    # Production: https://api.india.delta.exchange
    # Testnet: https://cdn-ind.testnet.deltaex.org
    base_url: str = field(init=False)
    ws_url: str = field(init=False)
    ws_heartbeat_timeout_sec: float = _f("WS_HEARTBEAT_TIMEOUT_SEC", 35.0)
    ws_rest_fallback_sec: float = _f("WS_REST_FALLBACK_SEC", 10.0)
    feed_stale_sec: float = _f("FEED_STALE_SEC", 5.0)

    def __post_init__(self):
        env_lower = self.env.strip().lower()
        if env_lower == "production":
            self.base_url = os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange")
            self.ws_url = os.getenv("DELTA_WS_URL", "wss://public-socket.india.delta.exchange")
        else:
            self.base_url = os.getenv("DELTA_BASE_URL", "https://cdn-ind.testnet.deltaex.org")
            self.ws_url = os.getenv("DELTA_WS_URL", "wss://socket-ind.testnet.deltaex.org")


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = _f("RISK_PER_TRADE_PCT", 0.5) / 100  # 0.5% equity risk per signal
    max_leverage: int = _i("MAX_LEVERAGE", 10)
    daily_loss_cap_pct: float = _f("DAILY_LOSS_CAP_PCT", 3.0) / 100
    max_drawdown_pct: float = _f("MAX_DRAWDOWN_PCT", 10.0) / 100
    cooldown_bars: int = _i("COOLDOWN_BARS", 0)
    max_slippage_pct: float = _f("MAX_SLIPPAGE_PCT", 0.2) / 100
    min_rr_ratio: float = _f("MIN_RR_RATIO", 2.0)  # Minimum 1:2 risk-reward
    preferred_rr_ratio: float = _f("PREFERRED_RR_RATIO", 3.0)  # Preferred 1:3 risk-reward
    tp1_fraction: float = _f("TP1_FRACTION", 0.5)  # Fraction closed at TP1 (0.5 = 50% partial; 0.0 = move SL to BE only)
    # Verified from Delta Exchange India public API (/v2/products BTCUSD):
    # maker_commission_rate=0.0002 (0.02%/side), taker_commission_rate=0.0005 (0.05%/side), tick_size=0.5 USD.
    # Note: Delta India levies 18% GST on trading fees; VIP tier discounts cannot be verified without auth keys.
    taker_fee_pct: float = _f("TAKER_FEE_PCT", 0.0005)
    maker_fee_pct: float = _f("MAKER_FEE_PCT", 0.0002)
    slippage_pct: float = _f("SLIPPAGE_PCT", 0.0002)
    max_cost_r: float = _f("MAX_COST_R", 0.0)  # 0.0 = disabled; e.g. 0.15 caps round-trip cost <= 15% of 1R
    min_stop_pct: float = _f("MIN_STOP_PCT", 0.0)  # 0.0 = disabled
    min_stop_atr: float = _f("MIN_STOP_ATR", 0.0)  # 0.0 = disabled


@dataclass
class StrategyConfig:
    timeframe: str = os.getenv("SIGNAL_TIMEFRAME", "15m")
    symbol: str = os.getenv("TRADING_SYMBOL", "BTCUSD")
    smc_swing_left: int = _i("SMC_SWING_LEFT", 2)
    smc_swing_right: int = _i("SMC_SWING_RIGHT", 2)
    smc_sweep_lookback: int = _i("SMC_SWEEP_LOOKBACK", 12)
    smc_equal_tol_pct: float = _f("SMC_EQUAL_TOL_PCT", 0.15) / 100
    smc_stop_buffer_atr: float = _f("SMC_STOP_BUFFER_ATR", 0.15)
    entry_order_type: str = os.getenv("ENTRY_ORDER_TYPE", "market").strip().lower()  # "market" or "limit"
    tick_size: float = _f("TICK_SIZE", 0.5)  # BTCUSD tick size verified from Delta India /v2/products
    limit_fill_ticks: int = _i("LIMIT_FILL_TICKS", 1)  # Require price to trade through limit by >= N ticks to fill
    smc_ema_filter: bool = _b("SMC_EMA_FILTER", True)
    smc_session_filter: bool = _b("SMC_SESSION_FILTER", True)
    london_start_utc: str = os.getenv("LONDON_SESSION_START_UTC", "07:00")
    london_end_utc: str = os.getenv("LONDON_SESSION_END_UTC", "10:00")
    ny_start_utc: str = os.getenv("NY_SESSION_START_UTC", "12:30")
    ny_end_utc: str = os.getenv("NY_SESSION_END_UTC", "16:00")
    smc_news_filter: bool = _b("SMC_NEWS_FILTER", True)
    news_blackout_windows: str = os.getenv("NEWS_BLACKOUT_WINDOWS", "")
    news_blackout_minutes: int = _i("NEWS_BLACKOUT_MINUTES", 45)
    smc_allowed_setups: str = os.getenv("SMC_ALLOWED_SETUPS", "")
    smc_allowed_sessions: str = os.getenv("SMC_ALLOWED_SESSIONS", "")
    smc_allowed_regimes: str = os.getenv("SMC_ALLOWED_REGIMES", "")
    smc_blocked_hours_utc: str = os.getenv("SMC_BLOCKED_HOURS_UTC", "")
    signal_cooldown_bars: int = _i("SIGNAL_COOLDOWN_BARS", 0)  # 0 = Phase 1 post-signal cooldown disabled
    signal_expiry_bars: int = _i("SIGNAL_EXPIRY_BARS", 48)  # 48 x 15m = 12 hours max pending entry age
    min_distance_to_zone_atr: float = _f("MIN_DISTANCE_TO_ZONE_ATR", 0.25)  # Min distance from entry on approach side
    chase_protection_enabled: bool = _b("CHASE_PROTECTION_ENABLED", False)  # Optional chase protection
    chase_protection_r: float = _f("CHASE_PROTECTION_R", 0.5)  # Cancel pending plan if price moves > 0.5R beyond entry without fill


@dataclass
class TelegramConfig:
    bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    subscribers_file: str = os.getenv(
        "TELEGRAM_SUBSCRIBERS_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "telegram_subscribers.json"),
    )


@dataclass
class StatsConfig:
    beta_prior_alpha: float = _f("STATS_BETA_PRIOR_ALPHA", 2.0)
    beta_prior_beta: float = _f("STATS_BETA_PRIOR_BETA", 3.0)
    shrinkage_strength: float = _f("STATS_SHRINKAGE_STRENGTH", 10.0)
    payoff_shrinkage_strength: float = _f("STATS_PAYOFF_SHRINKAGE_STRENGTH", 5.0)
    min_bucket_n: int = _i("STATS_MIN_BUCKET_N", 30)
    be_tolerance_r: float = _f("STATS_BE_TOLERANCE_R", 0.02)
    bucket_stats_file: str = os.getenv(
        "BUCKET_STATS_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "bucket_stats.json"),
    )


@dataclass
class EventTypeRule:
    minutes_before: int
    minutes_after: int
    action: str  # "BLOCK" | "REDUCE" | "WARN"


def _parse_event_rule(env_name: str, default_before: int, default_after: int, default_action: str) -> EventTypeRule:
    raw = os.getenv(env_name, "").strip()
    if raw:
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) == 3:
            try:
                return EventTypeRule(int(parts[0]), int(parts[1]), parts[2].upper())
            except Exception:
                pass
    return EventTypeRule(default_before, default_after, default_action.upper())


@dataclass
class EventConfig:
    enabled: bool = _b("EVENT_RISK_ENABLED", True)
    events_file: str = os.getenv(
        "EVENTS_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "events.json"),
    )
    stale_warning_days: int = _i("EVENT_STALE_WARNING_DAYS", 14)
    daily_brief_utc: str = os.getenv("EVENT_DAILY_BRIEF_UTC", "06:30").strip()
    reminder_minutes: tuple[int, ...] = tuple(
        int(x.strip())
        for x in os.getenv("EVENT_REMINDER_MINUTES", "60,15").split(",")
        if x.strip().isdigit()
    ) or (60, 15)
    nfp_fallback_enabled: bool = _b("EVENT_NFP_FALLBACK_ENABLED", True)
    rules: dict[str, EventTypeRule] = field(default_factory=lambda: {
        "FOMC": _parse_event_rule("EVENT_RULE_FOMC", 60, 120, "BLOCK"),
        "CPI": _parse_event_rule("EVENT_RULE_CPI", 30, 60, "BLOCK"),
        "NFP": _parse_event_rule("EVENT_RULE_NFP", 30, 60, "BLOCK"),
        "PCE": _parse_event_rule("EVENT_RULE_PCE", 15, 30, "WARN"),
        "OTHER": _parse_event_rule("EVENT_RULE_OTHER", 15, 30, "WARN"),
    })


@dataclass
class ShockConfig:
    enabled: bool = _b("SHOCK_GUARD_ENABLED", True)
    range_atr_mult: float = _f("SHOCK_RANGE_ATR", 3.0)
    move_pct: float = _f("SHOCK_PCT", 2.0)
    move_lookback_bars: int = _i("SHOCK_LOOKBACK_BARS", 4)
    oi_pct: float = _f("SHOCK_OI_PCT", 5.0)
    oi_window_sec: int = _i("SHOCK_OI_WINDOW_SEC", 3600)
    funding_pct: float = _f("SHOCK_FUNDING", 0.05)  # Delta funding_rate is in % units (0.05 = 0.05%)
    cooldown_bars: int = _i("SHOCK_COOLDOWN_BARS", 8)


@dataclass
class ScanLogConfig:
    enabled: bool = _b("SCAN_LOG_ENABLED", True)
    retention_days: int = _i("SCAN_LOG_RETENTION_DAYS", 7)
    db_path: str = os.getenv(
        "SCAN_LOG_DB_PATH",
        str(Path(__file__).resolve().parent.parent / "data" / "scan_log.db"),
    )


@dataclass
class AppConfig:
    delta: DeltaConfig = field(default_factory=DeltaConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    stats: StatsConfig = field(default_factory=StatsConfig)
    events: EventConfig = field(default_factory=EventConfig)
    shock: ShockConfig = field(default_factory=ShockConfig)
    scan_log: ScanLogConfig = field(default_factory=ScanLogConfig)
    manual_pause: bool = _b("MANUAL_PAUSE", False)
    engine_instance_name: str = os.getenv("ENGINE_INSTANCE_NAME", "").strip() or f"{socket.gethostname()}-{os.getpid()}"
    engine_role: str = _normalize_engine_role(os.getenv("ENGINE_ROLE", "primary"))
    lock_ttl_seconds: int = _i("LOCK_TTL_SECONDS", 30)
    dev_telegram_enabled: bool = _b("DEV_TELEGRAM_ENABLED", False)
    admin_token: str = os.getenv("ADMIN_TOKEN", "").strip()
    api_port: int = int(_env_first("PYTHON_ENGINE_PORT", "PORT", default="8000"))
    cors_origins: str = os.getenv("CORS_ORIGINS", "").strip()
    cors_allow_all: bool = _b("CORS_ALLOW_ALL", True)
    execution_enabled: bool = _b("EXECUTION_ENABLED", False)  # Hard-block all orders in Phase 1
    show_delta_balance: bool = _b("SHOW_DELTA_BALANCE", False)  # Set true only on Indian IP
    manual_amount: float = _f("MANUAL_AMOUNT", _f("REFERENCE_BALANCE_INR", 1000.0))
    manual_amount_currency: str = os.getenv("MANUAL_AMOUNT_CURRENCY", "INR").strip().upper()
    reference_balance_usd: float = _f("REFERENCE_BALANCE_USD", 0.0)
    reference_balance_inr: float = _f("REFERENCE_BALANCE_INR", 0.0)
    paper_mode: bool = _b("PAPER_MODE", True)
    mongodb_uri: str = os.getenv("MONGODB_URI", "mongodb://localhost:27017")
    mongodb_db_name: str = os.getenv("MONGODB_DB_NAME", "complete_trade_auto")
    mongodb_signals_collection: str = os.getenv("MONGODB_SIGNALS_COLLECTION", "signals")
    mongodb_trades_collection: str = os.getenv("MONGODB_TRADES_COLLECTION", "trades")
    mongodb_equity_collection: str = os.getenv("MONGODB_EQUITY_COLLECTION", "equity_logs")
    mongodb_subscribers_collection: str = os.getenv("MONGODB_SUBSCRIBERS_COLLECTION", "btc_telegram_subscribers")
    mongodb_scan_log_collection: str = os.getenv("MONGODB_SCAN_LOG_COLLECTION", "scan_log")
    mongodb_engine_state_collection: str = os.getenv("MONGODB_ENGINE_STATE_COLLECTION", "engine_state")
    mongodb_engine_lock_collection: str = os.getenv("MONGODB_ENGINE_LOCK_COLLECTION", "engine_lock")
    mongodb_events_collection: str = os.getenv("MONGODB_EVENTS_COLLECTION", "events")
    signals_log_file: str = os.getenv(
        "SIGNALS_LOG_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "signals.json"),
    )

    @property
    def is_dev(self) -> bool:
        return self.engine_role == "dev"

    def collection_name(self, base_name: str) -> str:
        name = (base_name or "").strip()
        if not name:
            return name
        if self.is_dev and not name.startswith("dev_"):
            return f"dev_{name}"
        return name


config = AppConfig()
