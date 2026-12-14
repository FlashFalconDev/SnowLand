import { useState } from 'react'
import { Download, Search } from 'lucide-react'
import {
  apiErrorText, downloadOrderReport, fetchOrderReport, saveBlob,
  type OrderReport, type OrderReportParams, type ReportGranularity,
} from '../api/orderDates'

const primary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-violet-700 px-4 py-2 text-sm font-semibold text-white hover:bg-violet-800 disabled:cursor-not-allowed disabled:opacity-50'
const secondary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium dark:border-gray-600 disabled:opacity-50'
const field = 'block min-h-11 w-full rounded-lg border border-gray-300 bg-white px-2 dark:border-gray-600 dark:bg-gray-800'
const money = new Intl.NumberFormat('zh-TW', { style: 'currency', currency: 'TWD', maximumFractionDigits: 0 })

function isoDate(date: Date) {
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

export default function OrderMonthlyReportPage() {
  const today = new Date()
  const [start, setStart] = useState(`${today.getFullYear()}-01-01`)
  const [end, setEnd] = useState(isoDate(today))
  const [granularity, setGranularity] = useState<ReportGranularity>('month')
  const [includeTest, setIncludeTest] = useState(false)
  const [report, setReport] = useState<OrderReport | null>(null)
  const [action, setAction] = useState<'load' | 'download' | null>(null)
  const [error, setError] = useState('')

  const params: OrderReportParams = { start, end, granularity, include_test: includeTest ? '1' : undefined }
  const shownGranularity = report?.granularity ?? granularity  // 表頭跟著畫面上已查到的資料，不跟尚未按「查詢」的下拉選單
  const unit = shownGranularity === 'month' ? '月份' : '日期'
  const peak = Math.max(1, ...(report?.rows.map(row => row.orders) ?? [0]))

  async function load() {
    if (action || !start || !end) return
    setAction('load')
    setError('')
    try {
      setReport(await fetchOrderReport(params))
    } catch (failure) {
      setReport(null)
      setError(await apiErrorText(failure, '報表載入失敗，請按「查詢」重試。'))
    } finally {
      setAction(null)
    }
  }

  async function download() {
    if (action || !start || !end) return
    setAction('download')
    setError('')
    try {
      saveBlob(await downloadOrderReport(params), `order-${granularity === 'month' ? 'monthly' : 'daily'}-${start}-${end}.xlsx`)
    } catch (failure) {
      setError(await apiErrorText(failure, 'Excel 下載失敗，請按「下載 Excel」重試。'))
    } finally {
      setAction(null)
    }
  }

  return <div className="space-y-5 text-gray-900 dark:text-gray-100" aria-busy={action !== null}>
    <h1 className="text-2xl font-bold">訂課月報</h1>
    <section className="rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-800 sm:p-5">
      <p className="text-sm text-gray-600 dark:text-gray-300">
        依客人實際下單日期統計（有補「原始訂購日期」用它，否則用系統建立日期，台北時間）。只計仍有有效課程的訂單；金額為有效預約的應付金額加總。
      </p>
      <form className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-4" onSubmit={event => { event.preventDefault(); void load() }}>
        <label className="text-sm">開始日期<input className={field} type="date" required value={start} max={end || undefined} onChange={event => setStart(event.target.value)} /></label>
        <label className="text-sm">結束日期<input className={field} type="date" required value={end} min={start || undefined} onChange={event => setEnd(event.target.value)} /></label>
        <label className="text-sm">統計單位
          <select className={field} value={granularity} onChange={event => setGranularity(event.target.value === 'day' ? 'day' : 'month')}>
            <option value="month">按月</option><option value="day">按日</option>
          </select>
        </label>
        <label className="flex min-h-11 items-center gap-2 self-end text-sm"><input type="checkbox" checked={includeTest} onChange={event => setIncludeTest(event.target.checked)} />含測試訂單</label>
        <div className="flex flex-wrap gap-2 sm:col-span-2 lg:col-span-4">
          <button type="submit" className={primary} disabled={Boolean(action) || !start || !end}><Search size={16} />{action === 'load' ? '查詢中…' : '查詢'}</button>
          <button type="button" className={secondary} disabled={Boolean(action) || !start || !end} onClick={() => void download()}><Download size={16} />{action === 'download' ? '下載中…' : '下載 Excel'}</button>
        </div>
      </form>
      {error && <p role="alert" className="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-800 dark:bg-red-950 dark:text-red-200">{error}</p>}
    </section>
    {report && <section aria-label="訂課統計結果" className="rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-800 sm:p-5">
      <dl className="grid grid-cols-3 gap-2 sm:gap-3">
        {[['訂單數', `${report.totals.orders} 張`], ['訂課人數', `${report.totals.participants} 人`], ['訂單金額', money.format(report.totals.amount)]].map(([label, value]) =>
          <div key={label} className="rounded-lg bg-gray-50 p-3 dark:bg-gray-900">
            <dt className="text-xs text-gray-600 dark:text-gray-300 sm:text-sm">{label}</dt><dd className="mt-1 break-words text-base font-semibold sm:text-lg">{value}</dd>
          </div>)}
      </dl>
      <div className="mt-4 overflow-x-auto">
        <table className="w-full text-left text-sm">
          <caption className="sr-only">{report.start} 至 {report.end} 按{shownGranularity === 'month' ? '月' : '日'}統計</caption>
          <thead><tr className="border-b border-gray-200 dark:border-gray-700">
            <th scope="col" className="px-2 py-2 font-medium">{unit}</th>
            <th scope="col" className="px-2 py-2 text-right font-medium">訂單數</th>
            <th scope="col" className="px-2 py-2 text-right font-medium">訂課人數</th>
            <th scope="col" className="px-2 py-2 text-right font-medium">訂單金額</th>
          </tr></thead>
          <tbody>
            {report.rows.map(row => <tr key={row.period} className="border-b border-gray-100 dark:border-gray-700" data-period={row.label}>
              <th scope="row" className="whitespace-nowrap px-2 py-2 font-medium">
                {row.label}
                <span aria-hidden className="mt-1 block h-1.5 rounded bg-violet-300 dark:bg-violet-600" style={{ width: `${Math.round(row.orders / peak * 100)}%` }} />
              </th>
              <td className="px-2 py-2 text-right tabular-nums">{row.orders}</td>
              <td className="px-2 py-2 text-right tabular-nums">{row.participants}</td>
              <td className="whitespace-nowrap px-2 py-2 text-right tabular-nums">{money.format(row.amount)}</td>
            </tr>)}
          </tbody>
          <tfoot><tr className="font-semibold">
            <th scope="row" className="px-2 py-2">合計</th>
            <td className="px-2 py-2 text-right tabular-nums">{report.totals.orders}</td>
            <td className="px-2 py-2 text-right tabular-nums">{report.totals.participants}</td>
            <td className="whitespace-nowrap px-2 py-2 text-right tabular-nums">{money.format(report.totals.amount)}</td>
          </tr></tfoot>
        </table>
      </div>
    </section>}
  </div>
}
