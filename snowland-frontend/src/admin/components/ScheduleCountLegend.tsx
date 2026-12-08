export const FREE_COACH_LABEL = '校區整日未排且未休教練數'
export const FREE_COACH_HINT = `${FREE_COACH_LABEL}（整個校區，不受雪場、教練、時間篩選影響）`
export const EVENT_COUNT_HINT = '符合篩選的事件數'

export default function ScheduleCountLegend() {
  return <ul aria-label="月曆數字說明" className="space-y-1 border-b border-gray-200 px-3 py-2 text-[11px] leading-5 text-gray-600 dark:border-gray-700 dark:text-gray-300 sm:text-xs">
    <li><span className="font-semibold text-emerald-700 dark:text-emerald-300">綠色數字</span>＝{FREE_COACH_HINT}。</li>
    <li><span className="font-semibold text-violet-600 dark:text-violet-300">紫色數字</span>＝{EVENT_COUNT_HINT}（雪場、教練、開始時間）。</li>
    <li>兩個數字都不是前台可販售的課程名額。點日期看明細。</li>
  </ul>
}
