-- Migration 001: Create scan_log table for closed-bar reject-reason telemetry (7-day retention)
CREATE TABLE IF NOT EXISTS scan_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bar_ts INTEGER NOT NULL UNIQUE,
    scanned_at_ts INTEGER NOT NULL,
    regime TEXT NOT NULL,
    htf_bias TEXT NOT NULL,
    session TEXT NOT NULL,
    price REAL,
    atr REAL,
    status TEXT NOT NULL,
    reason_codes TEXT NOT NULL,
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_scan_log_bar_ts ON scan_log(bar_ts DESC);
CREATE INDEX IF NOT EXISTS idx_scan_log_status ON scan_log(status);
