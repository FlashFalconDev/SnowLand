import { useState } from 'react'
import type { ScheduleBooking, ScheduleCalendarData, ScheduleLeave } from '../api/schedule'
import { DISCIPLINE_LABEL, DisciplineBadge, toDiscipline } from '../components/DisciplineBadge'
import { getOrderDayBadge, ORDER_DAY_BADGE_CLASS } from './scheduleOrderDays'

export function getUnassignedCoachLabel(booking: ScheduleBooking) {
  return booking.preferred_coach_unassigned ? '指定教練未排定' : '未排教練'
}

export function getCoachScheduleRows(coaches: ScheduleCalendarData['coaches'], bookings: ScheduleBooking[], coachFilter: string) {
  const rows = new Map(coaches.map(coach => [`coach-${coach.id}`, { key: `coach-${coach.id}`, id: coach.id as number | null, name: coach.name || `教練 #${coach.id}` }]))
  for (const booking of bookings) {
    const key = booking.coach_id ? `coach-${booking.coach_id}` : 'unassigned'
    const name = booking.coach_id ? booking.coach_name || `教練 #${booking.coach_id}` : '未排教練'
    if (!rows.has(key)) rows.set(key, { key, id: booking.coach_id || null, name })
  }
  return Array.from(rows.values()).filter(row => !coachFilter || row.name === coachFilter)
}

type ScheduleTableProps = {
  coaches: ScheduleCalendarData['coaches']; leaves: ScheduleLeave[]; bookings: ScheduleBooking[]
  periodBookings?: ScheduleBooking[]
  days: Array<{ date: Date; dateStr: string }>; coachFilter: string
  isOutsideWindow: (date: string) => boolean; onOpenOrder: (booking: ScheduleBooking) => void; onSelectDate: (date: string) => void
}

export function CoachScheduleWithVisibility({ preferenceKey, ...props }: ScheduleTableProps & { preferenceKey?: string }) {
  const [hiddenCoachIds, setHiddenCoachIds] = useState<number[]>(() => {
    if (!preferenceKey) return []
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(preferenceKey) || '[]')
      return Array.isArray(saved) ? saved.filter(id => Number.isInteger(id) && id > 0) : []
    } catch {
      return []
    }
  })
  const saveVisibility = (ids: number[]) => {
    setHiddenCoachIds(ids)
    if (!preferenceKey) return
    try {
      if (ids.length) localStorage.setItem(preferenceKey, JSON.stringify(ids))
      else localStorage.removeItem(preferenceKey)
    } catch {
      // The current view remains usable when browser storage is unavailable.
    }
  }
  return <CoachScheduleTable {...props} hiddenCoachIds={hiddenCoachIds} onHiddenCoachIdsChange={saveVisibility} />
}

