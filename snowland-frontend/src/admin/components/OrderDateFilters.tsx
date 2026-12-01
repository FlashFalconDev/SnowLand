import type { OrderListFilters } from '../orderListFilters'

export default function OrderDateFilters({ filters, onChange }: {
  filters: OrderListFilters
  onChange: (updates: Partial<OrderListFilters>) => void
}) {
  const fieldClass = 'block min-h-11 rounded-lg border border-gray-300 bg-white px-2 dark:border-gray-600 dark:bg-gray-800'
  return (
    <fieldset aria-label="訂單列表篩選" className="mt-3 flex flex-wrap items-end gap-3 text-sm dark:text-gray-100">
      <label>日期依據
        <select aria-label="日期依據" className={fieldClass} value={filters.date_basis} onChange={event => onChange({ date_basis: event.target.value })}>
          <option value="created">下單日期</option>
          <option value="lesson">上課日期</option>
        </select>
      </label>
      <label>開始日期
        <input className={fieldClass} type="date" value={filters.start} onChange={event => onChange({ start: event.target.value })} />
      </label>
      <label>結束日期
        <input className={fieldClass} type="date" value={filters.end} onChange={event => onChange({ end: event.target.value })} />
      </label>
      <label className="flex min-h-11 items-center gap-2">
        <input type="checkbox" checked={filters.unassigned_coach === '1'}
          onChange={event => onChange({ unassigned_coach: event.target.checked ? '1' : '' })} />
        只看未指派教練
      </label>
      {(filters.start || filters.end) && (
        <button type="button" className="min-h-11 px-2 text-violet-700 dark:text-violet-300"
          onClick={() => onChange({ start: '', end: '' })}>清除日期</button>
      )}
    </fieldset>
  )
}
