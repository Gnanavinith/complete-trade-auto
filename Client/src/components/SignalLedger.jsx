import { useEffect, useMemo, useState } from 'react'
import Badge from './ui/Badge.jsx'
import Card from './ui/Card.jsx'
import EmptyState from './ui/EmptyState.jsx'
import StatusPill from './ui/StatusPill.jsx'
import FilterBar from './FilterBar.jsx'
import Select from './Select.jsx'
import { PanelSkeleton } from './ui/Skeleton.jsx'
import { directionMeta, downloadCSV, fmtR, fmtTimeUTC, money } from '../utils/formatters.js'

const ROW_HEIGHT = 48
const VIEWPORT_H = 440

function SignalDetailDrawer({ signal, onClose }) {
  useEffect(() => {
    if (!signal) return undefined
    const onKey = (e) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [signal, onClose])

  if (!signal) return null
  const dir = directionMeta(signal.direction)

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/40"
      onClick={onClose}
      role="presentation"
    >
      <aside
        role="dialog"
        aria-modal="true"
        aria-label="Signal details"
        className="w-full max-w-md bg-[var(--surface)] border-l border-[var(--border)] h-full overflow-y-auto p-5 space-y-4 shadow-[var(--shadow-md)]"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] pb-3">
          <div>
            <div className="text-[0.75rem] text-[var(--text-muted)] font-mono">{signal.id}</div>
            <h3 className="text-[1.25rem] font-semibold text-[var(--text)] mt-0.5">
              {signal.setup_type || 'SMC Signal'}
            </h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close detail drawer"
            className="min-w-[44px] min-h-[44px] rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] text-[var(--text)] text-xs font-medium cursor-pointer"
          >
            Close
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Badge tone={dir.tone}>{dir.label}</Badge>
          <StatusPill status={signal.status} />
          <Badge tone="neutral">{signal.session || 'UTC'}</Badge>
          {signal.regime && <Badge tone="neutral">{signal.regime}</Badge>}
        </div>

        <div className="grid grid-cols-2 gap-2.5 font-mono text-[0.875rem] tabular-nums">
          <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3">
            <div className="text-[0.75rem] text-[var(--text-muted)]">Entry</div>
            <div className="font-semibold mt-0.5">{money(signal.entry_price)}</div>
          </div>
          <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3">
            <div className="text-[0.75rem] text-[var(--text-muted)]">Stop Loss</div>
            <div className="font-semibold text-[var(--short-text)] mt-0.5">{money(signal.stop_loss)}</div>
          </div>
          <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3">
            <div className="text-[0.75rem] text-[var(--text-muted)]">TP1 (1:{signal.rr_ratio})</div>
            <div className="font-semibold text-[var(--long-text)] mt-0.5">{money(signal.tp1)}</div>
          </div>
          <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3">
            <div className="text-[0.75rem] text-[var(--text-muted)]">TP2 (1:{signal.rr_tp2 ?? signal.rr_ratio})</div>
            <div className="font-semibold text-[var(--long-text)] mt-0.5">{money(signal.tp2)}</div>
          </div>
        </div>

        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3 space-y-2 text-[0.875rem]">
          <div className="flex justify-between">
            <span className="text-[var(--text-muted)]">Realized Outcome</span>
            <span className={`font-mono font-semibold tabular-nums ${
              Number(signal.realized_r ?? 0) > 0 ? 'text-[var(--long-text)]' : Number(signal.realized_r ?? 0) < 0 ? 'text-[var(--short-text)]' : 'text-[var(--text-muted)]'
            }`}>
              {signal.realized_r !== null && signal.realized_r !== undefined
                ? `${Number(signal.realized_r) >= 0 ? '✓ ' : '✕ '}${fmtR(signal.realized_r)}`
                : 'Open / No fill'}
            </span>
          </div>
          <div className="flex justify-between">
            <span className="text-[var(--text-muted)]">Entry Zone</span>
            <span className="font-mono text-xs tabular-nums">
              {Array.isArray(signal.entry_zone)
                ? `${money(signal.entry_zone[0])} – ${money(signal.entry_zone[1])}`
                : '—'}
            </span>
          </div>
          <div className="flex justify-between">
            <span className="text-[var(--text-muted)]">Created (UTC)</span>
            <span className="font-mono text-xs tabular-nums">{fmtTimeUTC(signal.created_iso || signal.created_ts)}</span>
          </div>
          {signal.closed_ts && (
            <div className="flex justify-between">
              <span className="text-[var(--text-muted)]">Closed (UTC)</span>
              <span className="font-mono text-xs tabular-nums">{fmtTimeUTC(signal.closed_ts)}</span>
            </div>
          )}
        </div>

        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3 space-y-1">
          <div className="text-[0.75rem] font-medium text-[var(--text-muted)]">Rule Trigger Reason</div>
          <div className="text-[0.875rem] text-[var(--text)] leading-relaxed">{signal.reason || '—'}</div>
        </div>
      </aside>
    </div>
  )
}

