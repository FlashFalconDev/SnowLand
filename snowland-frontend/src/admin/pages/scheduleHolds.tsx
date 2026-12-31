/**
 * 排課月曆的「保留中（待建立）」名額：純顯示，不進 bookings、日統計或教練矩陣。
 */
import type { ScheduleHold } from '../api/schedule'

export interface HoldFilters { resort: string; coach: string; timeFrom: string; timeTo: string }

// 保留到期時間：用瀏覽器本地時間顯示，並標出時區縮寫，避免看成雪場當地時間。
// hourCycle h23：部分 ICU 版本 hour12:false 會在午夜顯示 24:xx。
export function formatHoldExpiry(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return new Intl.DateTimeFormat('zh-TW', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZoneName: 'short',
  }).format(date)
}

// 與正式課程相同的雪場、教練、開始時間篩選；教練篩選時，未指定教練的保留不顯示。
export function groupHoldsByDate(
  holds: ScheduleHold[], filters: HoldFilters, matchesStart: (start: string, from: string, to: string) => boolean,
): Map<string, ScheduleHold[]> {
  const map = new Map<string, ScheduleHold[]>()
  for (const hold of holds) {
    if (filters.resort && hold.resort.name !== filters.resort) continue
    if (filters.coach && !hold.coaches.some(coach => coach.name === filters.coach)) continue
    if (!matchesStart(hold.start_time, filters.timeFrom, filters.timeTo)) continue
    map.set(hold.date, [...(map.get(hold.date) || []), hold])
  }
  return map
}

export function holdAriaSuffix(count: number): string {
  return count > 0 ? `，保留中（待建立）${count} 堂` : ''
}

export function HoldBadge({ count, layout }: { count: number; layout: 'month' | 'day' }) {
  if (count <= 0) return null
  if (layout === 'day') {
    return <div data-testid="hold-badge" className="mb-2 rounded bg-sky-100 px-2 py-1 text-xs font-medium text-sky-800 dark:bg-sky-900/30 dark:text-sky-200">保留中（待建立）{count} 堂</div>
  }
  return <div data-testid="hold-badge" className="mt-1 rounded bg-sky-100 px-1 py-0.5 text-[10px] font-medium text-sky-800 dark:bg-sky-900/30 dark:text-sky-200 sm:px-1.5 sm:text-[11px]"><span className="sm:hidden">保留 </span><span className="hidden sm:inline">保留中（待建立）</span>{count}</div>
}

export function HoldList({ holds }: { holds: ScheduleHold[] }) {
  if (holds.length === 0) return null
  return <div className="border-b border-gray-200 p-3 dark:border-gray-700" data-testid="hold-list">
    <h4 className="mb-2 text-xs font-semibold text-sky-800 dark:text-sky-200">保留中（待建立）· 尚未成為訂單</h4>
    <div className="space-y-2">
      {holds.map(hold => <div key={`${hold.kind || 'capacity'}-${hold.id}`} className="rounded-lg border border-sky-200 bg-sky-50 p-2 text-xs text-sky-900 dark:border-sky-800 dark:bg-sky-900/20 dark:text-sky-100">
        <p className="font-medium">{hold.start_time}–{hold.end_time} · {hold.resort.name}{hold.course_name && ` · ${hold.course_name}`}</p>
        {hold.kind === 'coach_transfer'
          ? <p className="mt-1">接手保留 · 教練：{hold.coaches.map(coach => coach.name).join('、')}</p>
          : <p className="mt-1">連結：{hold.link_title || `#${hold.staff_link_id}`} · 建立者：{hold.created_by || '—'}{hold.coaches.length > 0 && ` · 教練：${hold.coaches.map(coach => coach.name).join('、')}`}</p>}
        <p className="mt-1">保留至 {formatHoldExpiry(hold.expires_at)}</p>
      </div>)}
    </div>
  </div>
}

// 建立／修改／釋放保留後，排課月曆（['admin','bookings']）也要重抓，否則 30 秒內仍是舊資料。
export function invalidateAfterHoldChange(qc: { invalidateQueries: (filters: { queryKey: readonly unknown[] }) => unknown }, linksKey: readonly unknown[]) {
  qc.invalidateQueries({ queryKey: linksKey })
  qc.invalidateQueries({ queryKey: ['admin', 'bookings'] })
}
