import { useMemo, useState } from 'react'
import Badge from './ui/Badge.jsx'
import Card from './ui/Card.jsx'
import { money } from '../utils/formatters.js'

function reasonTone(code) {
  if (!code) return 'muted'
  if (code === 'SIGNAL_CREATED') return 'long'
  if (code === 'EVENT_BLOCK' || code === 'VOLATILITY_SHOCK' || code.startsWith('PAUSED_') || code === 'STALE_FEED') return 'short'
  if (code === 'OUTSIDE_SESSION' || code === 'COOLDOWN' || code === 'REGIME_CHAOS') return 'warn'
  return 'neutral'
}

export default function WhyNoSignalPanel({ scanRows = [], summary = null }) {
  const [selectedReason, setSelectedReason] = useState('')
  const [selectedBar, setSelectedBar] = useState(null)

  const counts = useMemo(() => {
    if (summary?.totals && Object.keys(summary.totals).length > 0) {
      return Object.entries(summary.totals)
    }
    const map = {}
    for (const r of scanRows) {
      for (const c of r.reason_codes || []) {
        map[c] = (map[c] || 0) + 1
      }
    }
    return Object.entries(map).sort((a, b) => b[1] - a[1])
  }, [scanRows, summary])

  const filteredRows = useMemo(() => {
    if (!selectedReason) return scanRows
    return scanRows.filter((r) => (r.reason_codes || []).includes(selectedReason))
  }, [scanRows, selectedReason])

  return (
    <Card className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-3">
        <div className="min-w-0">
          <h2 className="text-[1rem] font-semibold text-[var(--text)]">Why no signal? (last 24h)</h2>
          <p className="text-[0.75rem] text-[var(--text-muted)] truncate">
            Closed 15m bar reject-reason audit log · click any bar for details
          </p>
        </div>
        <span className="font-mono tabular-nums text-[0.75rem] text-[var(--text-muted)] whitespace-nowrap shrink-0">
          {filteredRows.length} bar{filteredRows.length === 1 ? '' : 's'}
        </span>
      </div>

      {/* Reason counts & filter chips */}
      {counts.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          <button
            type="button"
            onClick={() => setSelectedReason('')}
            className={`min-h-[34px] max-[900px]:min-h-[40px] rounded-full px-2.5 text-[0.75rem] font-mono tabular-nums border cursor-pointer ${
              selectedReason === ''
                ? 'border-[var(--primary)] bg-[var(--primary)]/12 text-[var(--primary)] font-semibold'
                : 'border-[var(--border)] bg-[var(--surface-2)] text-[var(--text-muted)]'
            }`}
          >
            ALL ({scanRows.length})
          </button>
          {counts.map(([code, cnt]) => (
            <button
              key={code}
              type="button"
              onClick={() => setSelectedReason((prev) => (prev === code ? '' : code))}
              className={`min-h-[34px] max-[900px]:min-h-[40px] rounded-full px-2.5 text-[0.75rem] font-mono tabular-nums border cursor-pointer ${
                selectedReason === code
                  ? 'border-[var(--primary)] bg-[var(--primary)]/12 text-[var(--primary)] font-semibold'
                  : 'border-[var(--border)] bg-[var(--surface-2)] text-[var(--text-muted)]'
              }`}
            >
              {code} · {cnt}
            </button>
          ))}
        </div>
      )}

      {filteredRows.length === 0 ? (
        <div className="min-h-[96px] rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)]/60 px-4 py-3 flex items-center justify-center text-center text-[0.8125rem] text-[var(--text-muted)]">
          No closed 15m scan log entries recorded in the last 24 hours yet.
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-3 items-start">
          <div className="lg:col-span-2 space-y-1.5 max-h-[300px] overflow-y-auto pr-1">
            {filteredRows.map((row) => {
              const isSelected = selectedBar?.bar_ts === row.bar_ts
              return (
                <button
                  key={row.bar_ts}
                  type="button"
                  onClick={() => setSelectedBar(row)}
                  className={`w-full min-h-[40px] text-left rounded-[8px] border p-2.5 flex flex-wrap items-center justify-between gap-2 cursor-pointer transition-colors ${
                    isSelected
                      ? 'border-[var(--primary)] bg-[var(--primary)]/8'
                      : 'border-[var(--border)] bg-[var(--surface-2)]/50 hover:bg-[var(--surface-2)]'
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-2 min-w-0">
                    <span className="font-mono tabular-nums text-[0.75rem] text-[var(--text)] whitespace-nowrap">
                      {row.bar_iso || row.bar_ts}
                    </span>
                    <span className="font-mono text-[0.75rem] text-[var(--text-muted)] truncate">
                      {row.regime} · {row.htf_bias}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1 shrink-0">
                    {(row.reason_codes || []).map((c) => (
                      <Badge key={c} tone={reasonTone(c)} className="font-mono text-[0.6875rem]">
                        {c}
                      </Badge>
                    ))}
                  </div>
                </button>
              )
            })}
          </div>

          <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)]/70 p-3 space-y-2 text-[0.8125rem]">
            <div className="text-[0.75rem] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
              Bar details
            </div>
            {selectedBar ? (
              <div className="space-y-1.5 font-mono tabular-nums text-[0.75rem]">
                <div className="flex justify-between gap-2 min-w-0">
                  <span className="text-[var(--text-muted)] shrink-0">Bar UTC</span>
                  <span className="text-[var(--text)] truncate" title={selectedBar.bar_iso}>{selectedBar.bar_iso}</span>
                </div>
                <div className="flex justify-between gap-2 min-w-0">
                  <span className="text-[var(--text-muted)] shrink-0">Status</span>
                  <span className="text-[var(--text)] truncate">{selectedBar.status}</span>
                </div>
                <div className="flex justify-between gap-2 min-w-0">
                  <span className="text-[var(--text-muted)] shrink-0">Regime / Bias</span>
                  <span className="text-[var(--text)] truncate">{selectedBar.regime} / {selectedBar.htf_bias}</span>
                </div>
                <div className="flex justify-between gap-2 min-w-0">
                  <span className="text-[var(--text-muted)] shrink-0">Session</span>
                  <span className="text-[var(--text)] truncate" title={selectedBar.session}>{selectedBar.session}</span>
                </div>
                <div className="flex justify-between gap-2 min-w-0">
                  <span className="text-[var(--text-muted)] shrink-0">Price / ATR</span>
                  <span className="text-[var(--text)] whitespace-nowrap">
                    {selectedBar.price ? money(selectedBar.price) : '—'} / {selectedBar.atr ? `$${Number(selectedBar.atr).toFixed(1)}` : '—'}
                  </span>
                </div>
                <div className="pt-1 border-t border-[var(--border)]">
                  <div className="text-[var(--text-muted)] mb-1">Reasons</div>
                  <div className="flex flex-wrap gap-1">
                    {(selectedBar.reason_codes || []).map((c) => (
                      <Badge key={c} tone={reasonTone(c)}>{c}</Badge>
                    ))}
                  </div>
                </div>
                {selectedBar.details && Object.keys(selectedBar.details).length > 0 && (
                  <pre className="mt-2 p-2 rounded bg-[var(--surface)] border border-[var(--border)] text-[0.6875rem] overflow-x-auto text-[var(--text-muted)]">
                    {JSON.stringify(selectedBar.details, null, 2)}
                  </pre>
                )}
              </div>
            ) : (
              <p className="text-[0.75rem] text-[var(--text-muted)]">
                Select a 15m bar on the left to inspect regime, bias, ATR, session, and rejection reasons.
              </p>
            )}
          </div>
        </div>
      )}
    </Card>
  )
}
