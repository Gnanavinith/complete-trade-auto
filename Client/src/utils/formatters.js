export const money = (v, decimals = 2) => {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return `$${Number(v).toLocaleString(undefined, { maximumFractionDigits: decimals })}`
}

export const compactMoney = (v) => {
  const num = Number(v)
  if (v === null || v === undefined || !Number.isFinite(num) || num <= 0) return '—'
  if (num >= 1_000_000) return `$${(num / 1_000_000).toFixed(2)}M`
  if (num >= 1_000) return `$${(num / 1_000).toFixed(1)}K`
  return `$${num.toFixed(0)}`
}

export const fmtR = (v) => {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  const n = Number(v)
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)}R`
}

export const fmtPct = (v, digits = 1) => {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return `${Number(v).toFixed(digits)}%`
}

export const fmtDuration = (secs) => {
  const s = Math.max(0, Math.round(Number(secs || 0)))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ${s % 60}s`
  const h = Math.floor(m / 60)
  return `${h}h ${m % 60}m`
}

export const fmtTimeUTC = (isoOrTs) => {
  if (!isoOrTs) return '—'
  try {
    const d = typeof isoOrTs === 'number' ? new Date(isoOrTs * 1000) : new Date(isoOrTs)
    if (Number.isNaN(d.getTime())) return '—'
    return d.toISOString().slice(0, 16).replace('T', ' ')
  } catch {
    return '—'
  }
}

export function statusMeta(st) {
  switch (st) {
    case 'PENDING_ENTRY':
      return { tone: 'info', label: 'Pending', glyph: '◷' }
    case 'ACTIVE':
      return { tone: 'primary', label: 'Active', glyph: '●' }
    case 'TP1_HIT':
    case 'TP2_HIT':
      return { tone: 'long', label: st === 'TP2_HIT' ? 'TP2 Hit' : 'TP1 Hit', glyph: '✓' }
    case 'SL_HIT':
      return { tone: 'short', label: 'SL Hit', glyph: '✕' }
    case 'EXPIRED':
      return { tone: 'muted', label: 'Expired', glyph: '—' }
    case 'INVALIDATED':
      return { tone: 'muted', label: 'Invalidated', glyph: '—' }
    case 'CANCELLED':
      return { tone: 'muted', label: 'Cancelled', glyph: '—' }
    default:
      return { tone: 'muted', label: st || 'Unknown', glyph: '•' }
  }
}

export function directionMeta(dir) {
  const up = String(dir || '').toUpperCase()
  if (up === 'LONG') return { label: '▲ LONG', tone: 'long', textClass: 'text-[var(--long-text)]' }
  if (up === 'SHORT') return { label: '▼ SHORT', tone: 'short', textClass: 'text-[var(--short-text)]' }
  return { label: up || '—', tone: 'muted', textClass: 'text-[var(--text-muted)]' }
}

export function downloadCSV(filename, rows) {
  if (!rows || !rows.length) return
  const cols = Object.keys(rows[0])
  const esc = (v) => `"${String(v ?? '').replace(/"/g, '""')}"`
  const csv = [
    cols.join(','),
    ...rows.map((r) => cols.map((c) => esc(r[c])).join(',')),
  ].join('\n')
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }))
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
}