export default function CoachScheduleTable({
  coaches, leaves, bookings, periodBookings = bookings, days, coachFilter, isOutsideWindow, onOpenOrder, onSelectDate,
  hiddenCoachIds = [], onHiddenCoachIdsChange,
}: ScheduleTableProps & { hiddenCoachIds?: number[]; onHiddenCoachIdsChange?: (ids: number[]) => void }) {
  const dates = new Set(days.filter(day => !isOutsideWindow(day.dateStr)).map(day => day.dateStr))
  const periodEvents = periodBookings.filter(booking => dates.has(booking.date))
  const bookedCoaches = new Set(periodEvents.map(booking => booking.coach_id))
  const roster = getCoachScheduleRows(coaches, periodEvents, '').filter(
    (row): row is typeof row & { id: number } => row.id !== null,
  )
  const hidden = new Set(hiddenCoachIds)
  const hiddenRows = roster.filter(row => hidden.has(row.id))
  const hiddenBookedCount = hiddenRows.filter(row => bookedCoaches.has(row.id)).length
  const hiddenMatches = new Set(hiddenRows.filter(row => row.name === coachFilter).map(row => row.id))
  const rows = [...roster.filter(row => !hidden.has(row.id) && (!coachFilter || row.name === coachFilter)),
    { key: 'unassigned', id: null, name: '未排教練' }]
  const nameCounts = new Map<string, number>()
  for (const row of roster) nameCounts.set(row.name, (nameCounts.get(row.name) ?? 0) + 1)
  return <>
    <p className="border-b border-gray-200 px-4 py-3 text-xs leading-6 text-gray-600 dark:border-gray-700 dark:text-gray-300">
      固定左欄找教練、上欄找日期，可左右捲動。橘色「指定」與一般課程分色；請假只顯示已核准日期。雪場篩選只篩課程，不隱藏請假；「未排課」不代表可接課。
    </p>
    {onHiddenCoachIdsChange && <div className="space-y-2 border-b border-gray-200 px-4 py-2 text-sm dark:border-gray-700">
      <div className="flex flex-wrap items-center gap-x-3">
        <p role="status" className={hiddenBookedCount ? 'font-medium text-amber-800 dark:text-amber-300' : 'text-gray-700 dark:text-gray-300'}>
          已隱藏 {hiddenRows.length} 位，其中 {hiddenBookedCount} 位這段期間有課
        </p>
        <button type="button" disabled={!hiddenCoachIds.length} onClick={() => onHiddenCoachIdsChange([])}
          className="min-h-11 rounded-lg px-2 font-medium text-violet-700 hover:bg-violet-50 disabled:opacity-50 dark:text-violet-300 dark:hover:bg-violet-950">
          全部顯示
        </button>
      </div>
      {coachFilter && hiddenMatches.size > 0 && <div className="flex flex-wrap items-center gap-x-3 text-amber-800 dark:text-amber-300">
        <p role="status">{hiddenMatches.size === 1 ? '這位教練目前隱藏' : `有 ${hiddenMatches.size} 位同名教練目前隱藏`}</p>
        <button type="button" onClick={() => onHiddenCoachIdsChange(hiddenCoachIds.filter(id => !hiddenMatches.has(id)))}
          className="min-h-11 rounded-lg px-2 font-medium text-violet-700 hover:bg-violet-50 dark:text-violet-300 dark:hover:bg-violet-950">
          顯示篩選的教練
        </button>
      </div>}
      {roster.length > 0 && <details>
        <summary className="cursor-pointer rounded-lg py-2 font-medium text-gray-900 dark:text-white">選擇要顯示的教練</summary>
        <div className="flex max-h-48 flex-wrap gap-x-4 overflow-y-auto">
          {roster.map(row => <label key={row.key} className="flex min-h-11 cursor-pointer items-center gap-2 text-gray-900 dark:text-white">
            <input type="checkbox" className="h-4 w-4 accent-violet-600" checked={!hidden.has(row.id)}
              onChange={event => onHiddenCoachIdsChange(event.target.checked
                ? hiddenCoachIds.filter(id => id !== row.id) : [...hiddenCoachIds, row.id])} />
            {row.name}{(nameCounts.get(row.name) ?? 0) > 1 ? ` (#${row.id})` : ''}
          </label>)}
        </div>
      </details>}
    </div>}
      <div role="region" aria-label="教練排班表，可左右捲動" tabIndex={0} className="max-h-[70vh] max-w-full overflow-auto focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-500">
        <table className="w-full border-separate border-spacing-0 text-sm" style={{ minWidth: 128 + days.length * 168 }}>
          <caption className="sr-only">教練與日期排班；空白不代表可接課，點課程查看訂單。</caption>
          <thead className="sticky top-0 z-20">
            <tr><th scope="col" className="sticky left-0 z-30 w-32 min-w-32 border-b border-r border-gray-200 bg-gray-50 p-3 text-left text-gray-900 dark:border-gray-700 dark:bg-gray-900 dark:text-white">教練</th>
              {days.map(day => <th scope="col" key={day.dateStr} className="min-w-40 border-b border-r border-gray-200 bg-gray-50 p-1 dark:border-gray-700 dark:bg-gray-900">
                <button type="button" disabled={isOutsideWindow(day.dateStr)} onClick={() => onSelectDate(day.dateStr)} className="min-h-11 w-full rounded-lg px-2 font-medium text-gray-900 hover:bg-violet-50 disabled:text-gray-400 dark:text-white dark:hover:bg-gray-700 dark:disabled:text-gray-500">
                  {day.date.getMonth() + 1}/{day.date.getDate()}（{'日一二三四五六'[day.date.getDay()]}）
                </button>
              </th>)}
            </tr>
          </thead>
          <tbody>{rows.map(row => <tr key={row.key}>
            <th scope="row" className="sticky left-0 z-10 max-w-32 break-words border-b border-r border-gray-200 bg-white p-3 text-left align-top font-semibold text-gray-900 dark:border-gray-700 dark:bg-gray-800 dark:text-white">
              {row.name}{row.id !== null && (nameCounts.get(row.name) ?? 0) > 1 && <span className="block text-xs font-normal text-gray-500 dark:text-gray-400">#{row.id}</span>}
            </th>
            {days.map(day => {
              const outside = isOutsideWindow(day.dateStr)
              const dayBookings = bookings.filter(booking => booking.date === day.dateStr && (row.id ? booking.coach_id === row.id : !booking.coach_id)).sort((a,b) => a.start_time.localeCompare(b.start_time))
              const onLeave = !outside && leaves.some(leave => leave.coach_id === row.id && leave.start_date <= day.dateStr && leave.end_date >= day.dateStr)
              return <td key={day.dateStr} className="border-b border-r border-gray-200 bg-white p-2 align-top dark:border-gray-700 dark:bg-gray-800">
                {outside ? <p className="py-2 text-xs text-gray-400">超出可查看期間</p> : <div className="space-y-2">
                  {onLeave && <p className="rounded-md bg-rose-100 px-2 py-2 text-xs font-semibold text-rose-800 dark:bg-rose-900/40 dark:text-rose-200">休假（已核准）</p>}
                  {dayBookings.map(booking => {
                    const unassigned = !booking.coach_id && booking.event_type === 'course'
                    const label = unassigned ? getUnassignedCoachLabel(booking) : booking.event_type === 'equipment_assistance' ? '裝備協助' : booking.event_type === 'photo' ? '攝影' : booking.is_preferred_coach ? '指定' : '一般課程'
                    const level = booking.ability_level === 'no_exp' ? '零經驗' : /^level[1-6]$/.test(booking.ability_level || '') ? `Lv${booking.ability_level!.slice(5)}` : '程度未填'
                    const colors = unassigned ? 'bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-200'
                      : booking.is_preferred_coach ? 'bg-orange-100 text-orange-900 dark:bg-orange-900/40 dark:text-orange-200' : 'bg-violet-100 text-violet-900 dark:bg-violet-900/40 dark:text-violet-200'
                    const orderDay = getOrderDayBadge(booking)
                    const disciplineLabel = booking.discipline && booking.event_type === 'course' ? DISCIPLINE_LABEL[toDiscipline(booking.discipline)] : ''
                    const ordererName = booking.event_type === 'course' ? booking.orderer_name : undefined
                    const orderNumber = booking.event_type === 'course' ? booking.sn || booking.order_number : undefined
                    return <button type="button" key={booking.id} onClick={() => onOpenOrder(booking)}
                      aria-label={`${day.dateStr} ${row.name} ${booking.start_time.slice(0,5)} ${label}${disciplineLabel ? ` ${disciplineLabel}` : ''}${booking.is_unpaid ? ' 未付款' : ''}${orderDay ? ` ${orderDay.label}` : ''}${ordererName ? ` ${ordererName}` : ''} 查看訂單`}
                      title={orderNumber}
                      className={`block min-h-11 w-full break-words rounded-lg p-2 text-left text-xs leading-5 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-500 ${colors}`}
                      style={{ borderLeft: orderDay ? `3px solid ${orderDay.color}` : undefined }}>
                      <span className="flex flex-wrap items-center gap-x-1 gap-y-0.5 font-semibold">
                        {disciplineLabel && <DisciplineBadge discipline={toDiscipline(booking.discipline)} />}
                        <span className="min-w-0">{booking.start_time.slice(0,5)}–{booking.end_time.slice(0,5)} · {label}</span>
                      </span>
                      <span className="block">{booking.course_name} · {level}</span>
                      <span className="block">{booking.resort} · {booking.number_of_people} 人</span>
                      {booking.is_unpaid && <span className="block font-semibold">未付款</span>}
                      {orderDay && <span className={`mt-1 inline-block ${ORDER_DAY_BADGE_CLASS}`}>{orderDay.label}</span>}
                      {ordererName && <span className="block max-w-36 truncate">{ordererName}</span>}
                    </button>
                  })}
                  {!onLeave && dayBookings.length === 0 && <p className="py-2 text-xs text-gray-400 dark:text-gray-500">— 未排課</p>}
                </div>}
              </td>
            })}
          </tr>)}</tbody>
        </table>
      </div>
  </>
}
