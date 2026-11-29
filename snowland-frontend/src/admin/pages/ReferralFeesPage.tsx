import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Download } from 'lucide-react'
import { Link } from 'react-router-dom'
import { currentClientCode } from '@/utils/tenant'
import { fetchAdminMe } from '../api/auth'
import { downloadReferralReport, fetchReferralReport, referralReportKey, type ReferralRow } from '../api/referralFees'
import { hasAdminPermission } from '../permissions'

const field = 'min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 text-sm dark:border-gray-600 dark:bg-gray-800'
const button = 'min-h-11 rounded-lg border border-gray-300 px-4 text-sm font-medium disabled:opacity-50 dark:border-gray-600'
const cell = 'px-3 py-2 align-top'
const amount = (value: number | null) => value == null ? '—' : value.toLocaleString('zh-TW')

function ReferralOrderRow({ row, statuses, canOpenOrder }: {
  row: ReferralRow; statuses: Record<string, string>; canOpenOrder: boolean
}) {
  return <tr className="border-t border-gray-200 dark:border-gray-700">
    <th scope="row" className={`${cell} whitespace-nowrap text-left font-medium`}>
      {canOpenOrder ? <Link className="text-violet-700 underline dark:text-violet-300"
        to={`/${currentClientCode()}/console/orders?order_id=${row.order_id}`}>{row.order_number}</Link> : row.order_number}
    </th>
    <td className={`${cell} whitespace-nowrap`}>{row.campus}</td>
    <td className={cell}>{row.referrer}</td>
    <td className={`${cell} whitespace-nowrap`}>{row.last_date || '—'}</td>
    <td className={`${cell} text-right tabular-nums`}>{amount(row.base)}</td>
    <td className={cell}>{row.mixed_percent ? '依堂次' : row.percent == null ? '—' : `${row.percent}%`}</td>
    <td className={`${cell} text-right tabular-nums`}>{amount(row.calculated_amount)}</td>
    <td className={`${cell} text-right tabular-nums`}>{amount(row.saved_amount)}</td>
    <td className={`${cell} min-w-28`}>
      {row.status_label}
      {row.note && <p className="mt-1 text-xs text-amber-700 dark:text-amber-300">{row.note}</p>}
    </td>
    <td className={`${cell} min-w-24`}>
      {row.details.length ? <details>
        <summary className="cursor-pointer text-violet-700 dark:text-violet-300">查看明細</summary>
        <ul className="mt-2 min-w-44 space-y-2">
          {row.details.map((detail, index) => <li className="rounded bg-gray-50 p-2 dark:bg-gray-900" key={index}>
            <span className="block">{detail.date} {detail.course}</span>
            <span className="block">{detail.referrer}</span>
            <span className="block">NT$ {amount(detail.base)} × {detail.percent}% = NT$ {amount(detail.amount)}</span>
            {detail.payroll_id && <span className="block">薪資單 #{detail.payroll_id} {statuses[detail.payroll_status ?? '']}</span>}
          </li>)}
        </ul>
      </details> : '—'}
    </td>
  </tr>
}

export default function ReferralFeesPage() {
  const [draft, setDraft] = useState<Record<string, string>>({})
  const [filters, setFilters] = useState<Record<string, string>>({})
  const [pages, setPages] = useState<number[]>([])
  const before = pages[pages.length - 1]
  const { data: me } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const query = useQuery({ queryKey: [...referralReportKey, filters, before], queryFn: () => fetchReferralReport(filters, before) })
  const exportReport = useMutation({ mutationFn: () => downloadReferralReport(filters) })
  const dateError = draft.start && draft.end && draft.start > draft.end
  const options = query.data?.options
  const update = (key: string, value: string) => setDraft(current => ({ ...current, [key]: value }))

  return <div className="space-y-4">
    <header>
      <h1 className="text-xl font-semibold">教練現金介紹費</h1>
      <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">依最後有效堂次日查詢教練薪資中的現金介紹費。會員推薦紅利另由會員制度處理。</p>
    </header>
    <form className="grid gap-3 rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-800 sm:grid-cols-2 xl:grid-cols-5"
      onSubmit={event => {
        event.preventDefault()
        if (dateError) return
        setPages([])
        setFilters(Object.fromEntries(Object.entries(draft).filter(([, value]) => value)))
        exportReport.reset()
      }}>
      <label className="space-y-1 text-sm">校區<select className={field} value={draft.campus || ''} onChange={event => update('campus', event.target.value)}>
        <option value="">全部可查看校區</option>
        {options?.campuses.map(campus => <option key={campus.id} value={campus.id}>{campus.name}</option>)}
      </select></label>
      <label className="space-y-1 text-sm">介紹人<select className={field} value={draft.referrer || ''} onChange={event => update('referrer', event.target.value)}>
        <option value="">全部介紹人</option>
        {options?.referrers.map(person => <option key={person.id} value={person.id}>{person.name}</option>)}
      </select></label>
      <label className="space-y-1 text-sm">最後堂次起日<input type="date" className={field} value={draft.start || ''} onChange={event => update('start', event.target.value)} /></label>
      <label className="space-y-1 text-sm">最後堂次迄日<input type="date" className={field} value={draft.end || ''} onChange={event => update('end', event.target.value)} /></label>
      <label className="space-y-1 text-sm">薪資狀態<select className={field} value={draft.status || ''} onChange={event => update('status', event.target.value)}>
        <option value="">全部狀態</option>
        {Object.entries(options?.statuses || {}).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      {dateError && <p role="alert" className="text-sm text-red-700 dark:text-red-300 sm:col-span-2 xl:col-span-5">起日不能晚於迄日。</p>}
      <div className="flex flex-wrap gap-2 sm:col-span-2 xl:col-span-5">
        <button type="submit" disabled={!!dateError} className={`${button} bg-violet-600 text-white`}>套用篩選</button>
        <button type="button" disabled={!options || query.isFetching || exportReport.isPending} className={`${button} inline-flex items-center gap-2`}
          onClick={() => exportReport.mutate()}><Download size={16} />{exportReport.isPending ? '匯出中…' : '下載 CSV'}</button>
      </div>
      {exportReport.isError && <p role="alert" className="text-sm text-red-700 dark:text-red-300 sm:col-span-2 xl:col-span-5">下載 CSV 失敗，請重試。</p>}
    </form>
    <div className="rounded-xl border border-gray-200 bg-white dark:border-gray-700 dark:bg-gray-800">
      {query.isPending ? <p role="status" className="p-4">載入介紹費中…</p>
        : query.isError ? <p role="alert" className="p-4">無法載入介紹費。 <button type="button" className="underline" onClick={() => query.refetch()}>重試</button></p>
          : !query.data.list.length ? <p className="p-4">沒有符合條件的介紹費訂單。</p>
            : <>
              <p className="px-3 py-2 text-xs text-gray-600 dark:text-gray-300 xl:hidden">左右滑動可查看金額、薪資狀態及課程明細。</p>
              <div className="overflow-x-auto" role="region" aria-label="教練現金介紹費列表" tabIndex={0}>
                <table className="w-full min-w-[980px] text-sm">
                  <thead className="bg-gray-50 text-left text-gray-700 dark:bg-gray-900 dark:text-gray-200">
                    <tr>{['訂單編號', '校區', '介紹人', '最後有效堂次日', '台幣基數', '比例', '試算介紹費（台幣）', '薪資單保存介紹費（台幣）', '薪資狀態', '課程明細']
                      .map(label => <th scope="col" className={`${cell} min-w-16`} key={label}>{label}</th>)}</tr>
                  </thead>
                  <tbody>{query.data.list.map(row => <ReferralOrderRow key={row.order_id} row={row} statuses={query.data.options.statuses}
                    canOpenOrder={hasAdminPermission(me?.user, 'order_view')} />)}</tbody>
                </table>
              </div>
            </>}
    </div>
    {(pages.length > 0 || query.data?.next_before) && <nav aria-label="介紹費列表分頁" className="flex items-center gap-3">
      <button type="button" className={button} disabled={!pages.length || query.isFetching} onClick={() => setPages(current => current.slice(0, -1))}>上一頁</button>
      <span>第 {pages.length + 1} 頁</span>
      <button type="button" className={button} disabled={!query.data?.next_before || query.isFetching} onClick={() => {
        const next = query.data?.next_before
        if (next) setPages(current => [...current, next])
      }}>下一頁</button>
    </nav>}
  </div>
}
