import { useEffect, useRef, useState } from 'react'
import { fmtR, money } from '../../utils/formatters.js'

const CLOSED_STATUSES = new Set([
  'SL_HIT',
  'TP1_HIT',
  'TP2_HIT',
  'EXPIRED',
  'CANCELLED',
  'INVALIDATED',
])

function assignLabelLanes(sortedNodes, width) {
  let lastAbovePx = -Infinity
  let lastBelowPx = -Infinity
  return sortedNodes.map((n) => {
    const xPx = (n.posPct / 100) * width
    let lane = 'above'
    if (xPx - lastAbovePx >= 60) {
      lane = 'above'
      lastAbovePx = xPx
    } else if (xPx - lastBelowPx >= 60) {
      lane = 'below'
      lastBelowPx = xPx
    } else if ((xPx - lastBelowPx) >= (xPx - lastAbovePx)) {
      lane = 'below'
      lastBelowPx = xPx
    } else {
      lane = 'above'
      lastAbovePx = xPx
    }
    return { ...n, lane }
  })
}

export default function Gauge({ signal, currentPrice }) {
  const trackRef = useRef(null)
  const [trackWidth, setTrackWidth] = useState(640)

  useEffect(() => {
    const el = trackRef.current
    if (!el) return undefined
    const syncWidth = () => {
      const w = el.getBoundingClientRect().width || el.offsetWidth || 640
      if (w > 0) setTrackWidth(w)
    }
    syncWidth()
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', syncWidth)
      return () => window.removeEventListener('resize', syncWidth)
    }
    const obs = new ResizeObserver(syncWidth)
    obs.observe(el)
    return () => obs.disconnect()
  }, [])

  if (!signal) {
    return (
      <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3 space-y-2.5 min-h-[108px] flex flex-col justify-between">
        <div className="flex items-center justify-between flex-wrap gap-2 text-[0.75rem]">
          <span className="font-medium text-[var(--text-muted)]">Price Ladder Gauge</span>
          <span className="font-mono text-[var(--text-muted)] tabular-nums">
            {currentPrice > 0 ? `Live: ${money(currentPrice)}` : 'Live: —'}
          </span>
        </div>
        <div className="h-8 flex items-center">
          <div className="w-full h-1.5 rounded-full bg-[var(--border)]" />
        </div>
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 font-mono text-[0.75rem] tabular-nums text-[var(--text-muted)]">
          <div className="rounded-[6px] bg-[var(--surface)] px-2 py-1 border border-[var(--border)]">SL —</div>
          <div className="rounded-[6px] bg-[var(--surface)] px-2 py-1 border border-[var(--border)]">Entry —</div>
          <div className="rounded-[6px] bg-[var(--surface)] px-2 py-1 border border-[var(--border)]">TP1 —</div>
          <div className="rounded-[6px] bg-[var(--surface)] px-2 py-1 border border-[var(--border)]">TP2 —</div>
        </div>
      </div>
    )
  }

  const sl = Number(signal.stop_loss || 0)
  const entry = Number(signal.entry_price || 0)
  const tp1 = Number(signal.tp1 || 0)
  const tp2 = Number(signal.tp2 || tp1 || 0)
  const spot = Number(currentPrice || 0)
  const zone = Array.isArray(signal.entry_zone) && signal.entry_zone.length === 2
    ? [Number(signal.entry_zone[0]), Number(signal.entry_zone[1])]
    : null

  const isClosed = CLOSED_STATUSES.has(String(signal.status || '').toUpperCase())
  const hasRealized = signal.realized_r !== null && signal.realized_r !== undefined
  const closedCaption = hasRealized
    ? `Closed - final result: ${fmtR(signal.realized_r)}`
    : `Closed - final result: ${signal.status || 'CLOSED'}`

  // Keep price ladder strictly proportional to the trade's own levels (SL..TP2)
  const levelPts = [sl, entry, tp1, tp2, ...(zone || [])].filter((v) => Number.isFinite(v) && v > 0)
  if (levelPts.length < 2) return null

  const minP = Math.min(...levelPts)
  const maxP = Math.max(...levelPts)
  const span = Math.max(1e-6, maxP - minP)
  const pct = (v) => Math.max(4, Math.min(96, 4 + ((v - minP) / span) * 92))

  const rawNodes = [
    { key: 'SL', value: sl, dot: isClosed ? 'bg-[var(--text-muted)]' : 'bg-[var(--short)]', txt: isClosed ? 'text-[var(--text-muted)]' : 'text-[var(--short-text)]' },
    { key: 'Entry', value: entry, dot: isClosed ? 'bg-[var(--text-muted)]' : 'bg-[var(--primary)]', txt: isClosed ? 'text-[var(--text-muted)]' : 'text-[var(--primary)]' },
    { key: 'TP1', value: tp1, dot: isClosed ? 'bg-[var(--text-muted)]' : 'bg-[var(--long)]', txt: isClosed ? 'text-[var(--text-muted)]' : 'text-[var(--long-text)]' },
    { key: 'TP2', value: tp2, dot: isClosed ? 'bg-[var(--text-muted)]' : 'bg-[var(--long)]', txt: isClosed ? 'text-[var(--text-muted)]' : 'text-[var(--long-text)]' },
  ].filter((n) => n.value > 0)

  // Stagger labels above/below the track whenever horizontal distance < 60px
  const sorted = rawNodes
    .map((n) => ({ ...n, posPct: pct(n.value) }))
    .sort((a, b) => a.posPct - b.posPct)

  const nodes = assignLabelLanes(sorted, trackWidth)

  // Keep node summary pills in canonical order (SL, Entry, TP1, TP2)
  const summaryNodes = rawNodes

  const zoneLeft = zone ? pct(Math.min(zone[0], zone[1])) : 0
  const zoneWidth = zone ? Math.max(2, pct(Math.max(zone[0], zone[1])) - zoneLeft) : 0

  const showLiveTick = !isClosed && spot > 0
  const clampedLow = showLiveTick && spot < minP
  const clampedHigh = showLiveTick && spot > maxP
  const tickPct = clampedLow ? 1.5 : clampedHigh ? 98.5 : pct(spot)
  const outDist = clampedLow ? minP - spot : clampedHigh ? spot - maxP : 0
  const clampBadgeText = clampedLow
    ? `← ${money(outDist, 0)} outside`
    : clampedHigh
    ? `${money(outDist, 0)} →`
    : null

  return (
    <div
      className={`rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3 space-y-2.5 transition-opacity ${
        isClosed ? 'opacity-75' : ''
      }`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 text-[0.75rem]">
        <span className="font-medium text-[var(--text-muted)]">Price Ladder Gauge</span>
        {isClosed ? (
          <span className="font-mono font-medium text-[var(--text-muted)] tabular-nums">
            {closedCaption}
          </span>
        ) : (
          spot > 0 && (
            <div className="flex flex-wrap items-center gap-2 font-mono tabular-nums">
              {clampBadgeText && (
                <span className="rounded-full border border-[var(--warn)]/40 bg-[var(--warn-bg)] text-[var(--warn-text)] px-2 py-0.5 text-[0.6875rem] font-semibold">
                  {clampBadgeText}
                </span>
              )}
              <span className="font-medium text-[var(--text)]">
                Live: {money(spot)}
              </span>
            </div>
          )
        )}
      </div>

      <div
        ref={trackRef}
        className={`relative px-1 flex items-center ${clampBadgeText ? 'pt-10 pb-6' : 'py-6'}`}
        role="img"
        aria-label={isClosed ? `Closed signal price ladder (${closedCaption})` : 'Active signal SL, Entry, TP1, TP2, and Live Price gauge'}
      >
        <div className="w-full h-1.5 rounded-full bg-[var(--border)] relative">
          {zone && (
            <div
              className={`absolute top-0 bottom-0 rounded-full ${isClosed ? 'bg-[var(--text-muted)]/20' : 'bg-[var(--primary)]/30'}`}
              style={{ left: `${zoneLeft}%`, width: `${zoneWidth}%` }}
              title={`Entry zone ${money(zone[0])} – ${money(zone[1])}`}
            />
          )}

          {nodes.map((n) => (
            <div
              key={n.key}
              className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2"
              style={{ left: `${n.posPct}%` }}
              title={`${n.key}: ${money(n.value)}`}
            >
              <span className={`block w-3 h-3 rounded-full border-2 border-[var(--surface)] ${n.dot}`} />
            </div>
          ))}

          {nodes.map((n) => (
            <div
              key={`${n.key}-lbl`}
              className={`absolute font-mono text-[0.6875rem] font-semibold leading-none whitespace-nowrap pointer-events-none select-none ${n.txt} ${
                n.lane === 'above' ? 'bottom-full mb-2' : 'top-full mt-2'
              }`}
              style={{
                left: `${n.posPct}%`,
                transform: `translateX(-${Math.round(n.posPct)}%)`,
              }}
            >
              {n.key}
            </div>
          ))}

          {showLiveTick && (
            <div
              className="absolute -top-2.5 -bottom-2.5 -translate-x-1/2 w-0.5 bg-[var(--text)]"
              style={{ left: `${tickPct}%` }}
              title={
                clampBadgeText
                  ? `Live price ${money(spot)} (${money(outDist, 0)} beyond ${clampedLow ? 'scale min' : 'scale max'})`
                  : `Live price: ${money(spot)}`
              }
            >
              {clampBadgeText && (
                <span
                  className={`absolute bottom-full mb-4 font-mono tabular-nums text-[0.625rem] font-semibold text-[var(--warn-text)] whitespace-nowrap ${
                    clampedLow ? 'left-0' : 'right-0'
                  }`}
                >
                  {clampedLow ? `← ${money(outDist, 0)}` : `${money(outDist, 0)} →`}
                </span>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 font-mono text-[0.75rem] tabular-nums">
        {summaryNodes.map((n) => (
          <div key={n.key} className="flex items-center justify-between sm:justify-start gap-1.5 min-w-0 rounded-[6px] bg-[var(--surface)] px-2 py-1 border border-[var(--border)]">
            <span className="text-[var(--text-muted)] shrink-0">{n.key}</span>
            <span className={`font-semibold truncate ${n.txt}`}>{money(n.value, 0)}</span>
          </div>
        ))}
      </div>
    </div>
  )
}
