import { useEffect, useState } from 'react'
import Navbar from './Navbar.jsx'
import Card from './ui/Card.jsx'
import { money } from '../utils/formatters.js'

const DEMO_TABS = [
  { id: 'overview', label: 'Overview', short: 'Overview' },
  { id: 'signals', label: 'Signals', short: 'Signals' },
  { id: 'stats', label: 'Stats', short: 'Stats' },
  { id: 'research', label: 'Backtest & AI', short: 'Backtest' },
]

const SAMPLE_PRICE = 44812.5
const NOW_SEC = 1798020000

const SCENARIOS = [
  {
    key: 'live',
    heading: '1. LIVE (green) — Default scanning',
    description: 'Green dot, "Live - 0s" (plus p95 above 1280px), subtitle "Scanning".',
    props: {
      wsState: 'live',
      feedAgeSec: 0,
      latAvgMs: 18,
      latP95Ms: 42,
    },
  },
  {
    key: 'shock',
    heading: '2. VOLATILITY SHOCK (red)',
    description: 'Red dot, short text "Shock", triggers & cooldown end time in popover, subtitle "Paused".',
    props: {
      wsState: 'live',
      feedAgeSec: 1,
      latAvgMs: 21,
      latP95Ms: 46,
      shockState: {
        active: true,
        triggers: ['Range 3.6× ATR(14)', '1h OI +6.4%'],
        cooldown_until_ts: NOW_SEC + 7200,
      },
      pauseState: {
        paused: true,
        reason_code: 'VOLATILITY_SHOCK',
        label: 'Paused: Volatility Shock',
      },
    },
  },
  {
    key: 'event',
    heading: '3. EVENT WINDOW (amber)',
    description: 'Amber dot, short text "Event", active FOMC/CPI window details & end time in popover.',
    props: {
      wsState: 'live',
      feedAgeSec: 0,
      latAvgMs: 19,
      latP95Ms: 39,
      eventWindow: {
        in_window: true,
        action: 'BLOCK',
        window_end_ts: NOW_SEC + 5400,
        primary_event: {
          type: 'FOMC',
          label: 'FOMC Rate Decision',
          minutes_after: 120,
        },
      },
      pauseState: {
        paused: true,
        reason_code: 'EVENT_BLOCK',
        label: 'Paused: Event Window',
      },
    },
  },
  {
    key: 'loss_guard',
    heading: '4. LOSS GUARD / DAILY LOSS (amber)',
    description: 'Amber dot, short text "Daily loss" or "Loss guard", subtitle "Paused".',
    props: {
      wsState: 'live',
      feedAgeSec: 2,
      pauseState: {
        paused: true,
        reason_code: 'PAUSED_DAILY_LOSS',
        label: 'Paused: Daily Loss',
        detail: 'Daily loss cap (-3.0%) reached for current UTC day',
      },
    },
  },
  {
    key: 'test_mode',
    heading: '5. TEST MODE (orange)',
    description: 'Orange dot, short text "Test", subtitle "Test mode".',
    props: {
      wsState: 'live',
      feedAgeSec: 1,
      testMode: true,
    },
  },
  {
    key: 'manual_pause',
    heading: '6. MANUAL PAUSE (gray)',
    description: 'Gray dot, short text "Paused", shows who paused it and when in popover, subtitle "Paused".',
    props: {
      wsState: 'live',
      feedAgeSec: 0,
      stateSource: 'database',
      instanceInfo: { name: 'render-primary', effective_role: 'primary', lock_holder: 'render-primary', heartbeat_age_sec: 3 },
      pauseState: {
        paused: true,
        reason_code: 'PAUSED_MANUAL',
        label: 'Paused: Manual',
        by: 'ops@vinith',
        at: NOW_SEC - 1200,
        note: 'Holiday maintenance',
      },
    },
  },
  {
    key: 'standby',
    heading: '9. STANDBY INSTANCE (non-primary mirroring DB)',
    description: 'Brand subtitle shows "Standby"; popover displays instance role, writer lock holder, and "state source: database".',
    props: {
      wsState: 'live',
      feedAgeSec: 0,
      latAvgMs: 19,
      latP95Ms: 41,
      stateSource: 'database',
      instanceInfo: { name: 'local-standby', effective_role: 'standby', lock_holder: 'render-primary', heartbeat_age_sec: 4 },
    },
  },
  {
    key: 'stale_feed',
    heading: '7. STALE FEED (red — highest priority)',
    description: 'Red dot, short text "Stale feed", subtitle "Paused".',
    props: {
      wsState: 'live',
      feedIsStale: true,
      feedAgeSec: 14,
      pauseState: {
        paused: true,
        reason_code: 'STALE_FEED',
        label: 'Paused: Stale Feed',
      },
    },
  },
  {
    key: 'multi_three',
    heading: '8. MULTI-REASON (3 Active States: Shock + Event + Loss Guard)',
    description: 'Displays highest-priority "Shock" plus "+2" chip; click pill to open Escape-dismissable popover listing all 3 reasons.',
    props: {
      wsState: 'live',
      feedAgeSec: 1,
      latAvgMs: 24,
      latP95Ms: 58,
      shockState: {
        active: true,
        triggers: ['Range 3.4× ATR(14)', '4-bar move 2.5%', '1h OI +5.8%'],
        cooldown_until_ts: NOW_SEC + 5400,
      },
      eventWindow: {
        in_window: true,
        action: 'BLOCK',
        window_end_ts: NOW_SEC + 3600,
        primary_event: {
          type: 'CPI',
          label: 'US CPI Release (08:30 ET)',
        },
      },
      pauseState: {
        paused: true,
        reason_code: 'PAUSED_LOSS_STREAK',
        label: 'Consecutive loss cooldown (2 SL hits)',
      },
    },
  },
]

