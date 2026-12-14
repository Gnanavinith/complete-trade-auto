import { useMemo, useState } from 'react'
import Badge from './ui/Badge.jsx'
import Card from './ui/Card.jsx'
import EmptyState from './ui/EmptyState.jsx'
import { PanelSkeleton } from './ui/Skeleton.jsx'
import { fmtPct } from '../utils/formatters.js'

const DIM_LABELS = [
  { key: 'all', label: 'All' },
  { key: 'global', label: 'Global' },
  { key: 'setup_type', label: 'Setup' },
  { key: 'session', label: 'Session' },
  { key: 'regime', label: 'Regime' },
  { key: 'htf_bias', label: 'HTF Bias' },
  { key: 'setup_x_session', label: 'Setup × Session' },
  { key: 'setup_x_regime', label: 'Setup × Regime' },
]

export default function BucketStatsPanel({ bucketData, onRefresh, loading }) {
  const [dimFilter, setDimFilter] = useState('all')
  const [sortBy, setSortBy] = useState('n')

  const meta = bucketData?.meta || {}
  const minN = Number(meta.min_bucket_n ?? 30)

  const rows = useMemo(() => {
    const list = Object.values(bucketData?.buckets || {})
    const filtered = dimFilter === 'all' ? list : list.filter((b) => b.dimension === dimFilter)
    return filtered.slice().sort((a, b) => {
      if (sortBy === 'ev') return Number(b.ev_R || 0) - Number(a.ev_R || 0)
      if (sortBy === 'p_win') return Number(b.p_win || 0) - Number(a.p_win || 0)
      return Number(b.n || 0) - Number(a.n || 0)
    })
  }, [bucketData, dimFilter, sortBy])

  if (loading && rows.length === 0) return <PanelSkeleton />

  return (
    <Card className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] pb-3">
        <div className="min-w-0">
          <h2 className="text-[1.25rem] font-semibold text-[var(--text)]">
            Bayesian Bucket Posteriors &amp; Credible Intervals
          </h2>
          <p className="text-[0.75rem] font-mono text-[var(--text-muted)] mt-0.5 tabular-nums truncate">
            Prior Beta({meta.prior_alpha ?? 2}, {meta.prior_beta ?? 3}) · Shrink M={meta.shrinkage_strength ?? 10} · Payoff M_r={meta.payoff_shrinkage_strength ?? 5} · Threshold n ≥ {minN}
          </p>
        </div>
        <button
          type="button"
          onClick={onRefresh}
          disabled={loading}
          className="min-h-[40px] rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] text-[var(--text)] text-[0.75rem] font-medium px-3.5 py-2 hover:bg-[var(--border)]/50 disabled:opacity-50 shrink-0 cursor-pointer"
        >
          {loading ? 'Refreshing…' : 'Refresh Stats'}
        </button>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-1.5">
          {DIM_LABELS.map((d) => (
            <button
              key={d.key}
              type="button"
              onClick={() => setDimFilter(d.key)}
              className={`min-h-[44px] rounded-[8px] text-[0.75rem] font-medium px-3 py-2 border cursor-pointer transition-colors ${
                dimFilter === d.key
                  ? 'bg-[var(--primary)] text-[var(--primary-fg)] border-[var(--primary)]'
                  : 'bg-[var(--surface-2)] text-[var(--text-muted)] border-[var(--border)] hover:text-[var(--text)]'
              }`}
            >
              {d.label}
            </button>
          ))}
        </div>

        <label className="flex items-center gap-2 text-[0.75rem] font-medium text-[var(--text-muted)]">
          <span>Sort</span>
          <select
            aria-label="Sort Bayesian buckets"
            value={sortBy}
            onChange={(e) => setSortBy(e.target.value)}
            className="min-h-[44px] rounded-[8px] bg-[var(--surface)] border border-[var(--border)] text-[var(--text)] text-[0.875rem] px-3 py-1.5 cursor-pointer"
          >
            <option value="n">Sample size (n)</option>
            <option value="ev">Highest EV_R</option>
            <option value="p_win">Highest P(win)</option>
          </select>
        </label>
      </div>

      {rows.length === 0 ? (
        <EmptyState
          title="No Bayesian bucket statistics loaded"
          description="Populate Server/data/bucket_stats.json or close live signals to generate hierarchical posteriors."
        />
      ) : (
        <>
          {/* Mobile stacked bucket cards */}
          <div className="md:hidden space-y-2.5">
            {rows.map((b) => {
              const isSmall = Number(b.n || 0) < minN
              const loPct = Math.max(0, Math.min(100, Number(b.p_low || 0) * 100))
              const hiPct = Math.max(loPct, Math.min(100, Number(b.p_high || 0) * 100))
              const meanPct = Math.max(0, Math.min(100, Number(b.p_win || 0) * 100))
              return (
                <div key={b.key} className="rounded-[12px] border border-[var(--border)] bg-[var(--surface-2)]/60 p-3.5 space-y-2.5">
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="font-medium text-[0.875rem] text-[var(--text)]">{b.label}</div>
                      <div className="text-[0.75rem] text-[var(--text-muted)] font-mono">
                        n={b.n} ({b.wins}W / {b.losses}L / {b.be}BE)
                      </div>
                    </div>
                    <Badge tone={isSmall ? 'warn' : 'long'}>
                      {isSmall ? 'insufficient data' : 'OK'}
                    </Badge>
                  </div>

                  <div className="space-y-1 font-mono text-[0.75rem] tabular-nums">
                    <div className="flex justify-between">
                      <span>P(win): <b>{fmtPct(meanPct)}</b></span>
                      <span className="text-[var(--text-muted)]">CI [{loPct.toFixed(1)}%, {hiPct.toFixed(1)}%]</span>
                    </div>
                    <div className="w-full h-1.5 rounded-full bg-[var(--border)] relative">
                      <div
                        className="absolute top-0 bottom-0 rounded-full bg-[var(--primary)]/35"
                        style={{ left: `${loPct}%`, width: `${Math.max(2, hiPct - loPct)}%` }}
                      />
                      <div
                        className="absolute -top-0.5 -bottom-0.5 w-1 rounded-full bg-[var(--primary)]"
                        style={{ left: `${meanPct}%` }}
                      />
                    </div>
                  </div>

                  <div className="grid grid-cols-3 gap-2 font-mono text-[0.75rem] tabular-nums pt-1 border-t border-[var(--border)]">
                    <div>
                      <span className="text-[var(--text-muted)]">EV: </span>
                      <b className={Number(b.ev_R) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}>
                        {Number(b.ev_R) >= 0 ? '+' : ''}{Number(b.ev_R || 0).toFixed(3)}R
                      </b>
                    </div>
                    <div>
                      <span className="text-[var(--text-muted)]">EV low: </span>
                      <span>{Number(b.ev_low_R) >= 0 ? '+' : ''}{Number(b.ev_low_R || 0).toFixed(3)}R</span>
                    </div>
                    <div className="text-right text-[var(--text-muted)]">
                      {Number(b.avg_win_R || 0).toFixed(1)}/{Number(b.avg_loss_R || 0).toFixed(1)}R
                    </div>
                  </div>
                </div>
              )
            })}
          </div>

          {/* Desktop table */}
          <div className="hidden md:block overflow-x-auto max-h-[540px] overflow-y-auto rounded-[12px] border border-[var(--border)] font-mono text-[0.8125rem] tabular-nums">
            <table className="w-full text-left min-w-[920px] border-collapse">
              <thead className="bg-[var(--surface-2)] border-b border-[var(--border)] text-[0.75rem] text-[var(--text-muted)] sticky top-0 z-10">
                <tr>
                  <th className="p-3 font-medium">Bucket</th>
                  <th className="p-3 font-medium text-right">n</th>
                  <th className="p-3 font-medium text-center">W / L / BE</th>
                  <th className="p-3 font-medium text-right">Raw WR</th>
                  <th className="p-3 font-medium">Posterior P(win) &amp; 90% CI</th>
                  <th className="p-3 font-medium text-right">AvgW / AvgL</th>
                  <th className="p-3 font-medium text-right">EV_R</th>
                  <th className="p-3 font-medium text-right">ev_low_R</th>
                  <th className="p-3 font-medium">Evidence</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {rows.map((b) => {
                  const isSmall = Number(b.n || 0) < minN
                  const loPct = Math.max(0, Math.min(100, Number(b.p_low || 0) * 100))
                  const hiPct = Math.max(loPct, Math.min(100, Number(b.p_high || 0) * 100))
                  const meanPct = Math.max(0, Math.min(100, Number(b.p_win || 0) * 100))
                  return (
                    <tr key={b.key} className="hover:bg-[var(--surface-2)]/70">
                      <td className="p-3 max-w-[220px]">
                        <div className="font-sans font-medium text-[var(--text)] truncate" title={b.label}>{b.label}</div>
                        <div className="text-[0.75rem] text-[var(--text-muted)] truncate">{b.dimension}</div>
                      </td>
                      <td className="p-3 text-right font-semibold">{b.n}</td>
                      <td className="p-3 text-center text-[var(--text-muted)]">{b.wins}/{b.losses}/{b.be}</td>
                      <td className="p-3 text-right">
                        {fmtPct(Number(b.raw_win_rate || 0) * 100)}
                      </td>
                      <td className="p-3 min-w-[220px]">
                        <div className="flex items-center justify-between text-[0.75rem] mb-1">
                          <b>{fmtPct(meanPct)}</b>
                          <span className="text-[var(--text-muted)]">[{loPct.toFixed(1)}%, {hiPct.toFixed(1)}%]</span>
                        </div>
                        <div className="w-full h-1.5 rounded-full bg-[var(--border)] relative">
                          <div
                            className="absolute top-0 bottom-0 rounded-full bg-[var(--primary)]/35"
                            style={{ left: `${loPct}%`, width: `${Math.max(2, hiPct - loPct)}%` }}
                          />
                          <div
                            className="absolute -top-0.5 -bottom-0.5 w-1 rounded-full bg-[var(--primary)]"
                            style={{ left: `${meanPct}%` }}
                          />
                        </div>
                      </td>
                      <td className="p-3 text-right text-[var(--text-muted)]">
                        {Number(b.avg_win_R || 0).toFixed(2)}R / {Number(b.avg_loss_R || 0).toFixed(2)}R
                      </td>
                      <td className={`p-3 text-right font-semibold ${Number(b.ev_R) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                        {Number(b.ev_R) >= 0 ? '+' : ''}{Number(b.ev_R || 0).toFixed(3)}R
                      </td>
                      <td className={`p-3 text-right ${Number(b.ev_low_R) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                        {Number(b.ev_low_R) >= 0 ? '+' : ''}{Number(b.ev_low_R || 0).toFixed(3)}R
                      </td>
                      <td className="p-3">
                        <Badge tone={isSmall ? 'warn' : 'long'}>
                          {isSmall ? 'insufficient data' : 'OK'}
                        </Badge>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
    </Card>
  )
}
