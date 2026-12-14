export default function Select({ label, value, onChange, options }) {
  return (
    <label className="flex flex-col gap-1 font-mono text-[0.6875rem] uppercase tracking-wider text-[var(--text-muted)]">
      {label}
      <select
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="min-h-[40px] rounded-[8px] bg-[var(--surface)] border border-[var(--border)] text-[var(--text)] normal-case tracking-normal text-[0.8125rem] px-2.5 py-1.5 min-w-[110px] cursor-pointer"
      >
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    </label>
  )
}

