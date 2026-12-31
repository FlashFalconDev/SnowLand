import { useRef, useState } from 'react'
import type { OrderReservation } from '../api/orders'
import {
  confirmGroupSplit, previewGroupSplit,
  type GroupSplitAllocation, type GroupSplitPreview, type GroupSplitRequirements,
} from '../api/groupSplit'
import { useAdminDialog } from '../hooks/useAdminDialog'

interface Props {
  orderId: number
  reservation: OrderReservation
  label: string
  onClose: () => void
  onConfirmed: (result: { source_reservation_id: number; new_reservation_id: number; restored_original_group: boolean }) => void
}

const paymentLabels = { unpaid: '未付款', pending: '待確認付款', paid: '已付款', expired: '已過期', refunded: '已退款' }
const button = 'min-h-11 rounded-lg border border-gray-300 px-4 text-sm disabled:opacity-50 dark:border-gray-600'
const input = 'mt-1 min-h-11 w-full rounded-lg border border-gray-300 bg-transparent px-3 text-sm dark:border-gray-600'

export default function GroupSplitDialog({ orderId, reservation, label, onClose, onConfirmed }: Props) {
  const [selected, setSelected] = useState<number[]>([])
  const [coachId, setCoachId] = useState<number | null>(null)
  const [preview, setPreview] = useState<GroupSplitPreview | null>(null)
  const [requirements, setRequirements] = useState<GroupSplitRequirements | null>(null)
  const [allocation, setAllocation] = useState<GroupSplitAllocation>({})
  const [candidates, setCandidates] = useState<GroupSplitPreview['candidate_coaches']>([])
  const [acknowledged, setAcknowledged] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const inFlight = useRef(false)
  const dialog = useAdminDialog(true, busy, onClose)
  const dates = Array.from(new Set(reservation.bookings.map(row => row.date))).sort()
  const valid = selected.length > 0 && selected.length < reservation.bookings.length
  const equipment = requirements?.equipment
  const addon = requirements?.addon
  const unknownFees = requirements?.unknown_coach_booking_ids ?? []
  const needsReference = Boolean(addon?.requires_reference || (addon?.amount && allocation.addon_booking_id
    && allocation.addon_booking_id !== addon.default_booking_id)) || unknownFees.length > 0

  function clearPreview() {
    setPreview(null)
    setAcknowledged(false)
    setError('')
  }

  function updateAllocation(change: GroupSplitAllocation) {
    setAllocation(current => ({ ...current, ...change }))
    clearPreview()
  }

  function selectEquipment(value: string) {
    const id = value ? Number(value) : null
    updateAllocation(equipment?.bundled_addon
      ? { equipment_booking_id: id, addon_booking_id: id }
      : { equipment_booking_id: id })
  }

  function updateCoachFee(id: number, value: string) {
    const fees = { ...allocation.coach_fees }
    if (value === '') {
      delete fees[id]
    } else {
      const amount = Number(value)
      if (!Number.isSafeInteger(amount) || amount < 0) return
      fees[id] = amount
    }
    updateAllocation({ coach_fees: fees })
  }

  function toggle(ids: number[]) {
    const next = new Set(selected)
    const remove = ids.every(id => next.has(id))
    ids.forEach(id => remove ? next.delete(id) : next.add(id))
    setSelected(Array.from(next))
    setCoachId(null)
    setCandidates([])
    clearPreview()
  }

  async function requestPreview() {
    if (!valid || inFlight.current) return
    inFlight.current = true
    setBusy(true)
    clearPreview()
    try {
      const response = await previewGroupSplit(orderId, reservation.id, selected, coachId, allocation)
      setPreview(response)
      setRequirements(response.allocation_requirements)
      setCandidates(response.candidate_coaches)
    } catch (err) {
      setError((err as { response?: { data?: { msg?: string } } })?.response?.data?.msg || '預覽失敗，請手動重新預覽。')
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }

  function lessonLabel(id: number) {
    const row = reservation.bookings.find(lesson => lesson.id === id)
    return row ? `${row.date} ${row.start_time.slice(0, 5)}–${row.end_time.slice(0, 5)}` : ''
  }

  const lessonOptions = [
    <option key="empty" value="">請選堂次</option>,
    ...reservation.bookings.map(row => <option key={row.id} value={row.id}>
      {lessonLabel(row.id)} · {selected.includes(row.id) ? '移出' : '原組'}
    </option>),
  ]

  async function confirm() {
    if (!preview?.preview_token || !preview.can_confirm || !acknowledged || inFlight.current) return
    inFlight.current = true
    setBusy(true)
    try {
      const result = await confirmGroupSplit(orderId, preview.preview_token)
      onConfirmed(result.data)
    } catch (err) {
      clearPreview()
      setError((err as { response?: { data?: { msg?: string } } })?.response?.data?.msg
        || '無法確認拆組結果，請關閉後手動重開訂單核對。')
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }

  return (
    <div className="fixed inset-0 z-[70] flex items-center justify-center bg-black/40 p-3 sm:p-5">
      <section ref={node => { dialog.current = node }} role="dialog" aria-modal="true" aria-labelledby="group-split-title"
        aria-busy={busy} tabIndex={-1}
        className="max-h-[90dvh] w-full max-w-2xl overflow-y-auto rounded-xl bg-white p-4 shadow-xl sm:p-5 dark:bg-gray-800 dark:text-gray-100">
        <h2 id="group-split-title" className="text-lg font-semibold">拆組／跨日代班　{label}</h2>
        <p className="mt-2 text-sm">選擇要獨立排課的日期或堂次。原組須保留至少一堂。同一原組同一天須由同一教練上課。</p>
        <fieldset disabled={busy} className="mt-4 space-y-3">
          <legend className="font-medium text-sm">選擇堂次</legend>
          {dates.map(date => {
            const lessons = reservation.bookings.filter(row => row.date === date)
            const ids = lessons.map(row => row.id)
            return <div key={date} className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
              <label className="flex min-h-11 items-center gap-2 text-sm font-medium">
                <input type="checkbox" checked={ids.every(id => selected.includes(id))} onChange={() => toggle(ids)} />
                {date}（整日）
              </label>
              {lessons.map(row => <label key={row.id} className="flex min-h-11 items-center gap-2 pl-6 text-sm">
                <input type="checkbox" checked={selected.includes(row.id)} onChange={() => toggle([row.id])} />
                {row.start_time.slice(0, 5)}–{row.end_time.slice(0, 5)}　{row.course_name}
              </label>)}
            </div>
          })}
        </fieldset>
        <div className="mt-3">
          <label className="block text-sm font-medium" htmlFor="split-coach">新組教練</label>
          <select id="split-coach" value={coachId ?? ''} disabled={busy}
            onChange={event => { setCoachId(event.target.value ? Number(event.target.value) : null); clearPreview() }}
            className="mt-1 min-h-11 w-full rounded-lg border border-gray-300 bg-transparent px-3 text-sm dark:border-gray-600">
            <option value="">沿用原組教練（{reservation.preferred_coach || '未排定'}）</option>
            {coachId !== null && !candidates.some(coach => coach.id === coachId) && <option value={coachId}>所選教練已不可用，請重新選擇</option>}
            {candidates.filter(coach => coach.id !== reservation.preferred_coach_id).map(coach =>
              <option key={coach.id} value={coach.id}>{coach.name}{coach.requires_confirmation ? '（需教練確認）' : ''}</option>)}
          </select>
          <p className="mt-1 text-xs text-gray-600 dark:text-gray-300">先預覽所選堂次，再選擇可代班教練並重新預覽。</p>
        </div>
        {valid && (equipment || addon || needsReference) && <fieldset disabled={busy}
          className="mt-4 grid gap-3 rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
          <legend className="px-1 font-semibold">原收費與裝備歸屬</legend>
          {equipment && <label>
            {equipment.bundled_addon ? '裝備協助與原加購歸屬' : '裝備協助歸屬'} · NT$ {(equipment.bundled_addon
              ? addon?.amount ?? equipment.amount : equipment.amount).toLocaleString()}
            <select className={input} value={allocation.equipment_booking_id ?? equipment.default_booking_id ?? ''}
              onChange={event => selectEquipment(event.target.value)}>{lessonOptions}</select>
          </label>}
          {addon && !equipment?.bundled_addon && <label>
            一次性加購歸屬 · NT$ {addon.amount.toLocaleString()}
            <select className={input} value={allocation.addon_booking_id ?? addon.default_booking_id ?? ''}
              onChange={event => updateAllocation({ addon_booking_id: event.target.value ? Number(event.target.value) : null })}
            >{lessonOptions}</select>
          </label>}
          {unknownFees.map(id => <label key={id}>
            {lessonLabel(id)} 原指定費（未收填 0）
            <input className={input} inputMode="numeric" type="number" min="0" step="1"
              value={allocation.coach_fees?.[id] ?? ''} onChange={event => updateCoachFee(id, event.target.value)} />
          </label>)}
          {needsReference && <label>
            核對依據（內部憑證參考，請勿填客資）
            <input className={input} value={allocation.reference ?? ''} maxLength={250}
              onChange={event => updateAllocation({ reference: event.target.value })} />
          </label>}
        </fieldset>}
        <button type="button" disabled={!valid || busy} onClick={requestPreview} className={`${button} mt-3`}>{busy ? '處理中…' : '預覽拆組'}</button>
        {preview && <div className="mt-4 space-y-3" aria-live="polite">
          <div className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
            <p>拆組前　預約 #{reservation.id}／{preview.before.lessons.length} 堂／{preview.number_of_people} 人／{preview.before.coach_name || '未排定'}／應收 {preview.before.fees?.payment_amount.toLocaleString() ?? '待核對'}</p>
            <div className="mt-3 grid gap-3 sm:grid-cols-2">
              {([{ title: '原組保留', group: preview.retained }, { title: preview.restore_available ? `還原原組 #${preview.restore_reservation_id}` : '新獨立組', group: preview.moved }]).map(({ title, group }, index) =>
                <div key={title} className="rounded-lg bg-gray-50 p-3 dark:bg-gray-700">
                  <h3 className="font-semibold">{title}（{group.lessons.length} 堂）</h3>
                  <p className="mt-1">教練　{group.coach_name || '未排定／無法指派'}</p>
                  {group.status === 'pending_coach_confirmation' && <p className="text-amber-800 dark:text-amber-200">待教練確認接課</p>}
                  <p>應收　{group.fees?.payment_amount.toLocaleString() ?? '待逐堂帳務核對'}</p>
                  {group.equipment_label && <p>裝備　{group.equipment_label}</p>}
                  {group.fees && equipment && group.lessons.some(row => row.id === preview.allocation?.equipment_booking_id)
                    && <p>裝備協助　{group.fees.equipment_rental_fee.toLocaleString()}</p>}
                  {group.fees?.addon_fee != null && <p>一次性加購　{group.fees.addon_fee.toLocaleString()}</p>}
                  {preview.original_coach_fees && (unknownFees.length > 0 || preview.original_coach_fees.some(Boolean))
                    && <p>原指定費　{preview.original_coach_fees[index].toLocaleString()}</p>}
                  <ul className="mt-2 space-y-1 text-xs">{group.lessons.map(row => <li key={row.id}>{row.date} {row.start_time.slice(0, 5)}–{row.end_time.slice(0, 5)}／{row.course_name}（堂次 #{row.id}）</li>)}</ul>
                </div>)}
            </div>
          </div>
          <div className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
            <p>拆組前後總額　{preview.order_totals.total_fee?.toLocaleString() ?? '—'}</p>
            <p>訂單應收　{preview.order_totals.payment_amount.toLocaleString()}</p>
            {preview.payments.map(payment => <p key={payment.id}>{paymentLabels[payment.status]}／付款期限 {payment.expires_at ? new Date(payment.expires_at).toLocaleString() : '未設定'}</p>)}
            <p className="mt-2">堂次 ID、時段、模板及付款紀錄維持原值。確認時會重新核對教練及所有拆組條件。</p>
            <p className="mt-1">{preview.restore_available ? `已核實完整原組 #${preview.restore_reservation_id}，將還原該組。` : '本次依明確堂次建立新組，逐堂保留原始來源。'}</p>
            {!!preview.origins?.length && <details className="mt-2">
              <summary>核對逐堂學員與原始來源（{preview.origins.length} 筆）</summary>
              <ul className="mt-2 space-y-1 text-xs">{preview.origins.map(row => <li key={`${row.booking_id}-${row.original_member_id}`}>堂次 #{row.booking_id}／原組 #{row.original_reservation_id}／原始學員 #{row.original_member_id}／現行名額 #{row.logical_member_id}</li>)}</ul>
            </details>}
          </div>
          {preview.blockers.length > 0 && <ul role="alert" className="list-disc space-y-1 rounded-lg bg-amber-50 p-3 pl-7 text-sm text-amber-900 dark:bg-amber-900/30 dark:text-amber-100">
            {preview.blockers.map(item => <li key={item.code}>{item.message}</li>)}
          </ul>}
          {preview.can_confirm && <label className="flex min-h-11 items-center gap-2 text-sm">
            <input type="checkbox" checked={acknowledged} disabled={busy} onChange={event => setAcknowledged(event.target.checked)} />
            已核對新舊組、教練、學員來源與付款影響，確認{preview.restore_available ? '還原原組' : '建立新獨立組'}
          </label>}
        </div>}
        {error && <p role="alert" className="mt-3 rounded-lg bg-red-50 p-3 text-sm text-red-800 dark:bg-red-900/30 dark:text-red-100">{error}</p>}
        <div className="mt-4 flex flex-wrap justify-end gap-2">
          <button type="button" className={button} onClick={onClose} disabled={busy}>關閉</button>
          <button type="button" onClick={confirm} disabled={busy || !preview?.can_confirm || !preview.preview_token || !acknowledged}
            className="min-h-11 rounded-lg bg-blue-600 px-4 text-sm font-medium text-white disabled:opacity-50">確認拆組</button>
        </div>
      </section>
    </div>
  )
}
