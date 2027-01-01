import { useState } from 'react'
import type { OrderReservation } from '../api/orders'

type Props = {
  reservation: OrderReservation
  busy: boolean
  hasOtherEdits: boolean
  onConfirm: (coachId: number, expectedCoachId: number, reason: string) => void
}

const fieldClass = 'mt-1 min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 dark:border-gray-600 dark:bg-gray-800'

export default function SplitCoachSubstitution({ reservation, busy, hasOtherEdits, onConfirm }: Props) {
  const [coachId, setCoachId] = useState<number | null>(null)
  const [reason, setReason] = useState('')
  const originalId = reservation.preferred_coach_id
  if (!reservation.split_coach_substitution?.allowed || originalId === null) return null

  const candidates = (reservation.available_coaches ?? []).filter(coach => coach.id !== originalId)
  const replacement = candidates.find(coach => coach.id === coachId)
  const locked = busy || hasOtherEdits
  return <fieldset className="space-y-3 rounded-lg border border-violet-300 bg-white p-3 dark:border-violet-700 dark:bg-gray-800">
    <legend className="px-1 font-semibold">改派代班教練</legend>
    <p>原授課教練：{reservation.preferred_coach || '未記錄'}</p>
    <ul className="space-y-1 text-gray-600 dark:text-gray-300" aria-label="改派堂次">
      {reservation.bookings.map(lesson => <li key={lesson.id}>
        {lesson.date}　{lesson.start_time.slice(0, 5)}–{lesson.end_time.slice(0, 5)}
      </li>)}
    </ul>
    <p>客人費用不變。</p>
    {candidates.length === 0 ? <p role="status">{reservation.candidate_status === 'error'
      ? '無法讀取可排教練，請重新整理。'
      : reservation.split_coach_substitution.same_day_split
        ? '同一天的兩組要先併回，再改派'
        : '目前沒有能接這組所有堂次的代班教練。'}</p> : <>
      <label className="block">代班教練
        <select className={fieldClass} value={coachId ?? ''} disabled={locked}
          onChange={event => setCoachId(event.target.value ? Number(event.target.value) : null)}>
          <option value="">請選擇代班教練</option>
          {candidates.map(coach => <option key={coach.id} value={coach.id}>
            {coach.name}{coach.requires_confirmation ? '（需確認）' : ''}
          </option>)}
        </select>
      </label>
      {replacement?.requires_confirmation && <p role="status">代班教練接受後才完成排課。</p>}
      <label className="block">改派原因（必填）
        <textarea className={fieldClass} value={reason} maxLength={1000} rows={2} disabled={locked}
          onChange={event => setReason(event.target.value)}/>
      </label>
      {hasOtherEdits && <p role="status">請先儲存或取消其他改動，代班改派須單獨送出。</p>}
      <button type="button" disabled={locked || !replacement || !reason.trim()}
        onClick={() => { if (replacement) onConfirm(replacement.id, originalId, reason.trim()) }}
        className="min-h-11 rounded-lg bg-violet-700 px-4 py-2 font-medium text-white disabled:opacity-50">
        {busy ? '處理中…' : '確認改派代班'}
      </button>
    </>}
  </fieldset>
}
