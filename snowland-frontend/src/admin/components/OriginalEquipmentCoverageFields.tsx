import type { OrderAmendmentCourse, OriginalEquipmentCoverage } from '../api/orders'

interface Props {
  coverage?: OriginalEquipmentCoverage
  blockedReason: string
  courses: OrderAmendmentCourse[]
  fieldClass: string
  onToggle: (checked: boolean) => void
  onChange: (change: Partial<OriginalEquipmentCoverage>) => void
}

export default function OriginalEquipmentCoverageFields({
  coverage, blockedReason, courses, fieldClass, onToggle, onChange,
}: Props) {
  if (blockedReason) return <p className="text-sm text-amber-800 dark:text-amber-200">{blockedReason}</p>

  return <fieldset className="space-y-3 rounded-lg border border-gray-300 p-3 text-sm dark:border-gray-600">
    <label className="flex min-h-11 items-center gap-3 font-medium">
      <input type="checkbox" checked={Boolean(coverage)} onChange={event => onToggle(event.target.checked)}/>
      原加購已含裝備協助
    </label>
    {coverage && <>
      <p>請選擇原加購涵蓋的堂次及上方的裝備協助時段。保留原加購金額與折扣。</p>
      <label className="block">原加購涵蓋的堂次
        <select className={fieldClass} value={coverage.booking_id || ''} onChange={event => onChange({ booking_id: Number(event.target.value) })}>
          <option value="">請選擇原堂次</option>
          {courses.filter(course => course.booking_id !== null).map(course =>
            <option key={course.booking_id} value={course.booking_id!}>
              {course.date} {course.start_time.slice(0, 5)}–{course.end_time.slice(0, 5)}
            </option>)}
        </select>
      </label>
      <label className="block">原單或收款憑據
        <input className={fieldClass} maxLength={250} value={coverage.reference}
          onChange={event => onChange({ reference: event.target.value })}/>
      </label>
      <label className="block">核對原因
        <textarea className={fieldClass} maxLength={1000} value={coverage.reason}
          onChange={event => onChange({ reason: event.target.value })}/>
      </label>
      <p>曾重複收費或用折扣補平時，請核對訂單歷程，再到「差額回報與核對」處理舊帳。</p>
    </>}
  </fieldset>
}
