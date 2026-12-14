import { useEffect, useRef, useState } from 'react'
import { LogoMark, TabIcon } from './ui/icons.jsx'

const DOT = { long: 'var(--long)', warn: 'var(--warn)', info: 'var(--primary)' }

function ScanIcon() {
  return (
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.8" className="w-4 h-4 shrink-0" aria-hidden="true">
      <path d="M16.2 10a6.2 6.2 0 1 1-1.6-4.15M16.5 3.5v3.2h-3.2" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

function useDismiss(ref, open, onClose) {
  useEffect(() => {
    if (!open) return undefined
    const onDown = (e) => { if (ref.current && !ref.current.contains(e.target)) onClose() }
    const onKey = (e) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('touchstart', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('touchstart', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [ref, open, onClose])
}

function StatusChip({ tone, label, latencyLabel, tooltip }) {
  const color = DOT[tone] || DOT.info
  return (
    <span
      role="status"
      title={tooltip || [label, latencyLabel].filter(Boolean).join(' · ')}
      aria-label={tooltip || [label, latencyLabel].filter(Boolean).join(' · ')}
      className="cta-pill-ctrl cta-live-pill inline-flex items-center gap-2 rounded-full border border-[var(--border)] bg-[var(--surface)] px-3 text-[0.75rem] font-medium text-[var(--text-muted)] shrink-0"
    >
      <span className="relative flex h-2 w-2 shrink-0">
        <span
          className="relative inline-flex h-2 w-2 rounded-full ring-2 ring-current/25"
          style={{ background: color, color }}
        />
      </span>
      <span className="cta-live-text inline-flex items-center gap-1 whitespace-nowrap font-mono tabular-nums">
        <span>{label}</span>
        {latencyLabel && <span className="cta-live-p95 text-[var(--text-muted)]">· {latencyLabel}</span>}
      </span>
    </span>
  )
}

function SegmentedTabs({ tabs, activeTab, onTab, counts = {} }) {
  const n = tabs.length
  const idx = Math.max(0, tabs.findIndex((t) => t.id === activeTab))
  return (
    <div
      className="relative inline-grid min-w-full p-1 rounded-[12px] bg-[var(--surface-2)] border border-[var(--border)]"
      style={{ gridTemplateColumns: `repeat(${n}, minmax(max-content, 1fr))` }}
    >
      <span
        aria-hidden="true"
        className="absolute top-1 bottom-1 left-1 rounded-[8px] bg-[var(--surface)] border border-[var(--border)] shadow-[var(--shadow-sm,0_1px_2px_rgba(0,0,0,0.08))] transition-transform duration-300 ease-out motion-reduce:transition-none"
        style={{ width: `calc((100% - 8px) / ${n})`, transform: `translateX(${idx * 100}%)` }}
      />
      {tabs.map((tab) => {
        const active = tab.id === activeTab
        return (
          <button
            key={tab.id}
            type="button"
            onClick={() => onTab(tab.id)}
            aria-current={active ? 'page' : undefined}
            aria-label={tab.label}
            title={tab.label}
            className={`relative z-10 min-h-[32px] max-[900px]:min-h-[40px] rounded-[8px] px-3 inline-flex items-center justify-center gap-1.5 cursor-pointer transition-colors whitespace-nowrap shrink-0 text-[0.8125rem] font-medium focus-visible:outline-2 focus-visible:outline-[var(--primary)] ${
              active ? 'text-[var(--primary)]' : 'text-[var(--text-muted)] hover:text-[var(--text)]'
            }`}
          >
            <TabIcon id={tab.id} />
            <span className="cta-tab-label-desktop whitespace-nowrap">{tab.label}</span>
            {counts[tab.id] > 0 && (
              <span className="font-mono tabular-nums text-[0.6875rem] rounded-full px-1.5 bg-[var(--primary)]/12">
                {counts[tab.id]}
              </span>
            )}
          </button>
        )
      })}
    </div>
  )
}

export default function Navbar({
  tabs, activeTab, onTab, counts,
  priceText, signalText, connTone, connLabel, connLatency, connTooltip,
  eventWindowActive, shockActive,
  onScan, scanning, onTestTelegram, testingTg,
  isDark, onToggleTheme,
}) {
  const [open, setOpen] = useState(false)
  const menuRef = useRef(null)
  const headerRef = useRef(null)
  const close = () => setOpen(false)
  useDismiss(menuRef, open, close)

  useEffect(() => {
    const el = headerRef.current
    if (!el) return undefined
    const syncHeight = () => {
      const h = Math.ceil(el.getBoundingClientRect().height || el.offsetHeight || 72)
      document.documentElement.style.setProperty('--header-h', `${h}px`)
    }
    syncHeight()
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', syncHeight)
      return () => window.removeEventListener('resize', syncHeight)
    }
    const obs = new ResizeObserver(syncHeight)
    obs.observe(el)
    return () => obs.disconnect()
  }, [])

  const item =
    'w-full min-h-[44px] text-left rounded-[8px] px-3 text-[0.875rem] font-medium text-[var(--text)] hover:bg-[var(--surface-2)] disabled:opacity-50 cursor-pointer'

  return (
    <header ref={headerRef} className="cta-header">
      <div className="cta-container cta-header-inner">
        {/* Left: Brand block (Logo + Complete Trade Auto + status line) */}
        <div className="cta-header-brand flex items-center gap-2.5">
          <LogoMark />
          <div className="min-w-0 leading-tight">
            <div className="text-[0.9375rem] font-semibold truncate text-[var(--text)]">
              Complete Trade Auto
            </div>
            <div className="flex items-center gap-1.5 text-[0.75rem] text-[var(--text-muted)] min-w-0">
              <span className="truncate">{signalText}</span>
              {eventWindowActive && (
                <span className="sm:hidden inline-flex items-center rounded-full px-1.5 py-0.5 bg-[var(--warn-bg)] border border-[var(--warn)]/40 text-[var(--warn-text)] font-mono text-[0.625rem] font-semibold shrink-0">
                  EVENT
                </span>
              )}
              {shockActive && (
                <span className="sm:hidden inline-flex items-center rounded-full px-1.5 py-0.5 bg-[var(--short-bg)] border border-[var(--short)]/40 text-[var(--short-text)] font-mono text-[0.625rem] font-semibold shrink-0">
                  SHOCK
                </span>
              )}
            </div>
          </div>
        </div>

        {/* Center (desktop) / Row 2 scrollable bar (<= 900px) */}
        <nav aria-label="Dashboard sections" className="cta-header-nav no-scrollbar">
          <SegmentedTabs tabs={tabs} activeTab={activeTab} onTab={onTab} counts={counts} />
        </nav>

        {/* Right: Single non-wrapping action cluster, every item 40px tall */}
        <div className="cta-header-actions" ref={menuRef}>
          {eventWindowActive && (
            <span
              title="Macro event window active"
              className="hidden sm:inline-flex cta-pill-ctrl items-center rounded-full px-2.5 bg-[var(--warn-bg,rgba(245,158,11,0.14))] border border-[var(--warn)]/40 text-[var(--warn-text)] font-mono text-[0.6875rem] font-semibold whitespace-nowrap shrink-0"
            >
              EVENT WINDOW
            </span>
          )}
          {shockActive && (
            <span
              title="Volatility shock cooldown active"
              className="hidden sm:inline-flex cta-pill-ctrl items-center rounded-full px-2.5 bg-[var(--short-bg)] border border-[var(--short)]/40 text-[var(--short-text)] font-mono text-[0.6875rem] font-semibold whitespace-nowrap shrink-0"
            >
              VOLATILITY SHOCK
            </span>
          )}

          <span className="cta-pill-ctrl cta-price-pill inline-flex items-center rounded-full px-3.5 bg-[var(--surface-2)] border border-[var(--border)] font-mono tabular-nums text-[0.8125rem] font-semibold whitespace-nowrap shrink-0">
            {priceText}
          </span>

          <StatusChip
            tone={connTone}
            label={connLabel}
            latencyLabel={connLatency}
            tooltip={connTooltip}
          />

          <button
            type="button"
            onClick={onScan}
            disabled={scanning}
            aria-label={scanning ? 'Scanning market' : 'Scan now'}
            title={scanning ? 'Scanning market…' : 'Scan now'}
            className="cta-pill-ctrl cta-scan-btn inline-flex items-center justify-center gap-1.5 rounded-[10px] bg-[var(--primary)] text-[var(--primary-fg)] px-3.5 text-[0.875rem] font-medium hover:opacity-90 disabled:opacity-50 cursor-pointer whitespace-nowrap shrink-0"
          >
            <ScanIcon />
            <span className="cta-scan-label">{scanning ? 'Scanning…' : 'Scan now'}</span>
          </button>

          <div className="relative shrink-0">
            <button
              type="button"
              onClick={() => setOpen((v) => !v)}
              aria-label="Open menu"
              aria-haspopup="menu"
              aria-expanded={open}
              className="cta-pill-ctrl w-[40px] min-w-[40px] rounded-[10px] border border-[var(--border)] bg-[var(--surface)] hover:bg-[var(--surface-2)] grid place-items-center cursor-pointer"
            >
              <svg viewBox="0 0 20 20" className="w-5 h-5" fill="currentColor" aria-hidden="true">
                <circle cx="4" cy="10" r="1.6" /><circle cx="10" cy="10" r="1.6" /><circle cx="16" cy="10" r="1.6" />
              </svg>
            </button>

            {open && (
              <div
                role="menu"
                className="absolute right-0 top-12 w-60 rounded-[14px] border border-[var(--border)] bg-[var(--surface)] shadow-[var(--shadow-md)] p-1.5 z-50"
              >
                <button role="menuitem" type="button" disabled={testingTg} onClick={() => { close(); onTestTelegram() }} className={item}>
                  {testingTg ? 'Sending…' : 'Test Telegram'}
                </button>
                <button role="menuitem" type="button" onClick={() => { close(); onToggleTheme() }} className={item}>
                  Theme: switch to {isDark ? 'light' : 'dark'}
                </button>
                <div className="mt-1 border-t border-[var(--border)] px-3 py-2 text-[0.6875rem] font-medium tracking-wide text-[var(--warn-text)]">
                  SIGNAL ONLY · MANUAL ONLY · EXECUTION LOCKED
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </header>
  )
}
