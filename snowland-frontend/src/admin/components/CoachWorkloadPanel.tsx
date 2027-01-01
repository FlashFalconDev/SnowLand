import { useEffect, useState } from 'react'
import { useOutletContext } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { payrollMonthRange } from '@/utils/payrollDates'
import { formatAbilityLevel } from '@/utils/learningProgress'
import type { AdminUser } from '../api/auth'
import { hasAdminPermission } from '../permissions'
import {
  exportResortDaily, fetchCoachWorkload, fetchCoachWorkloadLessons,
  type CoachWorkloadDiscipline, type CoachWorkloadLesson, type CoachWorkloadQuery, type CoachWorkloadRow,
} from '../api/schedule'

const formatHours = (seconds: number) => `${(seconds / 3600).toLocaleString('zh-TW', { maximumFractionDigits: 2 })} 小時`
const formatShare = (seconds: number, total: number) => (total ? seconds / total : 0).toLocaleString('zh-TW', { style: 'percent', maximumFractionDigits: 1 })
const inputClass = 'mt-1 min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 dark:border-gray-600 dark:bg-gray-900'
const schedulingSourceLabel = { checkout: '新單排課', console: '後台 AI 排課', rejection: '拒接後重派' }
const disciplineLabel: Record<CoachWorkloadDiscipline, string> = { snowboard: '單板', ski: '雙板', unknown: '未分類' }

export function DisciplineLine({ seconds }: { seconds: CoachWorkloadRow['discipline_seconds'] }) {
  return (
    <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">
      單板 {formatHours(seconds.snowboard)} · 雙板 {formatHours(seconds.ski)}{seconds.unknown > 0 && ` · 未分類 ${formatHours(seconds.unknown)}`}
    </p>
  )
}

