import { useState } from 'react'
import Card from './ui/Card.jsx'
import { IndicatorValue } from './ui/Tooltip.jsx'
import { money } from '../utils/formatters.js'

export default function RulesFiltersCard({ cfg, diag, smcDiag, feed }) {
  const [open, setOpen] = useState(false)

  const rows = [
    { label: 'HTF Bias (4H / 1H)', val: smcDiag?.htf_bias ?? 'SCANNING' },
    { label: 'Regime Filter', val: diag?.regime || 'SCANNING' },
    {
      label: 'Feed & Latency',
      val: feed
        ? `${feed.feed_status || 'LIVE'} (${feed.feed_source || 'ws'}) · Age ${feed.feed_age_sec !== null && feed.feed_age_sec !== undefined ? `${Number(feed.feed_age_sec).toFixed(1)}s` : '—'} · Avg ${feed.latency_avg_ms !== null && feed.latency_avg_ms !== undefined ? `${Math.round(feed.latency_avg_ms)}ms` : '—'} / p95 ${feed.latency_p95_ms !== null && feed.latency_p95_ms !== undefined ? `${Math.round(feed.latency_p95_ms)}ms` : '—'}`
        : 'Initializing',
    },
    {
      label: 'Bid / Ask / Mark',
      val: feed
        ? `${feed.bid ? money(feed.bid) : '—'} / ${feed.ask ? money(feed.ask) : '—'} / ${feed.mark_price ? money(feed.mark_price) : '—'}`
        : '—',
    },
    {
      label: 'Entry Mode',
      val: cfg?.smc?.entry_order_type === 'limit'
        ? `Limit Mid (${cfg?.smc?.limit_fill_ticks ?? 1} tick)`
        : 'Market Retest',
    },
    { label: 'Sessions (UTC)', val: 'London 07:00–10:00 · NY 12:30–16:00' },
    { label: 'News Blackout Guard', val: cfg?.smc?.news_filter === false ? 'Disabled' : 'Active (NFP / CPI ±45m)' },
    {
      label: 'Targets & Expiry',
      val: `1:${cfg?.smc?.min_rr_ratio ?? 2} TP1 (${Number((cfg?.smc?.tp1_fraction ?? 0.5) * 100).toFixed(0)}%) · ${cfg?.smc?.expiry_bars ?? 48} bars`,
    },
    {
      label: 'Fee Schedule (Delta)',
      val: `Maker ${((cfg?.smc?.maker_fee_pct ?? 0.0002) * 100).toFixed(2)}% · Taker ${((cfg?.smc?.taker_fee_pct ?? 0.0005) * 100).toFixed(2)}%`,
    },
    { label: 'Cost Cap (MAX_COST_R)', val: cfg?.smc?.max_cost_r > 0 ? `${cfg.smc.max_cost_r}R` : 'Off' },
  ]

  return (
    <Card padding="p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h2 className="text-[1rem] font-semibold text-[var(--text)]">Rules &amp; filters</h2>
          <p className="text-[0.75rem] text-[var(--text-muted)] truncate">
            {cfg?.signal?.timeframe || '15m'} SMC rules, session/news guards, and live ADX/ATR telemetry
          </p>
        </div>
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          className="min-h-[40px] inline-flex items-center font-mono text-[0.75rem] text-[var(--text-muted)] hover:text-[var(--text)] border border-[var(--border)] rounded-[8px] px-3 py-1.5 bg-[var(--surface-2)] shrink-0 cursor-pointer"
        >
          {open ? 'Hide' : 'Expand'}
        </button>
      </div>

      {open && (
        <div className="mt-4 pt-4 border-t border-[var(--border)] space-y-3">
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3 flex items-center justify-between">
              <span className="text-[0.75rem] text-[var(--text-muted)]">ADX (14)</span>
              <IndicatorValue
                label="ADX"
                value={diag?.adx}
                unavailableReason={diag?.indicator_unavailable_reason}
              />
            </div>
            <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3 flex items-center justify-between">
              <span className="text-[0.75rem] text-[var(--text-muted)]">ATR (14)</span>
              <IndicatorValue
                label="ATR"
                value={diag?.atr}
                unavailableReason={diag?.indicator_unavailable_reason}
              />
            </div>
            <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3 flex items-center justify-between">
              <span className="text-[0.75rem] text-[var(--text-muted)]">RSI (14)</span>
              <IndicatorValue
                label="RSI"
                value={diag?.rsi}
                unavailableReason={diag?.indicator_unavailable_reason}
              />
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 text-[0.875rem]">
            {rows.map((r) => (
              <div
                key={r.label}
                className="flex items-center justify-between gap-2 min-w-0 rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)]/60 px-3 py-2"
              >
                <span className="text-[var(--text-muted)] text-[0.75rem] shrink-0">{r.label}</span>
                <span className="font-mono tabular-nums text-[0.75rem] font-medium text-[var(--text)] text-right truncate" title={r.val}>
                  {r.val}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
    </Card>
  )
}

