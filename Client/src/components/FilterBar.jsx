export default function FilterBar({ children, shown, total, onClear, onExport }) {
  return (
    <div className="flex flex-col sm:flex-row sm:flex-wrap items-stretch sm:items-end gap-3 rounded-[10px] border border-[var(--border)] bg-[var(--surface-2)]/60 p-3">
      <div className="flex flex-wrap items-end gap-2.5 sm:gap-3">
        {children}
      </div>
      <div className="w-full sm:w-auto sm:ml-auto flex items-center justify-between sm:justify-end gap-2 pt-2 sm:pt-0 border-t sm:border-t-0 border-[var(--border)] font-mono tabular-nums text-[0.75rem] text-[var(--text-muted)]">
        <span className="whitespace-nowrap">
          Showing {shown} of {total}
        </span>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={onClear}
            className="min-h-[40px] rounded-[8px] border border-[var(--border)] bg-[var(--surface)] text-[var(--text)] px-3 py-1.5 hover:bg-[var(--surface-2)] cursor-pointer"
          >
            Clear
          </button>
          <button
            type="button"
            onClick={onExport}
            disabled={!shown}
            className="min-h-[40px] rounded-[8px] border border-[var(--border)] bg-[var(--surface)] text-[var(--text)] px-3 py-1.5 hover:bg-[var(--surface-2)] disabled:opacity-40 cursor-pointer"
          >
            Export CSV
          </button>
        </div>
      </div>
    </div>
  )
}
