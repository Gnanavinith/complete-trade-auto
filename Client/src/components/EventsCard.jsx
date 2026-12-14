import Badge from './ui/Badge.jsx'
import Card from './ui/Card.jsx'

function actionTone(action) {
  if (action === 'BLOCK') return 'short'
  if (action === 'REDUCE' || action === 'WARN') return 'warn'
  return 'muted'
}

export default function EventsCard({ eventsState }) {
  const upcoming = Array.isArray(eventsState?.upcoming_7d) ? eventsState.upcoming_7d : []
  const activeWin = eventsState?.active_window
  const staleCal = Boolean(eventsState?.stale_calendar)

  return (
    <Card className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-3">
        <div className="min-w-0 space-y-0.5">
          <div className="flex items-center flex-wrap gap-2 min-w-0">
            <h2 className="text-[1rem] font-semibold text-[var(--text)] whitespace-nowrap">
              Events (next 7 days)
            </h2>
            {staleCal && (
              <Badge tone="warn" className="whitespace-nowrap shrink-0">
                Calendar stale
              </Badge>
            )}
            {activeWin?.in_window && (
              <Badge tone={actionTone(activeWin.action)} className="whitespace-nowrap shrink-0">
                EVENT WINDOW · {activeWin.action}
              </Badge>
            )}
          </div>
          <p className="text-[0.75rem] text-[var(--text-muted)] truncate">
            Macro event windows loaded from data/events.json (DST-aware UTC)
          </p>
        </div>
        <span className="font-mono tabular-nums text-[0.75rem] text-[var(--text-muted)] whitespace-nowrap shrink-0">
          {upcoming.length} upcoming
        </span>
      </div>

      {upcoming.length === 0 ? (
        <div className="min-h-[96px] rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)]/60 px-4 py-3 flex flex-col items-center justify-center text-center gap-1.5 text-[0.8125rem] text-[var(--text-muted)]">
          <svg
            viewBox="0 0 20 20"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.6"
            className="w-5 h-5 text-[var(--text-muted)] shrink-0"
            aria-hidden="true"
          >
            <rect x="3" y="4.5" width="14" height="12.5" rx="2" />
            <path d="M6.5 2.5v3M13.5 2.5v3M3 8.5h14" strokeLinecap="round" />
          </svg>
          <span>
            No upcoming events scheduled in the next 7 days.
            {eventsState?.source_missing ? ' Legacy first-Friday NFP fallback is active.' : ''}
          </span>
        </div>
      ) : (
        <div className="space-y-2 max-h-[260px] overflow-y-auto pr-1">
          {upcoming.map((ev) => (
            <div
              key={ev.id}
              className={`rounded-[8px] border p-2.5 flex flex-col sm:flex-row sm:items-center justify-between gap-2 text-[0.8125rem] ${
                ev.is_active
                  ? 'border-[var(--warn)] bg-[var(--warn-bg,rgba(245,158,11,0.08))]'
                  : 'border-[var(--border)] bg-[var(--surface-2)]/60'
              }`}
            >
              <div className="min-w-0 space-y-0.5">
                <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                  <Badge tone={actionTone(ev.action)}>{ev.type} · {ev.action}</Badge>
                  <Badge tone="neutral">{ev.impact}</Badge>
                  {ev.is_active && <Badge tone="warn">ACTIVE WINDOW</Badge>}
                  <span className="font-medium text-[var(--text)] truncate" title={ev.label}>
                    {ev.label}
                  </span>
                </div>
                {ev.notes && (
                  <div className="text-[0.75rem] text-[var(--text-muted)] truncate" title={ev.notes}>
                    {ev.notes}
                  </div>
                )}
              </div>
              <div className="font-mono tabular-nums text-[0.75rem] text-[var(--text-muted)] shrink-0 sm:text-right">
                <div>{ev.iso_utc}</div>
                <div>-{ev.minutes_before}m / +{ev.minutes_after}m</div>
              </div>
            </div>
          ))}
        </div>
      )}
    </Card>
  )
}
