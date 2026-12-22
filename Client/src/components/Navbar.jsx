import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { LogoMark, TabIcon } from './ui/icons.jsx'
import { compactMoney, fmtDuration, fmtTimeUTC } from '../utils/formatters.js'

const TONE_STYLES = {
  red: {
    dot: 'var(--short)',
    pill: 'border-[var(--short)]/35 bg-[var(--short-bg)] text-[var(--short-text)]',
  },
  amber: {
    dot: 'var(--warn)',
    pill: 'border-[var(--warn)]/35 bg-[var(--warn-bg)] text-[var(--warn-text)]',
  },
  orange: {
    dot: 'var(--orange)',
    pill: 'border-[var(--orange)]/35 bg-[var(--orange-bg)] text-[var(--orange-text)]',
  },
  gray: {
    dot: 'var(--text-muted)',
    pill: 'border-[var(--border)] bg-[var(--surface-2)] text-[var(--text-muted)]',
  },
  green: {
    dot: 'var(--long)',
    pill: 'border-[var(--border)] bg-[var(--surface)] text-[var(--text-muted)]',
  },
}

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
    const onDown = (e) => {
      if (ref.current && !ref.current.contains(e.target)) onClose()
    }
    const onKey = (e) => {
      if (e.key === 'Escape') onClose()
    }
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

/**
 * Resolve prioritized status pill state, multi-reason list, and short brand subtitle.
 * Priority (highest first):
 *   1. STALE FEED (red)
 *   2. VOLATILITY SHOCK (red)
 *   3. EVENT WINDOW (amber)
 *   4. LOSS GUARD / DAILY LOSS (amber)
 *   5. TEST MODE (orange)
 *   6. MANUAL PAUSE (gray)
 *   7. LIVE (green)
 */
