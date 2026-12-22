export function LogoMark() {
  return (
    <svg viewBox="0 0 32 32" className="w-7 h-7 shrink-0" aria-hidden="true">
      <defs>
        <linearGradient id="cta-mark-grad" x1="2" y1="2" x2="30" y2="30" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="var(--primary)" />
          <stop offset="100%" stopColor="#193EC2" />
        </linearGradient>
      </defs>
      <rect x="1" y="1" width="30" height="30" rx="8" fill="url(#cta-mark-grad)" />
      <rect x="1.5" y="1.5" width="29" height="29" rx="7.5" fill="none" stroke="#FFFFFF" strokeOpacity="0.18" />
      <line x1="6" y1="20.5" x2="26" y2="20.5" stroke="#FFFFFF" strokeOpacity="0.25" strokeWidth="1.2" strokeDasharray="2 2" strokeLinecap="round" />
      <path d="M6.5 22 L12.2 15.6 L15.8 18.8 L22.8 10.6" fill="none" stroke="#FFFFFF" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />
      <circle cx="23.2" cy="10.2" r="2.6" fill="var(--long)" stroke="#FFFFFF" strokeWidth="1.2" />
    </svg>
  )
}

export function TabIcon({ id }) {
  const cls = 'w-4 h-4'
  if (id === 'overview') {
    return (
      <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.75" className={cls} aria-hidden="true">
        <rect x="3" y="3" width="6" height="6" rx="1.5" />
        <rect x="11" y="3" width="6" height="6" rx="1.5" />
        <rect x="3" y="11" width="6" height="6" rx="1.5" />
        <rect x="11" y="11" width="6" height="6" rx="1.5" />
      </svg>
    )
  }
  if (id === 'signals') {
    return (
      <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.75" className={cls} aria-hidden="true">
        <path d="M4 6h12M4 10h12M4 14h8" strokeLinecap="round" />
      </svg>
    )
  }
  if (id === 'stats') {
    return (
      <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.75" className={cls} aria-hidden="true">
        <path d="M4 15V9M9 15V5M14 15v-3" strokeLinecap="round" />
      </svg>
    )
  }
  return (
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.75" className={cls} aria-hidden="true">
      <path d="M3 14.5 7.5 10l3.5 3 6-7" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}
