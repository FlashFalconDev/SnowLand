// 單板／雙板標籤：代客訂課連結與排課月曆共用。
export type Discipline = 'snowboard' | 'ski' | 'unknown'

export const DISCIPLINE_LABEL: Record<Discipline, string> = { snowboard: '單板', ski: '雙板', unknown: '未分類' }
const DISCIPLINE_SHORT: Record<Discipline, string> = { snowboard: '單', ski: '雙', unknown: '?' }
const DISCIPLINE_CLASS: Record<Discipline, string> = {
  snowboard: 'border-sky-300 bg-sky-50 text-sky-800 dark:border-sky-700 dark:bg-sky-900/30 dark:text-sky-200',
  ski: 'border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-900/30 dark:text-emerald-200',
  unknown: 'border-gray-300 bg-gray-50 text-gray-600 dark:border-gray-600 dark:bg-gray-800 dark:text-gray-300',
}

// Same words as the backend report_discipline (API/coach_workload.py); unknown stays unknown.
export function disciplineFromText(...texts: (string | null | undefined)[]): Discipline {
  const text = texts.map(value => value || '').join(' ').toLowerCase()
  if (text.includes('單板') || text.includes('snowboard')) return 'snowboard'
  if (text.includes('雙板') || /(^|[^a-z])ski([^a-z]|$)/.test(text)) return 'ski'
  return 'unknown'
}

export function toDiscipline(value: string | null | undefined): Discipline {
  return value === 'snowboard' || value === 'ski' ? value : 'unknown'
}

export function DisciplineBadge({ discipline, compact = false }: { discipline: Discipline; compact?: boolean }) {
  const label = DISCIPLINE_LABEL[discipline]
  return (
    <span
      title={label}
      aria-label={compact ? label : undefined}
      className={`inline-flex shrink-0 items-center rounded border px-1 text-[10px] font-semibold leading-4 ${DISCIPLINE_CLASS[discipline]}`}
    >
      {compact ? DISCIPLINE_SHORT[discipline] : label}
    </span>
  )
}