function resolveNavbarStatus({
  feedIsStale = false,
  feedAgeSec = null,
  latAvgMs = null,
  latP95Ms = null,
  wsState = 'live',
  feed = null,
  shockState = null,
  eventWindow = null,
  pauseState = null,
  testMode = false,
  instanceInfo = null,
  stateSource = null,
} = {}) {
  const reasons = []
  const reasonCode = pauseState?.reason_code

  // 1. STALE FEED (red)
  if (feedIsStale || reasonCode === 'STALE_FEED') {
    reasons.push({
      id: 'STALE_FEED',
      tone: 'red',
      shortLabel: 'Stale feed',
      title: 'Stale Feed',
      detail:
        feedAgeSec !== null && feedAgeSec !== undefined
          ? `No tick received for ${fmtDuration(feedAgeSec)} (> 5s limit)`
          : 'Market data feed age exceeded threshold',
      endsAt: 'Resumes automatically on fresh tick',
      pausesEngine: true,
    })
  }

  // 2. VOLATILITY SHOCK (red)
  if (shockState?.active || reasonCode === 'VOLATILITY_SHOCK') {
    const triggers = Array.isArray(shockState?.triggers) && shockState.triggers.length > 0
      ? shockState.triggers.join(' · ')
      : 'Sudden candle range or price velocity shock'
    reasons.push({
      id: 'VOLATILITY_SHOCK',
      tone: 'red',
      shortLabel: 'Shock',
      title: 'Volatility Shock',
      detail: triggers,
      endsAt: shockState?.cooldown_until_ts
        ? `Cooldown ends ${fmtTimeUTC(shockState.cooldown_until_ts)} UTC`
        : '8-bar reactive cooldown',
      pausesEngine: true,
    })
  }

  // 3. EVENT WINDOW (amber)
  if (eventWindow?.in_window || reasonCode === 'EVENT_BLOCK') {
    const ev = eventWindow?.primary_event || {}
    const evAction = eventWindow?.action || 'BLOCK'
    const evLabel = ev.label || 'Scheduled macro event window'
    const evEndTs =
      eventWindow?.window_end_ts ??
      (ev.timestamp_utc && ev.minutes_after !== undefined
        ? Number(ev.timestamp_utc) + Number(ev.minutes_after) * 60
        : null)
    reasons.push({
      id: 'EVENT_WINDOW',
      tone: 'amber',
      shortLabel: 'Event',
      title: `Event Window (${evAction})`,
      detail: ev.type ? `${ev.type}: ${evLabel}` : evLabel,
      endsAt: evEndTs ? `Ends ${fmtTimeUTC(evEndTs)} UTC` : 'Until post-event window closes',
      pausesEngine: evAction === 'BLOCK' || reasonCode === 'EVENT_BLOCK',
    })
  }

  // 4. LOSS GUARD / DAILY LOSS (amber)
  if (reasonCode === 'PAUSED_DAILY_LOSS' || reasonCode === 'PAUSED_LOSS_STREAK') {
    const isDaily = reasonCode === 'PAUSED_DAILY_LOSS'
    reasons.push({
      id: 'LOSS_GUARD',
      tone: 'amber',
      shortLabel: isDaily ? 'Daily loss' : 'Loss guard',
      title: isDaily ? 'Daily Loss Guard' : 'Loss-Streak Guard',
      detail: pauseState?.detail || pauseState?.label || 'Risk drawdown guard active',
      endsAt: pauseState?.ends_at || 'Until next session or reset',
      pausesEngine: true,
    })
  }

  // 5. TEST MODE (orange)
  if (testMode) {
    reasons.push({
      id: 'TEST_MODE',
      tone: 'orange',
      shortLabel: 'Test',
      title: 'Test Mode',
      detail: 'Running against non-production / testnet market feed',
      endsAt: 'Until switched to production',
      pausesEngine: false,
    })
  }

  // 6. MANUAL PAUSE (gray)
  if (reasonCode === 'PAUSED_MANUAL' || wsState === 'paused') {
    const isHidden = wsState === 'paused' && reasonCode !== 'PAUSED_MANUAL'
    const byText = pauseState?.by ? `by ${pauseState.by}` : null
    const atText = pauseState?.at ? `${fmtTimeUTC(pauseState.at)} UTC` : null
    const whoWhen = [byText, atText].filter(Boolean).join(' at ')
    const noteText = pauseState?.note ? ` (${pauseState.note})` : ''
    reasons.push({
      id: 'MANUAL_PAUSE',
      tone: 'gray',
      shortLabel: 'Paused',
      title: isHidden ? 'Feed Paused (Tab Hidden)' : 'Manual Pause',
      detail: isHidden
        ? 'Updates paused while browser tab is inactive'
        : whoWhen
        ? `Paused ${whoWhen}${noteText}`
        : pauseState?.detail || 'Engine paused manually',
      endsAt: isHidden ? 'Resumes when tab returns' : 'Until admin resume',
      pausesEngine: true,
    })
  }

  // 7. LIVE (green) default state
  const ageSuffix =
    feedAgeSec !== null && feedAgeSec !== undefined ? ` - ${Math.round(feedAgeSec)}s` : ''
  const liveLabel =
    feed?.rest_fallback_active
      ? `Live${ageSuffix} (REST)`
      : wsState === 'reconnecting'
      ? 'Reconnecting'
      : `Live${ageSuffix}`

  const latencyDetail =
    latAvgMs !== null && latAvgMs !== undefined
      ? `Avg ${Math.round(latAvgMs)}ms · p95 ${Math.round(latP95Ms ?? latAvgMs)}ms`
      : 'Streaming live market updates'

  const liveEntry = {
    id: 'LIVE',
    tone: wsState === 'reconnecting' ? 'gray' : 'green',
    shortLabel: liveLabel,
    title: wsState === 'reconnecting' ? 'Reconnecting Feed' : 'Live Feed',
    detail: feed?.rest_fallback_active ? `REST fallback active · ${latencyDetail}` : latencyDetail,
    endsAt: null,
    pausesEngine: false,
  }

  const isStandby = String(instanceInfo?.effective_role || '').toLowerCase() === 'standby'
  const primary = reasons[0] || liveEntry
  const extraCount = reasons.length > 1 ? reasons.length - 1 : 0
  const showLatencyInline = primary.id === 'LIVE' && wsState === 'live' && latP95Ms !== null && latP95Ms !== undefined
  const anyPauses = reasons.some((r) => r.pausesEngine)

  const brandSubtitle = isStandby ? 'Standby' : anyPauses ? 'Paused' : testMode ? 'Test mode' : 'Scanning'

  const tooltipLines = reasons.length > 0
    ? reasons.map((r) => `${r.title}: ${r.detail}`)
    : [`${liveEntry.title}: ${liveEntry.detail}`]
  if (instanceInfo?.name) {
    tooltipLines.push(`Instance: ${instanceInfo.name} (${instanceInfo.effective_role || 'primary'})`)
  }
  if (stateSource) {
    tooltipLines.push(`State source: ${stateSource}`)
  }
  if (reasons.length > 0 && latP95Ms !== null && latP95Ms !== undefined) {
    tooltipLines.push(`Feed: Age ${feedAgeSec ?? 0}s · p95 ${Math.round(latP95Ms)}ms`)
  }

  return {
    primary,
    reasons: reasons.length > 0 ? reasons : [liveEntry],
    extraCount,
    showLatencyInline,
    isStandby,
    p95Text: latP95Ms !== null && latP95Ms !== undefined ? `p95 ${Math.round(latP95Ms)}ms` : null,
    avgText: latAvgMs !== null && latAvgMs !== undefined ? `avg ${Math.round(latAvgMs)}ms` : null,
    ageText: feedAgeSec !== null && feedAgeSec !== undefined ? `${Math.round(feedAgeSec)}s` : null,
    brandSubtitle,
    tooltipText: tooltipLines.join(' | '),
  }
}

