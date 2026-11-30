import type { ScheduleBooking } from '../api/schedule'

const ORDER_COLORS = ['#0f766e', '#9f1239', '#1d4ed8', '#526314', '#9a3412', '#475569']

export const ORDER_DAY_BADGE_CLASS = 'rounded bg-white/80 px-1.5 py-0.5 text-[10px] font-semibold leading-tight text-gray-900 dark:bg-gray-900/70 dark:text-gray-100'

export function getOrderDayBadge(booking: ScheduleBooking) {
  const { event_type, group_id, order_day_count, order_day_index, order_dates_consecutive, order_same_resort } = booking
  if (event_type !== 'course' || group_id == null || !order_day_index || !order_day_count || order_day_count < 2) return null

  const ratio = `${order_day_index}/${order_day_count}`
  const sameResort = order_same_resort === true
  const consecutive = order_dates_consecutive === true
  const status = consecutive ? (sameResort ? '連天同雪場' : '連天 · 換雪場') : '非連天'
  return {
    label: `${ratio} · ${status}`,
    compactLabel: `${ratio} ${consecutive ? (sameResort ? '連' : '換') : '非'}`,
    color: ORDER_COLORS[group_id % ORDER_COLORS.length],
  }
}

function formatOrderDate(date: string) {
  const [, month, day] = date.split('-')
  return `${Number(month)}/${Number(day)}`
}

export function getOrderDaysSummary(booking: ScheduleBooking) {
  const { order_day_count, order_dates, order_dates_consecutive, order_same_resort, order_resort_name } = booking
  if (!order_day_count || order_day_count < 2 || !order_dates?.length) return ''

  const dates = order_dates.map(formatOrderDate)
  const daySummary = order_dates_consecutive
    ? `連續 ${order_day_count} 天（${dates[0]}–${dates[dates.length - 1]}）`
    : `非連天（${dates.join('、')}）`
  if (order_same_resort === false) return `${daySummary} · 換雪場`
  return order_resort_name ? `${daySummary} · 同雪場 ${order_resort_name}` : daySummary
}
