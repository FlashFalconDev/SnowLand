import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { confirmExpiredOrderRecovery, previewExpiredOrderRecovery, type ExpiredOrderRecovery, type Order } from '../api/orders'

const coachReasons: Record<string, string> = {
  schedule_conflict: '原教練時段撞期',
  staff_link_hold: '原教練時段已暫留',
  on_leave: '原教練已請假',
  shared_coach_changed: '原團體班的教練安排已變更',
  no_original_coach: '原單無可用教練資料',
}

function errorMessage(error: unknown) {
  const response = (error as { response?: { data?: { detail?: unknown; msg?: unknown } } })?.response?.data
  const message = response?.detail ?? response?.msg
  return typeof message === 'string' ? message : '無法處理逾期課程復原，請重新預覽。'
}

export function ExpiredOrderRecoveryPanel({ order }: { order: Order }) {
  const qc = useQueryClient()
  const [plan, setPlan] = useState<ExpiredOrderRecovery | null>(null)
  const [result, setResult] = useState<ExpiredOrderRecovery | null>(null)
  const [legacyVerified, setLegacyVerified] = useState(false)
  const [error, setError] = useState('')
  const preview = useMutation({
    mutationFn: () => previewExpiredOrderRecovery(order.id),
    onMutate: () => { setError(''); setPlan(null); setLegacyVerified(false) },
    onSuccess: data => data.already_restored ? setResult(data) : setPlan(data),
    onError: error => setError(errorMessage(error)),
  })
  const confirm = useMutation({
    mutationFn: (token: string) => confirmExpiredOrderRecovery(order.id, token, legacyVerified),
    onSuccess: data => {
      setPlan(null)
      setResult(data)
      qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      qc.invalidateQueries({ queryKey: ['admin', 'bookings'] })
    },
    onError: error => { setPlan(null); setError(errorMessage(error)) },
  })
  const eligibility = order.expired_course_recovery
  const detail = result ?? plan
  const busy = preview.isPending || confirm.isPending
  if (!eligibility && !result) return null

  return (
    <section aria-label="逾期取消課程復原" className="space-y-3 rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-gray-900 dark:border-amber-800 dark:bg-gray-900 dark:text-gray-100">
      <h3 className="font-semibold">逾期取消課程復原</h3>
      {result ? (
        <p role="status">已復原逾期取消的課程{result.audit_id ? `（稽核 #${result.audit_id}）` : ''}。請核對下列教練安排。</p>
      ) : (
        <p>這張訂單仍有逾期取消的課程。{eligibility?.can_restore ? '請核對原付款及退款紀錄，再確認復原。' : '請交由具備修改與排課權限的總部管理員處理。'}</p>
      )}
      {error && <p role="alert" className="text-red-700 dark:text-red-300">{error}</p>}
      {!result && eligibility?.can_restore && !plan && (
        <button type="button" disabled={busy} onClick={() => preview.mutate()} className="min-h-10 rounded border border-amber-600 px-3 font-medium disabled:opacity-50">
          {preview.isPending ? '讀取預覽中…' : '預覽復原'}
        </button>
      )}
      {detail && <>
        <ul aria-label="復原堂次" className="space-y-2">
          {detail.courses.flatMap(course => course.lessons.map(lesson => (
            <li key={lesson.id} className="rounded border border-gray-300 p-2 dark:border-gray-700">
              <time dateTime={lesson.date}>{lesson.date}</time> {lesson.start_time.slice(0, 5)}–{lesson.end_time.slice(0, 5)}
              {lesson.started && <strong className="ml-2 text-amber-800 dark:text-amber-300">已開始或已過</strong>}
              <p>{course.coach_retained ? `保留原教練 ${course.original_coach_name ?? ''}` :
                `未指派／待排（${course.original_coach_name ? `原教練 ${course.original_coach_name}，` : ''}${course.reason_codes.map(code => coachReasons[code] ?? '原教練資格或可用性已變更').join('、')}）`}</p>
            </li>
          )))}
        </ul>
        <ul aria-label="名額核對" className="list-disc space-y-1 pl-5">
          {detail.capacity.map((row, index) => <li key={index}>
            {row.date} {row.start_time.slice(0, 5)} {row.label} · {row.kind === 'shared' ? '團體班人數' : '私人課教練占用'} {row.occupied} ＋ {row.added}／{row.limit}
            {row.after_status === 'collecting' && ' · 復原後仍在湊班'}
          </li>)}
        </ul>
        <p>復原後應收 {detail.payable.currency} {detail.payable.amount.toLocaleString()}。復原會保留原付款紀錄。</p>
        {detail.payment_status === 'paid' && detail.receipt_base === null && <p className="font-medium">原收款快照缺少正數應收基準。請由財務核對實收與原交易。</p>}
        <p>{detail.redemption.rewards_delta ? `對沖逾期退回的紅利 ${Math.abs(detail.redemption.rewards_delta)} 點。` : '此單無紅利需對沖。'}</p>
        {detail.courses.some(course => !course.coach_retained && course.lessons.some(lesson => !lesson.started)) &&
          <p>待排課程安排教練前，例行課前通知會暫停。</p>}
      </>}
      {plan && !result && <>
        {plan.payment_status !== 'paid' && <p role="status">請先在付款資訊核對並儲存「已付款」，再重新預覽。</p>}
        {plan.legacy && plan.payment_status === 'paid' && <label className="flex items-start gap-2">
          <input type="checkbox" checked={legacyVerified} onChange={event => setLegacyVerified(event.target.checked)} disabled={busy} />
          已核對舊單確為逾期取消、原款已入帳且沒有退款
        </label>}
        <div className="flex flex-wrap gap-2">
          {plan.payment_status === 'paid' && <button type="button" disabled={busy || !plan.quote_token || (plan.legacy && !legacyVerified)}
            onClick={() => { if (plan.quote_token) confirm.mutate(plan.quote_token) }}
            className="min-h-10 rounded bg-violet-700 px-3 font-medium text-white disabled:opacity-50">
            {confirm.isPending ? '復原中…' : '確認復原課程'}
          </button>}
          <button type="button" disabled={busy} onClick={() => setPlan(null)} className="min-h-10 rounded border border-gray-400 px-3">關閉預覽</button>
        </div>
      </>}
    </section>
  )
}
