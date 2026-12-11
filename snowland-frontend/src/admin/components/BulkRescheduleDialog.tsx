import type { BulkRescheduleOrderResult, BulkRescheduleResponse } from '../api/orders'
import { useAdminDialog } from '../hooks/useAdminDialog'
import { BULK_RESCHEDULE_CONFIRM_LINES, BULK_RESCHEDULE_OUTCOME_LABEL, retryableOrderIds } from '../bulkReschedule'

const OUTCOME_CLASS = {
  rescheduled: 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-200',
  kept: 'bg-amber-100 text-amber-900 dark:bg-amber-900/40 dark:text-amber-100',
  skipped: 'bg-gray-100 text-gray-700 dark:bg-gray-700 dark:text-gray-200',
} as const

function coachName(coach: { name: string } | null) {
  return coach?.name || '未指派'
}

function OrderResultRow({ row, busy, onRetry }: {
  row: BulkRescheduleOrderResult
  busy: boolean
  onRetry: (orderIds: number[]) => void
}) {
  return (
    <li className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-sm">{row.order_number || `訂單 #${row.order_id}`}</span>
        <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${OUTCOME_CLASS[row.outcome]}`}>{BULK_RESCHEDULE_OUTCOME_LABEL[row.outcome]}</span>
        {row.outcome === 'kept' && <button type="button" disabled={busy} onClick={() => onRetry([row.order_id])}
          className="ml-auto min-h-9 rounded-lg border border-gray-300 px-3 text-xs dark:border-gray-600 disabled:opacity-50">再試一次</button>}
      </div>
      <p className="mt-1 text-xs text-gray-600 dark:text-gray-300">{row.message}</p>
      {row.reservations.length > 0 && <ul className="mt-2 space-y-1 text-xs">
        {row.reservations.map(lesson => (
          <li key={lesson.reservation_id} className="flex flex-wrap gap-x-2">
            <span>預約 #{lesson.reservation_id}</span>
            <span>{BULK_RESCHEDULE_OUTCOME_LABEL[lesson.outcome]}</span>
            <span>
              {lesson.outcome === 'rescheduled'
                ? `${coachName(lesson.previous_coach)} → ${coachName(lesson.coach)}`
                : `教練：${coachName(lesson.coach)}`}
            </span>
            {lesson.outcome !== 'rescheduled' && <span className="text-gray-500 dark:text-gray-400">{lesson.message}</span>}
          </li>
        ))}
      </ul>}
    </li>
  )
}

/** 批次（或單筆）改回自動排課：確認 → 送出一次 → 顯示結果。失敗只提供使用者自己按的「再試一次」。 */
export default function BulkRescheduleDialog({ count, busy, error, result, onConfirm, onRetry, onClose }: {
  count: number
  busy: boolean
  error: string | null
  result: BulkRescheduleResponse | null
  onConfirm: () => void
  onRetry: (orderIds: number[]) => void
  onClose: () => void
}) {
  const dialog = useAdminDialog(true, busy, onClose)
  const retryIds = result ? retryableOrderIds(result.results) : []
  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 p-4">
      <section ref={node => { dialog.current = node }} role="dialog" aria-modal="true" aria-labelledby="bulk-reschedule-title"
        aria-busy={busy} tabIndex={-1}
        className="flex max-h-[90dvh] w-full max-w-2xl flex-col rounded-xl bg-white text-gray-900 shadow-xl outline-none dark:bg-gray-800 dark:text-gray-100">
        <h3 id="bulk-reschedule-title" className="border-b border-gray-200 px-5 py-4 font-semibold dark:border-gray-700">
          {result ? '改回自動排課結果' : `改回自動排課（${count} 張訂單）`}
        </h3>
        <div className="space-y-3 overflow-y-auto p-5 text-sm">
          {!result && <ul className="list-disc space-y-1 pl-5 leading-6">
            {BULK_RESCHEDULE_CONFIRM_LINES.map(line => <li key={line}>{line}</li>)}
          </ul>}
          {error && <p role="alert" className="rounded-lg bg-red-50 p-3 text-red-700 dark:bg-red-950 dark:text-red-200">{error}</p>}
          {result && <>
            <p>已排 {result.summary.rescheduled} 張・保持原教練 {result.summary.kept} 張・跳過 {result.summary.skipped} 張</p>
            <ul className="space-y-2">
              {result.results.map(row => <OrderResultRow key={row.order_id} row={row} busy={busy} onRetry={onRetry} />)}
            </ul>
          </>}
        </div>
        <div className="flex flex-wrap justify-end gap-2 border-t border-gray-200 p-4 text-sm dark:border-gray-700">
          {result && retryIds.length > 1 && <button type="button" disabled={busy} onClick={() => onRetry(retryIds)}
            className="min-h-11 rounded-lg border border-gray-300 px-3 dark:border-gray-600 disabled:opacity-50">保持原教練的 {retryIds.length} 張再試一次</button>}
          <button type="button" disabled={busy} onClick={onClose} className="min-h-11 rounded-lg border border-gray-300 px-3 dark:border-gray-600">{result ? '關閉' : '取消'}</button>
          {!result && <button type="button" disabled={busy || count === 0} onClick={onConfirm}
            className="min-h-11 rounded-lg bg-purple-700 px-3 font-medium text-white disabled:opacity-50">
            {busy ? '排課中…' : error ? '再試一次' : '確認改回自動排課'}
          </button>}
        </div>
      </section>
    </div>
  )
}
