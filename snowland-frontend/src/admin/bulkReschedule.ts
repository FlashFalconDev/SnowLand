import type {
  BulkRescheduleResponse, BulkRescheduleSelection,
  BulkRescheduleFilters, BulkRescheduleOrderResult, BulkRescheduleOutcome, BulkReschedulePreviewReservation, Order,
} from './api/orders'

export const BULK_RESCHEDULE_LIMIT = 50

export const BULK_RESCHEDULE_CONFIRM_LINES = [
  '「人工排定」的堂次會清掉原教練，再重新自動排課（與「儲存並 AI 排課」相同）。',
  '「不指定、沒有教練」且狀態是需人工排課或排定失敗的堂次，會直接重新自動排課。',
  '排不出來（沒有可用教練或排課失敗）時，會保留原教練與原狀態，不會留下沒有教練的課。',
  '依目前篩選全選時，後台手動安排的人工排定一律不放掉；只有匯入時建立、且你勾選下方選項的人工排定才會放掉。',
  '客人指定教練的堂次永遠不會動；已鎖定、已開始、團體班、攝影課與不符合自動排課資格的堂次會跳過並列出原因。',
  '不會寄送任何教練或客人通知，也不會自動重試；要再試請自己按「再試一次」。',
]

export const BULK_RESCHEDULE_ACTION_LABEL = { release: '放掉原教練後重排', schedule: '重新排課', skip: '跳過' } as const

export const BULK_RESCHEDULE_OUTCOME_LABEL: Record<BulkRescheduleOutcome, string> = {
  rescheduled: '已排',
  kept: '保持原教練',
  skipped: '跳過',
}


/** 勾選／取消一張訂單；超過上限時不加入並回報 limited。 */
export function toggleOrderSelection(selected: number[], orderId: number, checked: boolean) {
  if (!checked) return { next: selected.filter(id => id !== orderId), limited: false }
  if (selected.includes(orderId)) return { next: selected, limited: false }
  if (selected.length >= BULK_RESCHEDULE_LIMIT) return { next: selected, limited: true }
  return { next: [...selected, orderId], limited: false }
}

/** 勾選本頁全部；只補到上限為止。 */
export function selectOrderPage(selected: number[], pageIds: number[]) {
  const next = [...selected]
  let limited = false
  for (const id of pageIds) {
    if (next.includes(id)) continue
    if (next.length >= BULK_RESCHEDULE_LIMIT) { limited = true; break }
    next.push(id)
  }
  return { next, limited }
}

/** 只有「保持原教練」的訂單值得使用者自己再試一次；跳過的原因不會因重試而改變。 */
export function retryableOrderIds(results: BulkRescheduleOrderResult[]) {
  return results.filter(row => row.outcome === 'kept').map(row => row.order_id)
}

/** 重試選到的幾張：從「依篩選全選」來的，後端要保護後台手動排定（keep_manual）。 */
export function retrySelection(source: BulkRescheduleSelection, ids: number[]): BulkRescheduleSelection {
  return { kind: 'ids', ids, keepManual: source.kind === 'filters' }
}

/** 重試只回重試那幾張的結果；保留原批次的游標與筆數，「預覽下一批」才不會消失。 */
export function mergeRetryResult(previous: BulkRescheduleResponse | null, retried: BulkRescheduleResponse): BulkRescheduleResponse {
  if (!previous) return retried
  const { mode, order_ids, total_matching, remaining, has_more, next_after } = previous
  return { ...retried, mode, order_ids, total_matching, remaining, has_more, next_after }
}

/** 抽屜的單筆捷徑：訂單內有人工排定、非客人指定的堂次才顯示。 */
export function hasManualNonDesignated(order: Pick<Order, 'reservations'>) {
  return order.reservations.some(reservation =>
    reservation.status === 'manually_assigned' && !reservation.is_preferred_coach && reservation.preferred_coach_id != null,
  )
}

/** 依目前訂單列表的篩選條件，組成「全選」要送給後端的條件（與列表查詢同一組）。 */
export function filtersFromList(list: {
  search: string; status: string; paymentStatus: string; includeTest: boolean; manualOnly: boolean
  discountCode?: string
  dateBasis: string; start: string; end: string; unassignedCoach: string
}): BulkRescheduleFilters {
  const filters: BulkRescheduleFilters = {}
  if (list.search) filters.search = list.search
  if (list.discountCode) filters.discount_code = list.discountCode
  if (list.status) filters.status = list.status
  if (list.paymentStatus) filters.payment_status = list.paymentStatus
  if (list.includeTest) filters.include_test = '1'
  if (list.manualOnly) filters.manual_non_designated = '1'
  if (list.dateBasis) filters.date_basis = list.dateBasis
  if (list.start) filters.start = list.start
  if (list.end) filters.end = list.end
  if (list.unassignedCoach) filters.unassigned_coach = list.unassignedCoach
  return filters
}

/** 預覽中「會被動到」的堂次（放掉重排或重新排課）；跳過的不算。 */
export function previewWorkCount(reservations: BulkReschedulePreviewReservation[]) {
  return reservations.filter(row => row.action !== 'skip').length
}

/** 「2027-01-28 09:00–13:00」一行文字。 */
export function lessonLabel(lesson: { date: string; start_time: string; end_time: string }) {
  return `${lesson.date} ${lesson.start_time}–${lesson.end_time}`
}

/** 抽屜的單筆捷徑：有人工排定（非客人指定），或不指定、沒有教練、待人工排課／排定失敗的堂次。 */
export function hasBulkReschedulable(order: Pick<Order, 'reservations'>) {
  return hasManualNonDesignated(order) || order.reservations.some(reservation =>
    !reservation.is_preferred_coach && reservation.preferred_coach_id == null
    && (reservation.status === 'created' || reservation.status === 'manual_assignment_needed' || reservation.status === 'auto_assignment_failed'),
  )
}
