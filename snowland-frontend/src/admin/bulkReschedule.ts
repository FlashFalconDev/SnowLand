import type { BulkRescheduleOrderResult, BulkRescheduleOutcome, Order } from './api/orders'

export const BULK_RESCHEDULE_LIMIT = 50

export const BULK_RESCHEDULE_CONFIRM_LINES = [
  '會清掉這些訂單中「人工排定」堂次的原教練，並重新自動排課（與「儲存並 AI 排課」相同）。',
  '排不出來（沒有可用教練或排課失敗）時，會保留原教練與原狀態，不會留下沒有教練的課。',
  '客人指定教練的堂次會被跳過；已鎖定、已開始、團體班、攝影課與不符合自動排課資格的堂次也會跳過並列出原因。',
  '不會寄送任何教練或客人通知。',
]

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

/** 抽屜的單筆捷徑：訂單內有人工排定、非客人指定的堂次才顯示。 */
export function hasManualNonDesignated(order: Pick<Order, 'reservations'>) {
  return order.reservations.some(reservation =>
    reservation.status === 'manually_assigned' && !reservation.is_preferred_coach && reservation.preferred_coach_id != null,
  )
}