export default function SignalLedger({ signals = [], loading = false, onLoadMore, hasMore = false }) {
  const [statusFilter, setStatusFilter] = useState('all')
  const [setupFilter, setSetupFilter] = useState('all')
  const [sessionFilter, setSessionFilter] = useState('all')
  const [sortBy, setSortBy] = useState('latest')
  const [selectedSignal, setSelectedSignal] = useState(null)
  const [scrollTop, setScrollTop] = useState(0)

  const statuses = useMemo(() => [...new Set(signals.map((s) => s.status).filter(Boolean))], [signals])
  const setups = useMemo(() => [...new Set(signals.map((s) => s.setup_type).filter(Boolean))], [signals])
  const sessions = useMemo(() => [...new Set(signals.map((s) => s.session).filter(Boolean))], [signals])

  const rows = useMemo(() => {
    let list = signals.map((s, i) => ({ ...s, _i: i }))
    if (statusFilter !== 'all') list = list.filter((s) => s.status === statusFilter)
    if (setupFilter !== 'all') list = list.filter((s) => s.setup_type === setupFilter)
    if (sessionFilter !== 'all') list = list.filter((s) => s.session === sessionFilter)

    if (sortBy === 'oldest') list.sort((a, b) => (a.created_ts || 0) - (b.created_ts || 0))
    else if (sortBy === 'best_r') list.sort((a, b) => (b.realized_r ?? -999) - (a.realized_r ?? -999))
    else if (sortBy === 'worst_r') list.sort((a, b) => (a.realized_r ?? 999) - (b.realized_r ?? 999))
    else list.sort((a, b) => (b.created_ts || 0) - (a.created_ts || 0))
    return list
  }, [signals, statusFilter, setupFilter, sessionFilter, sortBy])

  // Virtualize desktop table body when rows exceed 100
  const useVirtual = rows.length > 100
  const visibleCount = Math.ceil(VIEWPORT_H / ROW_HEIGHT) + 6
  const startIdx = useVirtual ? Math.max(0, Math.floor(scrollTop / ROW_HEIGHT) - 3) : 0
  const endIdx = useVirtual ? Math.min(rows.length, startIdx + visibleCount) : rows.length
  const visibleRows = useVirtual ? rows.slice(startIdx, endIdx) : rows
  const padTop = useVirtual ? startIdx * ROW_HEIGHT : 0
  const padBottom = useVirtual ? Math.max(0, (rows.length - endIdx) * ROW_HEIGHT) : 0

  if (loading) return <PanelSkeleton />

  const clearFilters = () => {
    setStatusFilter('all')
    setSetupFilter('all')
    setSessionFilter('all')
    setSortBy('latest')
  }

  return (
    <Card className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-3">
        <div className="min-w-0">
          <h2 className="text-[1.25rem] font-semibold text-[var(--text)]">Signal Ledger</h2>
          <p className="text-[0.75rem] text-[var(--text-muted)] truncate">
            Persisted history · Click any signal for full price levels &amp; metadata
          </p>
        </div>
        {hasMore && (
          <button
            type="button"
            onClick={onLoadMore}
            className="min-h-[40px] rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] px-3 py-2 text-[0.75rem] font-medium text-[var(--text)] shrink-0 cursor-pointer"
          >
            Load Older Signals
          </button>
        )}
      </div>

      <FilterBar
        shown={rows.length}
        total={signals.length}
        onClear={clearFilters}
        onExport={() => downloadCSV('smc-signals.csv', rows.map(({ _i, ...r }) => r))}
      >
        <Select
          label="Status"
          value={statusFilter}
          onChange={setStatusFilter}
          options={[{ value: 'all', label: 'All' }, ...statuses.map((s) => ({ value: s, label: s }))]}
        />
        <Select
          label="Setup"
          value={setupFilter}
          onChange={setSetupFilter}
          options={[{ value: 'all', label: 'All' }, ...setups.map((s) => ({ value: s, label: s }))]}
        />
        <Select
          label="Session"
          value={sessionFilter}
          onChange={setSessionFilter}
          options={[{ value: 'all', label: 'All' }, ...sessions.map((s) => ({ value: s, label: s }))]}
        />
        <Select
          label="Sort"
          value={sortBy}
          onChange={setSortBy}
          options={[
            { value: 'latest', label: 'Latest first' },
            { value: 'oldest', label: 'Oldest first' },
            { value: 'best_r', label: 'Best R' },
            { value: 'worst_r', label: 'Worst R' },
          ]}
        />
      </FilterBar>

      {rows.length === 0 ? (
        <EmptyState
          title={signals.length === 0 ? 'No signals recorded yet' : 'No signals match your filters'}
          description={
            signals.length === 0
              ? 'Signals emitted by the live scanner appear here and persist to signals.json and MongoDB.'
              : 'Reset filters to inspect the full signal log.'
          }
        />
      ) : (
        <>
          {/* Mobile stacked cards */}
          <div className="md:hidden space-y-2.5">
            {rows.slice(0, 100).map((s) => {
              const dir = directionMeta(s.direction)
              const hasR = s.realized_r !== null && s.realized_r !== undefined
              const rNum = Number(s.realized_r || 0)
              return (
                <button
                  key={s.id || s._i}
                  type="button"
                  onClick={() => setSelectedSignal(s)}
                  className="w-full text-left rounded-[12px] border border-[var(--border)] bg-[var(--surface-2)]/60 p-3.5 space-y-2 cursor-pointer hover:border-[var(--primary)]/50 transition-colors"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className={`font-mono text-[0.75rem] font-semibold ${dir.textClass}`}>{dir.label}</span>
                      <StatusPill status={s.status} />
                    </div>
                    <span className={`font-mono text-[0.875rem] font-semibold tabular-nums ${
                      !hasR ? 'text-[var(--text-muted)]' : rNum >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'
                    }`}>
                      {hasR ? `${rNum >= 0 ? '✓ ' : '✕ '}${fmtR(rNum)}` : '—'}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[0.75rem] text-[var(--text-muted)] font-mono tabular-nums">
                    <span>{s.setup_type || 'SMC'} · {s.session || 'UTC'}</span>
                    <span>{fmtTimeUTC(s.created_iso || s.created_ts)}</span>
                  </div>
                  <div className="grid grid-cols-3 gap-2 font-mono text-[0.75rem] tabular-nums pt-1 border-t border-[var(--border)]">
                    <div><span className="text-[var(--text-muted)]">En </span>{money(s.entry_price, 0)}</div>
                    <div className="text-[var(--short-text)]">SL {money(s.stop_loss, 0)}</div>
                    <div className="text-[var(--long-text)]">TP1 {money(s.tp1, 0)}</div>
                  </div>
                </button>
              )
            })}
          </div>

          {/* Desktop virtualized table */}
          <div
            className="hidden md:block overflow-x-auto overflow-y-auto rounded-[12px] border border-[var(--border)]"
            style={{ maxHeight: VIEWPORT_H }}
            onScroll={(e) => useVirtual && setScrollTop(e.currentTarget.scrollTop)}
          >
            <table className="w-full text-left font-mono text-[0.8125rem] tabular-nums border-collapse">
              <thead className="bg-[var(--surface-2)] border-b border-[var(--border)] text-[0.75rem] text-[var(--text-muted)] sticky top-0 z-10">
                <tr>
                  <th className="p-3 font-medium">Status</th>
                  <th className="p-3 font-medium">Time (UTC)</th>
                  <th className="p-3 font-medium">Dir</th>
                  <th className="p-3 font-medium">Setup · Session</th>
                  <th className="p-3 font-medium">Entry</th>
                  <th className="p-3 font-medium">SL</th>
                  <th className="p-3 font-medium">TP1 / TP2</th>
                  <th className="p-3 font-medium text-right">Net R</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {padTop > 0 && (
                  <tr aria-hidden="true">
                    <td colSpan={8} style={{ height: padTop }} />
                  </tr>
                )}
                {visibleRows.map((s) => {
                  const dir = directionMeta(s.direction)
                  const hasR = s.realized_r !== null && s.realized_r !== undefined
                  const rNum = Number(s.realized_r || 0)
                  return (
                    <tr
                      key={s.id || s._i}
                      onClick={() => setSelectedSignal(s)}
                      className="hover:bg-[var(--surface-2)]/70 cursor-pointer transition-colors"
                      style={useVirtual ? { height: ROW_HEIGHT } : undefined}
                    >
                      <td className="p-3"><StatusPill status={s.status} /></td>
                      <td className="p-3 text-[var(--text-muted)] whitespace-nowrap">{fmtTimeUTC(s.created_iso || s.created_ts)}</td>
                      <td className={`p-3 font-semibold whitespace-nowrap ${dir.textClass}`}>{dir.label}</td>
                      <td className="p-3 max-w-[200px] truncate" title={`${s.setup_type || '—'} · ${s.session || '—'}`}>{s.setup_type || '—'} · {s.session || '—'}</td>
                      <td className="p-3 whitespace-nowrap">{money(s.entry_price)}</td>
                      <td className="p-3 text-[var(--short-text)] whitespace-nowrap">{money(s.stop_loss)}</td>
                      <td className="p-3 text-[var(--long-text)] whitespace-nowrap">{money(s.tp1)} / {money(s.tp2)}</td>
                      <td className={`p-3 text-right font-semibold whitespace-nowrap ${
                        !hasR ? 'text-[var(--text-muted)]' : rNum >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'
                      }`}>
                        {hasR ? `${rNum >= 0 ? '✓ ' : '✕ '}${fmtR(rNum)}` : '—'}
                      </td>
                    </tr>
                  )
                })}
                {padBottom > 0 && (
                  <tr aria-hidden="true">
                    <td colSpan={8} style={{ height: padBottom }} />
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </>
      )}

      <SignalDetailDrawer signal={selectedSignal} onClose={() => setSelectedSignal(null)} />
    </Card>
  )
}
