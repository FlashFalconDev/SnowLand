import { useMutation, useQueryClient } from '@tanstack/react-query'
import { resolveInsuranceSyncPending, saveInsuranceExtraDay, type InsuranceOrderSummary, type InsuranceRecord } from '../api/operations'
import { useNotification } from '../context'

// 保險承辦在第一個與最後一個上課日之間，勾選要另外投保的日期。
export default function InsuranceExtraDays({ order, canManage }: { order?: InsuranceOrderSummary; canManage?: boolean }) {
  const qc = useQueryClient(), notify = useNotification()
  const save = useMutation({
    mutationFn: (change: { date: string; selected: boolean }) => saveInsuranceExtraDay({ order_id: order!.order_id, ...change }),
    onError: (error: any) => notify.error(error?.response?.data?.msg || '加保日儲存失敗，請重新載入後核對'),
    // 已展開的投保作業回報是另一組明細查詢，也要一起更新。
    onSuccess: () => {
      notify.success('加保日已儲存（不會自動投保）')
      return Promise.all(['insurance-records', 'insurance-detail'].map(
        key => qc.invalidateQueries({ queryKey: ['admin', key] }),
      ))
    },
  })
  if (!order || !canManage) return null
  const notes = new Map((order.order_extra_days ?? []).map(item => [item.date, item.note]))
  const chosen = new Set(notes.keys())
  const days = Array.from(new Set([...(order.order_addable_days ?? []), ...chosen])).sort()
  if (!days.length) return null
  return <details className="rounded-lg border border-gray-200 px-3 text-xs text-gray-700 dark:border-gray-600 dark:text-gray-200">
    <summary className="min-h-11 cursor-pointer py-3 font-semibold">設定加保日（已勾 {chosen.size} 天）</summary>
    <p className="leading-6">可新增的日期須在首末上課日之間且沒有課；加保日期距今天須多於收件要求的提前天數（台北時間）。改課後仍保留已勾日期並標示請核對。勾選只記錄要加保，不會自動向保險公司投保。</p>
    {order.order_extra_days_locked && <p className="mt-1 text-amber-800 dark:text-amber-200">此訂單已有送件、投保或保費紀錄，加保日不可新增或取消。</p>}
    <div className="my-2 flex flex-wrap gap-x-4">{days.map(day => <label key={day} className="flex min-h-11 items-center gap-2">
      <input type="checkbox" checked={chosen.has(day)} disabled={save.isPending || order.order_extra_days_locked}
        onChange={event => save.mutate({ date: day, selected: event.target.checked })} />
      {day}{notes.get(day) ? `（${notes.get(day)}）` : ''}
    </label>)}</div>
  </details>
}

// 跨課程組套用時沒有覆寫的名額，留給承辦核對。
export function InsuranceSyncPending({ row, canResolve }: { row: InsuranceRecord; canResolve?: boolean }) {
  const qc = useQueryClient(), notify = useNotification()
  const resolve = useMutation({
    mutationFn: (seen: string[]) => resolveInsuranceSyncPending(row.id, seen),
    onSuccess: result => {
      if (result.hasNewMarkers) {
        notify.error('另有新的待處理標記尚未結束，請重新整理頁面後再核對')
        return
      }
      notify.success('已記錄核對完成，學員資料未變更')
      return qc.invalidateQueries({ queryKey: ['admin', 'insurance-records'] })
    },
    onError: (error: any) => notify.error(error?.response?.data?.msg || '更新失敗'),
  })
  if (!row.insurance_sync_pending) return null
  return <div role="status" className="mt-2 flex flex-wrap items-center gap-2 rounded-lg bg-amber-50 p-2 text-xs text-amber-900 dark:bg-amber-950 dark:text-amber-200">
    <span>待處理（同訂單跨課程套用）：{row.insurance_sync_pending.label}</span>
    {canResolve && <button type="button" disabled={resolve.isPending} onClick={() => resolve.mutate(row.insurance_sync_pending?.seen ?? [])} className="min-h-11 underline disabled:opacity-50">已核對，結束待處理</button>}
  </div>
}