function SegmentedTabs({ tabs, activeTab, onTab, counts = {}, stacked = false }) {
  const n = tabs.length
  const idx = Math.max(0, tabs.findIndex((t) => t.id === activeTab))
  return (
    <div
      className={`relative inline-grid min-w-full p-1 rounded-[12px] bg-[var(--surface-2)] border border-[var(--border)] items-stretch ${
        stacked ? 'min-h-[54px] rounded-[16px]' : 'h-[40px]'
      }`}
      style={{ gridTemplateColumns: `repeat(${n}, minmax(max-content, 1fr))` }}
    >
      <span
        aria-hidden="true"
        className={`absolute top-1 bottom-1 left-1 bg-[var(--surface)] border border-[var(--border)] shadow-[var(--shadow-sm,0_1px_2px_rgba(0,0,0,0.08))] transition-transform duration-300 ease-out motion-reduce:transition-none ${
          stacked ? 'rounded-[12px]' : 'rounded-[8px]'
        }`}
        style={{ width: `calc((100% - 8px) / ${n})`, transform: `translateX(${idx * 100}%)` }}
      />
      {tabs.map((tab) => {
        const active = tab.id === activeTab
        const count = counts[tab.id]
        return (
          <button
            key={tab.id}
            type="button"
            onClick={() => onTab(tab.id)}
            aria-current={active ? 'page' : undefined}
            aria-label={tab.label}
            title={tab.label}
            className={`relative z-10 h-full px-2.5 inline-flex items-center justify-center cursor-pointer transition-colors whitespace-nowrap shrink-0 font-medium focus-visible:outline-2 focus-visible:outline-[var(--primary)] ${
              stacked
                ? 'flex-col gap-0.5 rounded-[12px] text-[0.6875rem] min-h-[44px]'
                : 'gap-1.5 rounded-[8px] px-3 text-[0.8125rem]'
            } ${active ? 'text-[var(--primary)]' : 'text-[var(--text-muted)] hover:text-[var(--text)]'}`}
          >
            <span className="relative inline-flex items-center justify-center">
              <TabIcon id={tab.id} />
              {stacked && count > 0 && (
                <span className="ml-1 font-mono tabular-nums text-[0.625rem] rounded-full px-1 bg-[var(--primary)]/12 leading-tight">
                  {count}
                </span>
              )}
            </span>
            <span className={stacked ? 'whitespace-nowrap' : 'cta-tab-label-desktop whitespace-nowrap'}>
              {stacked ? tab.short || tab.label : tab.label}
            </span>
            {!stacked && count > 0 && (
              <span className="font-mono tabular-nums text-[0.6875rem] rounded-full px-1.5 bg-[var(--primary)]/12">
                {count}
              </span>
            )}
          </button>
        )
      })}
    </div>
  )
}