const csvCell = (value: string | number) => {
  const text = String(value)
  const safe = /^[=+\-@\t\r]/.test(text) ? `'${text}` : text
  return /[",\r\n]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe
}

export function lessonsCsv(lessons: CoachWorkloadLesson[]) {
  const header = ['日期', '開始', '結束', '時數', '訂單編號', '校區', '雪場', '課程', '單雙板', '預約狀態', '客人指定', '付款狀態', '共用班']
  const rows = lessons.map(lesson => [
    lesson.date, lesson.start_time, lesson.end_time, lesson.seconds / 3600, lesson.order_sn, lesson.campus,
    lesson.resort, lesson.course_name, disciplineLabel[lesson.discipline], lesson.status_label,
    lesson.specified ? '是' : '否', lesson.payment_status_label,
    lesson.shared_class ? `是（${lesson.merged_rows} 筆預約合計 1 堂）` : '否',
  ])
  return `\uFEFF${[header, ...rows].map(row => row.map(csvCell).join(',')).join('\r\n')}\r\n`
}

function downloadLessons(name: string, query: CoachWorkloadQuery, lessons: CoachWorkloadLesson[]) {
  const url = URL.createObjectURL(new Blob([lessonsCsv(lessons)], { type: 'text/csv;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `coach-lessons-${name}-${query.start}-${query.end}.csv`
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function CoachLessonTable({ lessons }: { lessons: CoachWorkloadLesson[] }) {
  if (!lessons.length) return <p className="mt-2">這段期間沒有計入統計的堂次。</p>
  return (
    <div className="mt-2 overflow-x-auto">
      <table className="min-w-full text-left text-sm">
        <thead><tr className="border-b border-gray-200 dark:border-gray-700">
          {['日期', '時間', '時數', '訂單編號', '校區／雪場', '課程', '單雙板', '預約狀態', '客人指定', '付款', '共用班'].map(label => <th key={label} scope="col" className="whitespace-nowrap px-2 py-1 font-semibold">{label}</th>)}
        </tr></thead>
        <tbody>
          {lessons.map(lesson => <tr key={lesson.booking_id} className="border-b border-gray-100 dark:border-gray-700">
            <td className="whitespace-nowrap px-2 py-1">{lesson.date}</td>
            <td className="whitespace-nowrap px-2 py-1 tabular-nums">{lesson.start_time}–{lesson.end_time}</td>
            <td className="whitespace-nowrap px-2 py-1 tabular-nums">{formatHours(lesson.seconds)}</td>
            <td className="whitespace-nowrap px-2 py-1 tabular-nums">{lesson.order_sn}</td>
            <td className="px-2 py-1">{lesson.campus || '—'}／{lesson.resort || '—'}</td>
            <td className="px-2 py-1">{lesson.course_name || '—'}</td>
            <td className="whitespace-nowrap px-2 py-1">{disciplineLabel[lesson.discipline]}</td>
            <td className="whitespace-nowrap px-2 py-1">{lesson.status_label}</td>
            <td className="whitespace-nowrap px-2 py-1">{lesson.specified ? '是' : '否'}</td>
            <td className="whitespace-nowrap px-2 py-1">{lesson.payment_status_label}</td>
            <td className="whitespace-nowrap px-2 py-1">{lesson.shared_class ? `是（${lesson.merged_rows} 筆預約合計 1 堂）` : '否'}</td>
          </tr>)}
        </tbody>
      </table>
    </div>
  )
}

function CoachLessons({ coach, query }: { coach: CoachWorkloadRow; query: CoachWorkloadQuery }) {
  const [open, setOpen] = useState(false)
  const name = coach.name || `教練 #${coach.id}`
  const lessons = useQuery({
    queryKey: ['admin', 'coach-workload-lessons', coach.id, query],
    queryFn: () => fetchCoachWorkloadLessons(coach.id, query),
    enabled: open,
    retry: false,
    refetchOnWindowFocus: false,
  })
  return (
    <details className="mt-2 text-sm" onToggle={event => { if (event.currentTarget.open) setOpen(true) }}>
      <summary className="min-h-8 cursor-pointer font-medium text-violet-700 dark:text-violet-300">查看 {name} 的堂次明細</summary>
      <div className="mt-2 text-gray-700 dark:text-gray-300">
        {lessons.isFetching && <p role="status">正在載入堂次明細…</p>}
        {lessons.isError && !lessons.isFetching && <div role="alert" className="flex flex-wrap items-center gap-2 text-red-700 dark:text-red-300">
          <span>無法載入堂次明細。</span>
          <button type="button" className="min-h-9 rounded-lg border border-red-300 px-3 font-semibold" onClick={() => void lessons.refetch()}>重試</button>
        </div>}
        {lessons.data && !lessons.isError && <>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p>{lessons.data.start} 至 {lessons.data.end} · 共 {lessons.data.lessons.length} 堂 · 合計 {formatHours(lessons.data.total_seconds)}</p>
            <button type="button" disabled={!lessons.data.lessons.length} className="min-h-9 rounded-lg border border-violet-300 px-3 font-semibold text-violet-700 disabled:opacity-50 dark:text-violet-300" onClick={() => lessons.data && downloadLessons(name, query, lessons.data.lessons)}>下載 CSV</button>
          </div>
          <CoachLessonTable lessons={lessons.data.lessons} />
        </>}
      </div>
    </details>
  )
}

export function SeasonLine({ settings }: { settings: NonNullable<CoachWorkloadRow['settings']> }) {
  const ratio = Number(settings.hour_ratio)
  return (
    <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">
      整季累計（排課用）{formatHours(settings.season_seconds ?? 0)}
      {ratio !== 1 && ` · 比例 ${settings.hour_ratio} → 比較用 ${formatHours(settings.season_adjusted_seconds ?? 0)}`}
      {settings.snowboard_share_pct !== null && ` · 單板占比目標 ${settings.snowboard_share_pct}%`}
    </p>
  )
}

function CoachSettings({ settings }: { settings: NonNullable<CoachWorkloadRow['settings']> }) {
  return (
    <div className="mt-3 space-y-3 text-sm text-gray-700 dark:text-gray-300">
      <dl className="grid gap-2 sm:grid-cols-2">
        <div><dt className="font-semibold">接課狀態</dt><dd>{settings.availability}</dd></div>
        <div><dt className="font-semibold">自動排課</dt><dd>{settings.auto_assignment_enabled ? '參與' : '停用'}</dd></div>
        <div><dt className="font-semibold">可用校區</dt><dd>{settings.campuses.join('、') || '未設定'}</dd></div>
        <div><dt className="font-semibold">授課語言</dt><dd>{settings.languages.join('、') || '未設定'}</dd></div>
        <div><dt className="font-semibold">支援教練</dt><dd>{settings.is_support_coach ? '是（不占線上名額、不自動排課）' : '否'}</dd></div>
        <div><dt className="font-semibold">客人可指定</dt><dd>{settings.customer_selectable ? '可指定' : '不開放'}</dd></div>
        <div><dt className="font-semibold">教練端課表可見範圍</dt><dd>{settings.schedule_visibility}</dd></div>
      </dl>
      <p>教練分派權重 {settings.assignment_score}（未設定雪場權重時使用）</p>
      <div>
        <h4 className="font-semibold">雪場設定</h4>
        {settings.resorts.length ? <ul className="mt-1 space-y-1">
          {settings.resorts.map(resort => <li key={resort.id}>{resort.name} · 優先順序 {resort.priority} · 分派權重 {resort.weight} · 雪場自動排課{resort.auto_assignment_enabled ? '開啟' : '關閉'}</li>)}
        </ul> : <p>目前範圍內未設定雪場</p>}
      </div>
      <div>
        <h4 className="font-semibold">課程資格</h4>
        {settings.courses.length ? <ul className="mt-1 space-y-1">
          {settings.courses.map(course => <li key={course.id}>{course.name} · 接課順序 {course.order} · 可接程度 {course.ability_levels.map(formatAbilityLevel).join('、') || '未設定'} · 價格等級 {course.price_level}</li>)}
        </ul> : <p>未設定課程資格</p>}
      </div>
    </div>
  )
}

async function exportErrorText(error: unknown) {
  const data = (error as { response?: { data?: unknown } })?.response?.data
  try {
    const body = data instanceof Blob ? JSON.parse(await data.text()) : data
    const detail = body && typeof body === 'object' ? Object.values(body as Record<string, unknown>).flat()[0] : null
    if (typeof detail === 'string' && detail) return `匯出失敗：${detail}`
  } catch {
    // Fall through to the generic text.
  }
  return '匯出失敗，請確認日期範圍與權限後再按一次。'
}

export function ResortDailyExport({ resorts, initial }: {
  resorts: { id: number; display_name: string }[]
  initial: { start: string; end: string }
}) {
  const [form, setForm] = useState({ start: initial.start, end: initial.end, resort_id: '', include_unpaid: false })
  const [exporting, setExporting] = useState(false)
  const [error, setError] = useState('')
  const download = async (format: 'csv' | 'xlsx') => {
    if (exporting) return
    if (!form.start || !form.end || form.end < form.start) {
      setError('請填寫有效起訖日期，結束日須在開始日之後或同一天。')
      return
    }
    if (Date.parse(form.end) - Date.parse(form.start) >= 366 * 86400000) {
      setError('請選擇 366 天內的起訖日期。')
      return
    }
    setError('')
    setExporting(true)
    try {
      const blob = await exportResortDaily(form, format)
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `SnowLand-resort-daily-${form.start}-${form.end}${form.include_unpaid ? '-with-unpaid' : '-paid'}.${format}`
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (exportError) {
      setError(await exportErrorText(exportError))
    } finally {
      setExporting(false)
    }
  }
  return (
    <section aria-labelledby="resort-daily-title" className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
      <h3 id="resort-daily-title" className="font-semibold">匯出每日雪場堂數／人數</h3>
      <p className="mt-1 text-gray-600 dark:text-gray-300">依上課日期、雪場分列堂數、學員人次（每堂）、不重複學員與單板／雙板／未分類；團體班同時段只算一堂。預設只算已付款，不含取消、逾期與退款未付款、測試訂單。只計已排教練的課；待確認付款算未付款。</p>
      <div className="mt-2 grid gap-3 sm:grid-cols-2 xl:grid-cols-6">
        <label>開始日期<input className={inputClass} type="date" value={form.start} onChange={event => setForm({ ...form, start: event.target.value })} /></label>
        <label>結束日期<input className={inputClass} type="date" value={form.end} onChange={event => setForm({ ...form, end: event.target.value })} /></label>
        <label>雪場<select className={inputClass} value={form.resort_id} onChange={event => setForm({ ...form, resort_id: event.target.value })}>
          <option value="">全部雪場</option>
          {resorts.map(resort => <option key={resort.id} value={resort.id}>{resort.display_name}</option>)}
        </select></label>
        <label className="flex min-h-11 items-center gap-2 self-end">
          <input type="checkbox" className="h-5 w-5" checked={form.include_unpaid} onChange={event => setForm({ ...form, include_unpaid: event.target.checked })} />
          含未付款已排課
        </label>
        <button type="button" disabled={exporting} onClick={() => void download('csv')} className="min-h-11 self-end rounded-lg border border-violet-300 px-4 font-semibold text-violet-700 disabled:opacity-50 dark:text-violet-300">匯出 CSV</button>
        <button type="button" disabled={exporting} onClick={() => void download('xlsx')} className="min-h-11 self-end rounded-lg bg-violet-700 px-4 font-semibold text-white disabled:opacity-50">匯出 Excel</button>
      </div>
      {exporting && <p role="status" className="mt-2 text-gray-600 dark:text-gray-300">正在產生檔案…</p>}
      {error && <p role="alert" className="mt-2 text-red-700 dark:text-red-300">{error}</p>}
    </section>
  )
}

export default function CoachWorkloadPanel() {
  const user = useOutletContext<AdminUser>()
  const canExport = user?.is_superuser === true || (
    user?.role === 'hq_admin' && user.can_view_all_campuses === true && hasAdminPermission(user, 'analytics')
  )
  const [month] = useState(payrollMonthRange)
  const [filters, setFilters] = useState({ start: month.first, end: month.last, resort_id: '', until_today: false })
  const [applied, setApplied] = useState(filters)
  const [lastResorts, setLastResorts] = useState<NonNullable<Awaited<ReturnType<typeof fetchCoachWorkload>>>['resorts']>([])
  const [formError, setFormError] = useState('')
  const [sort, setSort] = useState('most')
  const report = useQuery({
    queryKey: ['admin', 'coach-workload', applied],
    queryFn: () => fetchCoachWorkload(applied),
    retry: false,
    refetchOnWindowFocus: false,
  })
  const data = report.data
  useEffect(() => {
    if (data) setLastResorts(data.resorts)
  }, [data])
  const coaches = data?.coaches ?? []
  const ranked = sort === 'least' ? [...coaches].sort((a, b) => a.assigned_seconds - b.assigned_seconds) : coaches
  const total = coaches.reduce((sum, coach) => sum + coach.assigned_seconds, 0)
  const highest = coaches[0]?.assigned_seconds ?? 0
  const lowest = coaches[coaches.length - 1]?.assigned_seconds ?? 0
  const resorts = data?.resorts ?? lastResorts

  return (
    <section aria-labelledby="coach-workload-title" className="space-y-4 rounded-xl border border-gray-200 bg-white p-4 text-gray-900 dark:border-gray-700 dark:bg-gray-800 dark:text-white sm:p-5">
      <div>
        <h2 id="coach-workload-title" className="text-lg font-semibold">教練排課統計</h2>
        <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">依上課日期和目前選取的校區統計，起訖日都算入。</p>
        <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">總時數＝已排課（含未來、含未付款）；已完課＝已按完課；勾「只算到今天」就只算到今天。</p>
      </div>
      <form className="grid gap-3 sm:grid-cols-2 xl:grid-cols-6" onSubmit={event => {
        event.preventDefault()
        if (!filters.start || !filters.end || filters.end < filters.start) {
          setFormError('請填寫有效起訖日期，結束日須在開始日之後或同一天。')
          return
        }
        if (Date.parse(filters.end) - Date.parse(filters.start) >= 366 * 86400000) {
          setFormError('請選擇 366 天內的起訖日期。')
          return
        }
        setFormError('')
        if (filters.start === applied.start && filters.end === applied.end && filters.resort_id === applied.resort_id
          && filters.until_today === applied.until_today) {
          void report.refetch()
        } else {
          setApplied(filters)
        }
      }}>
        <label className="text-sm">開始日期<input className={inputClass} type="date" value={filters.start} onChange={event => setFilters({ ...filters, start: event.target.value })} /></label>
        <label className="text-sm">結束日期<input className={inputClass} type="date" value={filters.end} onChange={event => setFilters({ ...filters, end: event.target.value })} /></label>
        <label className="text-sm">統計雪場<select className={inputClass} value={filters.resort_id} onChange={event => setFilters({ ...filters, resort_id: event.target.value })}>
          <option value="">全部雪場</option>
          {resorts.map(resort => <option key={resort.id} value={resort.id}>{resort.display_name}</option>)}
        </select></label>
        <label className="text-sm">時數排序<select className={inputClass} value={sort} onChange={event => setSort(event.target.value)}>
          <option value="most">由多到少</option>
          <option value="least">由少到多</option>
        </select></label>
        <label className="flex min-h-11 items-center gap-2 self-end text-sm">
          <input type="checkbox" className="h-5 w-5" checked={filters.until_today} onChange={event => {
            const untilToday = event.target.checked
            setFilters({ ...filters, until_today: untilToday })
            setApplied({ ...applied, until_today: untilToday })
          }} />
          只算到今天
        </label>
        <button type="submit" className="min-h-11 self-end rounded-lg bg-violet-700 px-4 text-sm font-semibold text-white hover:bg-violet-800">查詢統計</button>
      </form>
      {formError && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{formError}</p>}
      {canExport && <ResortDailyExport resorts={resorts} initial={{ start: month.first, end: month.last }} />}
      {report.isFetching && <p role="status" className="text-sm text-gray-600 dark:text-gray-300">正在查詢排課統計…</p>}
      {report.isError && <p role="alert" className="text-sm text-red-700 dark:text-red-300">無法載入排課統計，請確認校區權限或重試。</p>}
      {data?.scheduling_metrics && !report.isError && <section aria-labelledby="scheduling-metrics-title" className="rounded-lg bg-gray-50 p-3 text-sm dark:bg-gray-900">
        <h3 id="scheduling-metrics-title" className="font-semibold">AI 排課執行耗時</h3>
        <p className="mt-1 text-gray-600 dark:text-gray-300">依執行日統計 {applied.start} 至 {applied.end}；涵蓋全租戶，不受校區、雪場篩選影響。每次排課計一筆，包含未排成功，不是教練授課時數。</p>
        <dl className="mt-3 grid gap-3 sm:grid-cols-3">
          {data.scheduling_metrics.map(row => <div key={row.source}>
            <dt>{schedulingSourceLabel[row.source]}</dt>
            <dd className="font-semibold tabular-nums">{row.run_count} 次 · {row.average_ms === null ? '無紀錄' : `平均 ${(row.average_ms / 1000).toFixed(3)} 秒`}</dd>
          </div>)}
        </dl>
      </section>}
      <details className="rounded-lg border border-gray-200 px-3 py-2 text-sm dark:border-gray-700">
        <summary className="min-h-8 cursor-pointer font-semibold">時數怎麼算？排課設定怎麼看？</summary>
        <ul className="space-y-2 pb-2 pl-4 text-gray-700 dark:text-gray-300">
          <li>總排課時數包含已排、待教練確認和完課的滑雪課程。仍保留排課的未付款課程也會算入。指定、待確認、已完課是其中的明細，同一團體班只計一次。統計按課表時段長度計算，平均值包含表中零時數的教練。</li>
          <li>新單、AI 排課和教練拒接後重派都用同一套順序。先檢查自動排課開關、校區、雪場、語言、可接程度、課程限定名單或最低等級、休假及時段；客人指定與人工排定的課不會被移動，但會算進該教練的時數。符合條件的教練依序比較：</li>
          <li>① 同一張單的連續天盡量排同一位教練，只有這位教練的整季時數（調整後）比最少的人多出超過差距帶（預設 2 小時）才換人。② 可直接接課的優先於需確認接課。③ 整季時數：該堂上課日期所在季（預設 11/1–4/30，總部可在教練名冊頁設定）全租戶已上完與未來已排的時數，除以教練的時數比例，越少越優先；差距在差距帶內視為相同。④ 單板占比：有設定目標的教練，排了會超過目標的優先度較低，只是次要考量。⑤ 該堂那一週已排的時數。⑥ 課程接課順序。⑦ 分派權重（數字越小越優先，系統不會自動調整）。季外的課沒有整季時數，直接從 ⑤ 開始比。</li>
          <li>「整季累計（排課用）」顯示今天所在季（季外時為下一季）的全租戶累計，與自動排課看到的數字相同，不受上方日期、校區、雪場篩選影響。</li>
          <li>客人可指定、教練端課表可見範圍各自控制名單與顯示。展開個別教練即可查看目前設定。</li>
        </ul>
      </details>
      {data && !report.isError && (data.has_visible_dates ? <>
        <p className="text-sm text-gray-600 dark:text-gray-300">統計區間 {data.start} 至 {data.end}{data.until_today && '（只算到今天）'}</p>
        {data.scheduling_season && <p className="text-sm text-gray-600 dark:text-gray-300">整季累計（排課用）：{data.scheduling_season.start} 至 {data.scheduling_season.end}，全租戶，差距帶 {data.scheduling_season.band_hours} 小時</p>}
        <dl className="grid grid-cols-2 gap-2 rounded-lg bg-gray-50 p-3 text-sm dark:bg-gray-900 sm:grid-cols-4">
          <div><dt>教練人數</dt><dd className="font-semibold">{coaches.length} 位</dd></div>
          <div><dt>總排課時數</dt><dd className="font-semibold">{formatHours(total)}</dd></div>
          <div><dt>平均排課時數</dt><dd className="font-semibold">{formatHours(coaches.length ? total / coaches.length : 0)}</dd></div>
          <div><dt>最高與最低差距</dt><dd className="font-semibold">{formatHours(highest - lowest)}</dd></div>
        </dl>
        {ranked.length ? <div className="space-y-2" aria-label="教練時數比較">
          {ranked.map(coach => <article key={coach.id} className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="break-words font-semibold">{coach.name || `教練 #${coach.id}`}</h3>
              <p className="text-sm font-semibold tabular-nums">{formatHours(coach.assigned_seconds)} · {coach.lesson_count} 堂 · 占 {formatShare(coach.assigned_seconds, total)}</p>
            </div>
            <div aria-hidden="true" className="mt-2 h-2 overflow-hidden rounded-full bg-gray-100 dark:bg-gray-700">
              <div className="h-full rounded-full bg-violet-600 dark:bg-violet-400" style={{ width: `${highest ? coach.assigned_seconds / highest * 100 : 0}%` }} />
            </div>
            <DisciplineLine seconds={coach.discipline_seconds} />
            {coach.settings && coach.settings.season_seconds !== null && <SeasonLine settings={coach.settings} />}
            <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">已完課 {formatHours(coach.completed_seconds)} · 待確認 {formatHours(coach.pending_seconds)} · 客人指定 {formatHours(coach.specified_seconds)}{coach.leave_days !== null && ` · 核准休假 ${coach.leave_days} 天`}</p>
            {coach.settings && <details className="mt-2 text-sm">
              <summary className="min-h-8 cursor-pointer font-medium text-violet-700 dark:text-violet-300">查看 {coach.name || `教練 #${coach.id}`} 的排課設定</summary>
              <CoachSettings settings={coach.settings} />
            </details>}
            <CoachLessons coach={coach} query={applied} />
          </article>)}
        </div> : <p className="text-sm text-gray-600 dark:text-gray-300">這個篩選範圍沒有可比較的教練。</p>}
      </> : <p className="text-sm text-gray-600 dark:text-gray-300">選取的區間沒有您可查看的排課日期。</p>)}
    </section>
  )
}
