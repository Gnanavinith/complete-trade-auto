import Card from './Card.jsx'
import { StatCardSkeleton } from './Skeleton.jsx'

export function MiniSparkline({ values = [] }) {
  if (!Array.isArray(values) || values.length < 2) {
    return <div className="h-6 text-[0.75rem] text-[var(--text-muted)] flex items-center">Collecting ticks…</div>
  }
  const min = Math.min(...values)
  const max = Math.max(...values)
  const span = Math.max(1e-6, max - min)
  const w = 140
  const h = 24
  const pts = values
    .map((v, i) => {
      const x = (i / (values.length - 1)) * w
      const y = h - 2 - ((v - min) / span) * (h - 4)
      return `${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
  const lastUp = values[values.length - 1] >= values[0]
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-6 overflow-visible" aria-hidden="true">
      <polyline
        fill="none"
        stroke={lastUp ? 'var(--long)' : 'var(--short)'}
        strokeWidth="1.75"
        strokeLinejoin="round"
        strokeLinecap="round"
        points={pts}
      />
    </svg>
  )
}

export default function StatCard({
  label,
  value,
  sub,
  toneClass = 'text-[var(--text)]',
  badge = null,
  action = null,
  sparkline = null,
  loading = false,
}) {
  if (loading) return <StatCardSkeleton />

  return (
    <Card padding="p-4" className="flex flex-col justify-between min-h-[116px] min-w-0">
      <div className="flex items-center justify-between flex-wrap gap-2 min-w-0">
        <span className="text-[0.75rem] font-medium text-[var(--text-muted)] uppercase tracking-wider truncate min-w-0">
          {label}
        </span>
        <div className="flex items-center gap-1.5 shrink-0">
          {badge}
          {action}
        </div>
      </div>

      <div className={`mt-1.5 font-mono text-[1.25rem] sm:text-[1.5rem] font-semibold leading-tight tabular-nums truncate ${toneClass}`}>
        {value}
      </div>

      {sparkline !== null && <div className="mt-1.5">{sparkline}</div>}

      {sub && (
        <div className="mt-1.5 text-[0.75rem] text-[var(--text-muted)] leading-snug font-mono tabular-nums truncate" title={typeof sub === 'string' ? sub : undefined}>
          {sub}
        </div>
      )}
    </Card>
  )
}