export default function NavbarDevPage() {
  const [activeTab, setActiveTab] = useState('overview')
  const [isDark, setIsDark] = useState(() => {
    if (typeof document !== 'undefined') {
      return document.documentElement.getAttribute('data-theme') === 'dark'
    }
    return false
  })
  const [selectedKey, setSelectedKey] = useState('multi_three')

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', isDark ? 'dark' : 'light')
  }, [isDark])

  const pinnedScenario = SCENARIOS.find((s) => s.key === selectedKey) || SCENARIOS[0]

  return (
    <div className="min-h-[100dvh] bg-[var(--bg)] text-[var(--text)] pb-24 min-[901px]:pb-12">
      {/* Live sticky navbar preview controlled by scenario switcher */}
      <Navbar
        tabs={DEMO_TABS}
        activeTab={activeTab}
        onTab={setActiveTab}
        counts={{ signals: 14 }}
        priceValue={SAMPLE_PRICE}
        priceText={money(SAMPLE_PRICE)}
        onScan={() => {}}
        onTestTelegram={() => {}}
        isDark={isDark}
        onToggleTheme={() => setIsDark((d) => !d)}
        {...pinnedScenario.props}
      />

      <main className="cta-container cta-main space-y-6">
        <Card className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] pb-3">
            <div className="min-w-0">
              <h1 className="text-[1.25rem] font-semibold text-[var(--text)]">
                Navbar State Review (/dev/navbar)
              </h1>
              <p className="text-[0.8125rem] text-[var(--text-muted)]">
                Switch the sticky top navbar state or inspect all 8 status states stacked below. Click any status pill to open its detail popover (press Escape to dismiss).
              </p>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <button
                type="button"
                onClick={() => setIsDark((d) => !d)}
                className="min-h-[40px] rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] px-3 text-[0.8125rem] font-medium cursor-pointer"
              >
                {isDark ? 'Switch to Light' : 'Switch to Dark'}
              </button>
              <a
                href="/"
                className="min-h-[40px] inline-flex items-center rounded-[8px] bg-[var(--primary)] text-[var(--primary-fg)] px-3.5 text-[0.8125rem] font-medium"
              >
                Back to Dashboard
              </a>
            </div>
          </div>

          <div className="flex flex-wrap gap-2">
            {SCENARIOS.map((sc) => (
              <button
                key={sc.key}
                type="button"
                onClick={() => setSelectedKey(sc.key)}
                className={`min-h-[40px] rounded-[8px] border px-3 text-[0.75rem] font-mono cursor-pointer transition-colors ${
                  selectedKey === sc.key
                    ? 'border-[var(--primary)] bg-[var(--primary)]/12 text-[var(--primary)] font-semibold'
                    : 'border-[var(--border)] bg-[var(--surface-2)] text-[var(--text-muted)] hover:text-[var(--text)]'
                }`}
              >
                {sc.key}
              </button>
            ))}
          </div>
        </Card>

        <div className="space-y-5">
          {SCENARIOS.map((sc) => (
            <section
              key={sc.key}
              className="rounded-[12px] border border-[var(--border)] bg-[var(--surface)] overflow-visible shadow-[var(--shadow-sm)]"
            >
              <div className="px-4 py-3 border-b border-[var(--border)] flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-[0.9375rem] font-semibold text-[var(--text)]">{sc.heading}</h2>
                <span className="text-[0.75rem] text-[var(--text-muted)]">{sc.description}</span>
              </div>
              <Navbar
                previewMode
                tabs={DEMO_TABS}
                activeTab={activeTab}
                onTab={setActiveTab}
                counts={{ signals: 14 }}
                priceValue={SAMPLE_PRICE}
                priceText={money(SAMPLE_PRICE)}
                onScan={() => {}}
                onTestTelegram={() => {}}
                isDark={isDark}
                onToggleTheme={() => setIsDark((d) => !d)}
                {...sc.props}
              />
            </section>
          ))}
        </div>
      </main>
    </div>
  )
}