export default function Navbar({
  tabs,
  activeTab,
  onTab,
  counts,
  priceValue = null,
  priceText,
  wsState = 'live',
  feed = null,
  feedIsStale = false,
  feedAgeSec = null,
  latAvgMs = null,
  latP95Ms = null,
  pauseState = null,
  eventWindow = null,
  shockState = null,
  testMode = false,
  instanceInfo = null,
  stateSource = null,
  onScan,
  scanning = false,
  onTestTelegram,
  testingTg = false,
  isDark = false,
  onToggleTheme,
  previewMode = false,
}) {
  const [menuOpen, setMenuOpen] = useState(false)
  const [statusOpen, setStatusOpen] = useState(false)
  const [fadeLeft, setFadeLeft] = useState(false)
  const [fadeRight, setFadeRight] = useState(false)

  const statusWrapRef = useRef(null)
  const menuWrapRef = useRef(null)
  const headerRef = useRef(null)
  const navScrollRef = useRef(null)

  const closeMenu = useCallback(() => setMenuOpen(false), [])
  const closeStatus = useCallback(() => setStatusOpen(false), [])
  useDismiss(menuWrapRef, menuOpen, closeMenu)
  useDismiss(statusWrapRef, statusOpen, closeStatus)

  // Measure real sticky header height into --header-h
  useEffect(() => {
    if (previewMode) return undefined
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
  }, [previewMode])

  // Track horizontal overflow on <= 900px scrollable tab bar for edge fades
  const syncNavFade = useCallback(() => {
    const el = navScrollRef.current
    if (!el) return
    const maxScroll = el.scrollWidth - el.clientWidth
    if (maxScroll <= 2) {
      setFadeLeft(false)
      setFadeRight(false)
      return
    }
    setFadeLeft(el.scrollLeft > 4)
    setFadeRight(el.scrollLeft < maxScroll - 4)
  }, [])

  useEffect(() => {
    syncNavFade()
    const el = navScrollRef.current
    if (!el) return undefined
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', syncNavFade)
      return () => window.removeEventListener('resize', syncNavFade)
    }
    const obs = new ResizeObserver(syncNavFade)
    obs.observe(el)
    return () => obs.disconnect()
  }, [syncNavFade, tabs, counts])

  const resolved = useMemo(
    () =>
      resolveNavbarStatus({
        feedIsStale,
        feedAgeSec,
        latAvgMs,
        latP95Ms,
        wsState,
        feed,
        shockState,
        eventWindow,
        pauseState,
        testMode,
        instanceInfo,
        stateSource,
      }),
    [feedIsStale, feedAgeSec, latAvgMs, latP95Ms, wsState, feed, shockState, eventWindow, pauseState, testMode, instanceInfo, stateSource]
  )

  const toneStyle = TONE_STYLES[resolved.primary.tone] || TONE_STYLES.green
  const compactPrice = priceValue && Number(priceValue) > 0 ? compactMoney(priceValue) : priceText

  const menuItem =
    'w-full min-h-[44px] text-left rounded-[8px] px-3 text-[0.875rem] font-medium text-[var(--text)] hover:bg-[var(--surface-2)] disabled:opacity-50 cursor-pointer'

  return (
    <>
      <header
        ref={headerRef}
        className={previewMode ? 'bg-[var(--header-bg,var(--bg))] border-b border-[var(--border)]' : 'cta-header'}
      >
        <div className="cta-container cta-header-inner">
          {/* Left: Brand block (Logo + Complete Trade Auto + short status word) */}
          <div className="cta-header-brand flex items-center gap-2.5">
            <LogoMark />
            <div className="min-w-0 leading-tight">
              <div className="text-[0.9375rem] font-semibold truncate text-[var(--text)]">
                Complete Trade Auto
              </div>
              <div className="cta-brand-subtitle text-[0.75rem] text-[var(--text-muted)] truncate">
                {resolved.brandSubtitle}
              </div>
            </div>
          </div>

          {/* Center: Pure 4-tab pill (desktop > 900px) */}
          <nav aria-label="Dashboard sections" className="cta-header-nav">
            <SegmentedTabs tabs={tabs} activeTab={activeTab} onTab={onTab} counts={counts} />
          </nav>

          {/* Right: Uniform 40px action cluster (Price, 1 Status Pill, Scan now, Menu) */}
          <div className="cta-header-actions">
            {/* Price Pill */}
            <span className="cta-pill-ctrl cta-price-pill inline-flex items-center rounded-full px-3.5 bg-[var(--surface-2)] border border-[var(--border)] font-mono tabular-nums text-[0.8125rem] font-semibold whitespace-nowrap shrink-0">
              <span className="cta-price-full">{priceText}</span>
              <span className="cta-price-compact">{compactPrice}</span>
            </span>

            {/* Single Source-of-Truth Status Pill + Clickable Popover */}
            <div className="relative shrink-0" ref={statusWrapRef}>
              <button
                type="button"
                onClick={() => {
                  setMenuOpen(false)
                  setStatusOpen((v) => !v)
                }}
                aria-live="polite"
                aria-haspopup="dialog"
                aria-expanded={statusOpen}
                aria-label={resolved.tooltipText}
                title={resolved.tooltipText}
                className={`cta-status-pill border font-medium text-[0.75rem] cursor-pointer transition-colors ${toneStyle.pill}`}
              >
                <span
                  aria-hidden="true"
                  className="inline-block h-2 w-2 rounded-full shrink-0"
                  style={{ backgroundColor: toneStyle.dot }}
                />
                <span className="cta-status-text inline-flex items-center gap-1 min-w-0 font-mono tabular-nums">
                  <span className="cta-status-label">{resolved.primary.shortLabel}</span>
                  {resolved.showLatencyInline && resolved.p95Text && (
                    <span className="cta-live-p95 text-[var(--text-muted)] shrink-0">
                      · {resolved.p95Text}
                    </span>
                  )}
                </span>
                {resolved.extraCount > 0 && (
                  <span className="cta-status-count shrink-0 rounded-full px-1.5 py-0.5 text-[0.6875rem] leading-none font-mono font-semibold bg-[var(--surface)]/80 border border-current/25">
                    +{resolved.extraCount}
                  </span>
                )}
              </button>

              {statusOpen && (
                <div
                  role="dialog"
                  aria-label="Active status details"
                  className="absolute right-0 top-12 w-72 max-w-[calc(100vw-2rem)] rounded-[14px] border border-[var(--border)] bg-[var(--surface)] shadow-[var(--shadow-md)] p-3 z-50 space-y-2.5"
                >
                  <div className="flex items-center justify-between gap-2 pb-2 border-b border-[var(--border)]">
                    <span className="text-[0.75rem] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      {resolved.reasons.length > 1 ? `Active states (${resolved.reasons.length})` : 'Engine status'}
                    </span>
                    <button
                      type="button"
                      onClick={closeStatus}
                      aria-label="Close status details"
                      className="rounded-[6px] px-2 py-0.5 text-[0.75rem] font-mono text-[var(--text-muted)] hover:bg-[var(--surface-2)] hover:text-[var(--text)] cursor-pointer"
                    >
                      Esc
                    </button>
                  </div>

                  <ul className="space-y-2">
                    {resolved.reasons.map((item) => {
                      const itemStyle = TONE_STYLES[item.tone] || TONE_STYLES.green
                      return (
                        <li
                          key={item.id}
                          className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)]/60 p-2 space-y-1 text-[0.75rem]"
                        >
                          <div className="flex items-center gap-2 font-semibold text-[var(--text)]">
                            <span
                              aria-hidden="true"
                              className="inline-block h-2 w-2 rounded-full shrink-0"
                              style={{ backgroundColor: itemStyle.dot }}
                            />
                            <span className="truncate">{item.title}</span>
                          </div>
                          <div className="text-[var(--text-muted)] leading-snug break-words">
                            {item.detail}
                          </div>
                          {item.endsAt && (
                            <div className="font-mono text-[0.6875rem] text-[var(--text-muted)]">
                              {item.endsAt}
                            </div>
                          )}
                        </li>
                      )
                    })}
                  </ul>

                  {(resolved.ageText || resolved.p95Text) && (
                    <div className="pt-2 border-t border-[var(--border)] flex items-center justify-between gap-2 font-mono tabular-nums text-[0.6875rem] text-[var(--text-muted)]">
                      <span>Feed age: {resolved.ageText || '—'}</span>
                      <span>
                        {[resolved.avgText, resolved.p95Text].filter(Boolean).join(' · ') || 'No ticks'}
                      </span>
                    </div>
                  )}

                  {(instanceInfo || stateSource) && (
                    <div className="pt-2 border-t border-[var(--border)] space-y-1 font-mono tabular-nums text-[0.6875rem] text-[var(--text-muted)]">
                      {instanceInfo && (
                        <div className="flex items-center justify-between gap-2">
                          <span>Instance</span>
                          <span className="text-[var(--text)] truncate" title={instanceInfo.name}>
                            {instanceInfo.name} ({String(instanceInfo.effective_role || 'primary').toUpperCase()})
                          </span>
                        </div>
                      )}
                      {instanceInfo?.lock_holder && (
                        <div className="flex items-center justify-between gap-2">
                          <span>Writer lock</span>
                          <span className="truncate">
                            {instanceInfo.lock_holder}
                            {instanceInfo.heartbeat_age_sec !== null && instanceInfo.heartbeat_age_sec !== undefined
                              ? ` (${instanceInfo.heartbeat_age_sec}s)`
                              : ''}
                          </span>
                        </div>
                      )}
                      {stateSource && (
                        <div className="flex items-center justify-between gap-2">
                          <span>Source</span>
                          <span>state source: {stateSource}</span>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Scan now */}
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

            {/* Menu "..." */}
            <div className="relative shrink-0" ref={menuWrapRef}>
              <button
                type="button"
                onClick={() => {
                  setStatusOpen(false)
                  setMenuOpen((v) => !v)
                }}
                aria-label="Open menu"
                aria-haspopup="menu"
                aria-expanded={menuOpen}
                className="cta-pill-ctrl w-[40px] min-w-[40px] rounded-[10px] border border-[var(--border)] bg-[var(--surface)] hover:bg-[var(--surface-2)] grid place-items-center cursor-pointer"
              >
                <svg viewBox="0 0 20 20" className="w-5 h-5" fill="currentColor" aria-hidden="true">
                  <circle cx="4" cy="10" r="1.6" /><circle cx="10" cy="10" r="1.6" /><circle cx="16" cy="10" r="1.6" />
                </svg>
              </button>

              {menuOpen && (
                <div
                  role="menu"
                  className="absolute right-0 top-12 w-60 rounded-[14px] border border-[var(--border)] bg-[var(--surface)] shadow-[var(--shadow-md)] p-1.5 z-50"
                >
                  <button
                    role="menuitem"
                    type="button"
                    disabled={testingTg}
                    onClick={() => {
                      closeMenu()
                      if (onTestTelegram) onTestTelegram()
                    }}
                    className={menuItem}
                  >
                    {testingTg ? 'Sending…' : 'Test Telegram'}
                  </button>
                  <button
                    role="menuitem"
                    type="button"
                    onClick={() => {
                      closeMenu()
                      if (onToggleTheme) onToggleTheme()
                    }}
                    className={menuItem}
                  >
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

      {/* Mobile bottom navigation bar (<= 900px) */}
      <nav
        aria-label="Mobile navigation"
        className={`cta-mobile-bottom-nav ${
          previewMode
            ? 'mt-2 mx-3 mb-3 relative rounded-[16px] border border-[var(--border)] bg-[var(--surface)] shadow-[var(--shadow-sm)] overflow-hidden'
            : 'fixed inset-x-3 z-40 bottom-[calc(10px+env(safe-area-inset-bottom))] rounded-[16px] border border-[var(--border)] bg-[var(--surface)]/95 backdrop-blur-md shadow-[var(--shadow-md)] overflow-hidden'
        }`}
      >
        <div
          ref={navScrollRef}
          onScroll={syncNavFade}
          className="cta-header-nav-scroll no-scrollbar"
        >
          <SegmentedTabs tabs={tabs} activeTab={activeTab} onTab={onTab} counts={counts} stacked />
        </div>
        {fadeLeft && (
          <span
            aria-hidden="true"
            className="pointer-events-none absolute inset-y-0 left-0 w-5 bg-gradient-to-r from-[var(--surface)] to-transparent z-20"
          />
        )}
        {fadeRight && (
          <span
            aria-hidden="true"
            className="pointer-events-none absolute inset-y-0 right-0 w-5 bg-gradient-to-l from-[var(--surface)] to-transparent z-20"
          />
        )}
      </nav>
    </>
  )
}
