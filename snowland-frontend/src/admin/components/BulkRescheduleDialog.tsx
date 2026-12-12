import type {
  BulkRescheduleOrderResult, BulkReschedulePreview, BulkReschedulePreviewOrder, BulkRescheduleResponse,
} from '../api/orders'
import { useAdminDialog } from '../hooks/useAdminDialog'
import {
  BULK_RESCHEDULE_ACTION_LABEL, BULK_RESCHEDULE_CONFIRM_LINES, BULK_RESCHEDULE_OUTCOME_LABEL, lessonLabel, retryableOrderIds,
} from '../bulkReschedule'

const OUTCOME_CLASS = {
  rescheduled: 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-200',
  kept: 'bg-amber-100 text-amber-900 dark:bg-amber-900/40 dark:text-amber-100',
  skipped: 'bg-gray-100 text-gray-700 dark:bg-gray-700 dark:text-gray-200',
} as const

const ACTION_CLASS = {
  release: 'bg-purple-100 text-purple-900 dark:bg-purple-900/40 dark:text-purple-100',
  schedule: 'bg-blue-100 text-blue-900 dark:bg-blue-900/40 dark:text-blue-100',
  skip: 'bg-gray-100 text-gray-700 dark:bg-gray-700 dark:text-gray-200',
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

function PreviewOrderRow({ order }: { order: BulkReschedulePreviewOrder }) {
  return (
    <li className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <span className="font-mono text-sm">{order.order_number || `訂單 #${order.order_id}`}</span>
      {order.message && <p className="mt-1 text-xs text-gray-600 dark:text-gray-300">{order.message}</p>}
      <ul className="mt-2 space-y-1 text-xs">
        {order.reservations.map(row => (
          <li key={row.reservation_id} className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className={`rounded-full px-2 py-0.5 font-medium ${ACTION_CLASS[row.action]}`}>{BULK_RESCHEDULE_ACTION_LABEL[row.action]}</span>
            <span>預約 #{row.reservation_id}</span>
            <span>目前教練：{coachName(row.coach)}</span>
            <span>{row.lessons.map(lessonLabel).join('、')}</span>
            {row.action === 'skip' && <span className="text-gray-500 dark:text-gray-400">{row.message}</span>}
          </li>
        ))}
      </ul>
    </li>
  )
}

/**
 * 批次（或單筆）改回自動排課：預覽這一批會動哪些單、哪些堂次 → 員工確認 → 執行這一批 → 顯示結果。
 * 依篩選全選時由後端分批（每批最多 50 張）；下一批要員工自己按「預覽下一批」。失敗只提供使用者自己按的「再試一次」。
 */
export default function BulkRescheduleDialog({
  selectionLabel, preview, previewBusy, previewError, releaseImportManual, busy, error, result,
  onReleaseChange, onRefreshPreview, onConfirm, onRetry, onNextBatch, onClose,
}: {
  selectionLabel: string
  preview: BulkReschedulePreview | null
  previewBusy: boolean
  previewError: string | null
  releaseImportManual: boolean
  busy: boolean
  error: string | null
  result: BulkRescheduleResponse | null
  onReleaseChange: (value: boolean) => void
  onRefreshPreview: () => void
  onConfirm: () => void
  onRetry: (orderIds: number[]) => void
  onNextBatch: () => void
  onClose: () => void
}) {
  const dialog = useAdminDialog(true, busy || previewBusy, onClose)
  const retryIds = result ? retryableOrderIds(result.results) : []
  const hasWork = Boolean(preview && preview.summary.orders_with_work > 0)
  // 結果或預覽任一邊還有下一批都能往下看；整批都被跳過時不能卡在第一批。
  const hasNextBatch = Boolean((result ?? preview)?.has_more)
  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 p-4">
      <section ref={node => { dialog.current = node }} role="dialog" aria-modal="true" aria-labelledby="bulk-reschedule-title"
        aria-busy={busy || previewBusy} tabIndex={-1}
        className="flex max-h-[90dvh] w-full max-w-2xl flex-col rounded-xl bg-white text-gray-900 shadow-xl outline-none dark:bg-gray-800 dark:text-gray-100">
        <h3 id="bulk-reschedule-title" className="border-b border-gray-200 px-5 py-4 font-semibold dark:border-gray-700">
          {result ? '改回自動排課結果' : `改回自動排課（${selectionLabel}）`}
        </h3>
        <div className="space-y-3 overflow-y-auto p-5 text-sm">
          {!result && <ul className="list-disc space-y-1 pl-5 leading-6">
            {BULK_RESCHEDULE_CONFIRM_LINES.map(line => <li key={line}>{line}</li>)}
          </ul>}
          {!result && <label className="flex min-h-11 items-start gap-2 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
            <input type="checkbox" className="mt-1" checked={releaseImportManual} disabled={busy || previewBusy}
              onChange={event => onReleaseChange(event.target.checked)} />
            <span>一併放掉匯入時建立的人工排定
              <span className="block text-xs text-gray-500 dark:text-gray-400">預設不勾。只放掉匯入單中非客人指定的人工排定；客人指定的課永遠不放。</span></span>
          </label>}
          {previewBusy && <p role="status">正在預覽這一批會動哪些訂單…</p>}
          {previewError && <p role="alert" className="rounded-lg bg-red-50 p-3 text-red-700 dark:bg-red-950 dark:text-red-200">
            {previewError}
            <button type="button" onClick={onRefreshPreview} className="ml-2 min-h-9 rounded-lg border border-red-300 px-3 text-xs">重新預覽</button>
          </p>}
          {error && <p role="alert" className="rounded-lg bg-red-50 p-3 text-red-700 dark:bg-red-950 dark:text-red-200">
            {error}
            {error.includes('重新預覽') && <button type="button" onClick={onRefreshPreview} className="ml-2 min-h-9 rounded-lg border border-red-300 px-3 text-xs">重新預覽</button>}
          </p>}
          {!result && preview && <>
            <p role="status" className="font-medium">
              {preview.mode === 'filters'
                ? `依目前篩選共 ${preview.total_matching} 張訂單，本批 ${preview.summary.orders} 張（上課日期早的先處理）；之後還有 ${Math.max(preview.remaining - preview.summary.orders, 0)} 張。`
                : `共 ${preview.summary.orders} 張訂單。`}
            </p>
            <p>會動 {preview.summary.release + preview.summary.schedule} 組堂次（放掉原教練重排 {preview.summary.release}、直接重新排課 {preview.summary.schedule}）・跳過 {preview.summary.skip} 組。確認前不會排任何課。</p>
            {!hasWork && <p role="status" className="rounded-lg bg-amber-50 p-3 text-amber-900 dark:bg-amber-950 dark:text-amber-100">
              {preview.has_more ? '這一批沒有可處理的堂次（全部跳過）。可按「預覽下一批」看後面的訂單；系統不會自動繼續。' : '這一批沒有可處理的堂次（全部跳過）。'}</p>}
            <ul className="space-y-2">
              {preview.orders.map(order => <PreviewOrderRow key={order.order_id} order={order} />)}
            </ul>
          </>}
          {result && <>
            <p>已排 {result.summary.rescheduled} 張・保持原教練 {result.summary.kept} 張・跳過 {result.summary.skipped} 張</p>
            {result.has_more && <p role="status" className="rounded-lg bg-amber-50 p-3 text-amber-900 dark:bg-amber-950 dark:text-amber-100">
              依篩選全選：這一批處理完了，還有 {Math.max((result.remaining ?? 0) - result.results.length, 0)} 張。下一批要先預覽、再由你確認，系統不會自動繼續。</p>}
            <ul className="space-y-2">
              {result.results.map(row => <OrderResultRow key={row.order_id} row={row} busy={busy} onRetry={onRetry} />)}
            </ul>
          </>}
        </div>
        <div className="flex flex-wrap justify-end gap-2 border-t border-gray-200 p-4 text-sm dark:border-gray-700">
          {result && retryIds.length > 1 && <button type="button" disabled={busy} onClick={() => onRetry(retryIds)}
            className="min-h-11 rounded-lg border border-gray-300 px-3 dark:border-gray-600 disabled:opacity-50">保持原教練的 {retryIds.length} 張再試一次</button>}
          {hasNextBatch && <button type="button" disabled={busy || previewBusy} onClick={onNextBatch}
            className="min-h-11 rounded-lg border border-purple-600 px-3 text-purple-700 dark:text-purple-300 disabled:opacity-50">{result ? '預覽下一批' : '略過這批，預覽下一批'}</button>}
          <button type="button" disabled={busy || previewBusy} onClick={onClose} className="min-h-11 rounded-lg border border-gray-300 px-3 dark:border-gray-600">{result ? '關閉' : '取消'}</button>
          {!result && <button type="button" disabled={busy || previewBusy || !hasWork} onClick={onConfirm}
            className="min-h-11 rounded-lg bg-purple-700 px-3 font-medium text-white disabled:opacity-50">
            {busy ? '排課中…' : error && !error.includes('重新預覽') ? '再試一次' : `確認改回自動排課${preview ? `（本批 ${preview.summary.orders} 張）` : ''}`}
          </button>}
        </div>
      </section>
    </div>
  )
}
