import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Download, Search } from 'lucide-react'
import {
  reconcileOrders, type ReconcileColumns, type ReconcileGrade, type ReconcileItem, type ReconcileOrder, type ReconcileResult,
  type ReconcileRole,
} from '../api/orderImport'

const card = 'rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800'
const primary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-violet-700 px-4 py-2 text-sm font-semibold text-white hover:bg-violet-800 disabled:cursor-not-allowed disabled:opacity-50'
const secondary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium dark:border-gray-600 disabled:opacity-50'
const field = 'mt-1 block w-full rounded-lg border border-gray-300 px-3 py-2 text-sm dark:border-gray-600 dark:bg-gray-900'

export const gradeOrder: ReconcileGrade[] = [
  'missing', 'archived_only', 'needs_review', 'name_only', 'key_mismatch', 'likely_created', 'confirmed', 'invalid',
]
const gradeTone: Record<ReconcileGrade, string> = {
  missing: 'text-red-700 dark:text-red-300',
  archived_only: 'text-red-700 dark:text-red-300',
  needs_review: 'text-amber-800 dark:text-amber-300',
  name_only: 'text-amber-800 dark:text-amber-300',
  key_mismatch: 'text-amber-800 dark:text-amber-300',
  likely_created: 'text-gray-700 dark:text-gray-200',
  confirmed: 'text-green-800 dark:text-green-300',
  invalid: 'text-red-700 dark:text-red-300',
}
const roles: [ReconcileRole, string][] = [['key', '舊單號'], ['name', '訂購人'], ['date', '上課日期']]
type Filter = 'all' | ReconcileGrade

function errorMessage(error: unknown) {
  const response = error as { response?: { data?: { detail?: unknown, columns?: unknown }, status?: number } }
  if (response?.response?.status === 403) return '目前沒有對單權限（限總部），或此學校已停用匯入。'
  const detail = response?.response?.data?.detail
  return typeof detail === 'string' ? detail : '檢查失敗，請確認網路後按「重新檢查」。'
}

function errorColumns(error: unknown) {
  const columns = (error as { response?: { data?: { columns?: unknown } } })?.response?.data?.columns
  return Array.isArray(columns) && columns.every(label => typeof label === 'string') ? columns as string[] : []
}

function orderLabel(order: ReconcileOrder) {
  return `${order.display_number}（${order.order_number}）`
}

function cell(value: string) {
  // 防止 Excel 把開頭為 = + - @ 的內容當公式執行。
  const safe = /^[=+\-@\t\r]/.test(value) ? `'${value}` : value
  return /[",\r\n]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe
}

/** 由結果 JSON 產生 CSV（含 UTF-8 BOM，Excel 可直接開啟）。 */
export function reconcileCsv(result: ReconcileResult) {
  const header = ['分級', '檔案列號', '檔案舊單號', '檔案姓名', '檔案日期', '系統單號', '系統訂單編號', '校區', '系統課程日期', '狀態', '說明']
  const lines = [header]
  for (const item of result.results) {
    const orders = item.orders.length ? item.orders : [null]
    for (const order of orders) {
      lines.push([
        item.grade_label, item.row_numbers.join('、'), item.source_number, item.name, item.dates.join('、'),
        order?.display_number ?? '', order?.order_number ?? '', order?.campus ?? '', order?.dates.join('、') ?? '',
        order?.status_label ?? '', item.note,
      ])
    }
  }
  for (const order of result.system_only) {
    lines.push([
      '系統有、檔案沒有', '', order.source_numbers.join('、'), order.contact_name, '', order.display_number,
      order.order_number, order.campus, order.dates.join('、'), order.status_label, '',
    ])
  }
  return '﻿' + lines.map(line => line.map(cell).join(',')).join('\r\n') + '\r\n'
}

function OrderLinks({ orders, clientCode }: { orders: ReconcileOrder[], clientCode: string }) {
  if (!orders.length) return <>—</>
  return <ul className="space-y-1">
    {orders.map(order => <li key={order.id}>
      <Link className="font-semibold text-violet-700 underline dark:text-violet-300"
        to={'/' + clientCode + '/console/orders/edit?order_id=' + order.id}>{orderLabel(order)}</Link>
      <span className="block text-xs text-gray-600 dark:text-gray-300">
        {[order.campus, order.status_label, order.dates.join('、')].filter(Boolean).join(' · ')}
        {order.cancelled_dates.length > 0 && ` · 已取消 ${order.cancelled_dates.join('、')}`}
      </span>
    </li>)}
  </ul>
}

export function ReconcileResults({ result, clientCode }: { result: ReconcileResult, clientCode: string }) {
  const [filter, setFilter] = useState<Filter>('all')
  const visible = result.results.filter(item => filter === 'all' || item.grade === filter)
  const counts = result.summary.grades
  function download() {
    const url = URL.createObjectURL(new Blob([reconcileCsv(result)], { type: 'text/csv;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = 'order-reconcile.csv'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  return <div className="mt-5 space-y-4">
    <p role="status" className="text-sm">
      檔案共 {result.summary.rows} 列、{result.summary.orders} 筆訂單；未建立 {counts.missing} 筆、需人工確認 {counts.needs_review} 筆。
      {result.header_row ? ` 表頭在第 ${result.header_row} 列。` : ' 沒有表頭，從第 1 列開始讀。'}
    </p>
    <div className="flex flex-wrap gap-2" role="group" aria-label="篩選分級">
      <button type="button" aria-pressed={filter === 'all'} className={filter === 'all' ? primary : secondary}
        onClick={() => setFilter('all')}>全部 {result.results.length}</button>
      {gradeOrder.filter(grade => counts[grade] > 0).map(grade => <button key={grade} type="button" aria-pressed={filter === grade}
        className={filter === grade ? primary : secondary} onClick={() => setFilter(grade)}>
        {result.grade_labels[grade]} {counts[grade]}
      </button>)}
      <button type="button" className={secondary} onClick={download}><Download size={16} />下載 CSV</button>
    </div>
    <div className="max-h-[36rem] overflow-auto rounded-lg border border-gray-200 dark:border-gray-700">
      <table className="w-full min-w-[48rem] text-left text-sm">
        <thead className="sticky top-0 bg-gray-50 dark:bg-gray-900"><tr>
          {['分級', '列號', '檔案舊單號', '檔案姓名', '檔案日期', '系統訂單', '說明'].map(label =>
            <th key={label} scope="col" className="whitespace-nowrap px-3 py-2">{label}</th>)}
        </tr></thead>
        <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
          {visible.map((item: ReconcileItem) => <tr key={item.row_number}>
            <td className={'min-w-28 px-3 py-2 align-top font-semibold ' + gradeTone[item.grade]}>
              {item.grade_label}
              {item.flags.includes('cancelled') && <span className="block text-xs font-normal">已建立（已取消）</span>}
            </td>
            <td className="px-3 py-2 align-top">{item.row_numbers.join('、')}</td>
            <td className="max-w-40 break-words px-3 py-2 align-top">{item.source_number || '—'}</td>
            <td className="max-w-40 break-words px-3 py-2 align-top">{item.name || '—'}</td>
            <td className="px-3 py-2 align-top">{item.dates.join('、') || '—'}</td>
            <td className="px-3 py-2 align-top"><OrderLinks orders={item.orders} clientCode={clientCode} /></td>
            <td className="px-3 py-2 align-top">{item.note || '—'}</td>
          </tr>)}
          {visible.length === 0 && <tr><td colSpan={7} className="p-4 text-center text-gray-600 dark:text-gray-300">沒有符合篩選的資料。</td></tr>}
        </tbody>
      </table>
    </div>
    <details className="text-sm">
      <summary className="min-h-11 cursor-pointer py-2 font-medium">
        系統有、檔案沒有：{result.system_only.length} 張{result.date_range && `（${result.date_range[0]} 至 ${result.date_range[1]} 有課的匯入單）`}
      </summary>
      {result.system_only_truncated && <p className="text-amber-800 dark:text-amber-300">筆數太多，只列前 1,000 張。</p>}
      <ul className="max-h-64 space-y-2 overflow-auto">
        {result.system_only.map(order => <li key={order.id}>
          <OrderLinks orders={[order]} clientCode={clientCode} />
          <span className="text-gray-600 dark:text-gray-300">舊單號 {order.source_numbers.join('、') || '—'} · {order.contact_name || '—'}</span>
        </li>)}
        {result.system_only.length === 0 && <li className="text-gray-600 dark:text-gray-300">沒有。</li>}
      </ul>
    </details>
  </div>
}

export default function OrderReconcileCard({ clientCode }: { clientCode: string }) {
  const [mode, setMode] = useState<'file' | 'text'>('file')
  const [file, setFile] = useState<File | null>(null)
  const [text, setText] = useState('')
  const [year, setYear] = useState('')
  const [columns, setColumns] = useState<ReconcileColumns | null>(null)
  const [labels, setLabels] = useState<string[]>([])
  const [result, setResult] = useState<ReconcileResult | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const ready = mode === 'file' ? file !== null : text.trim() !== ''

  function reset() {
    setResult(null)
    setError('')
    setColumns(null)
    setLabels([])
  }

  async function run() {
    if (!ready || busy) return
    if (mode === 'file' && file && !/\.(xlsx|csv)$/i.test(file.name)) {
      setError('請選擇 .xlsx 或 .csv 檔案。')
      return
    }
    if (mode === 'file' && file && file.size > 5 * 1024 * 1024) {
      setError('檔案不可超過 5 MB。')
      return
    }
    setBusy(true)
    setError('')
    try {
      const data = await reconcileOrders(mode === 'file' && file ? { file } : { text }, {
        columns, year: /^\d{4}$/.test(year) ? Number(year) : null,
      })
      setResult(data)
      setLabels(data.columns)
    } catch (err) {
      setResult(null)
      setError(errorMessage(err))
      const found = errorColumns(err)
      if (found.length) setLabels(found)
    } finally {
      setBusy(false)
    }
  }

  function chooseColumn(role: ReconcileRole, value: string) {
    const base: ReconcileColumns = columns ?? result?.used_columns ?? { key: null, name: null, date: null }
    setColumns({ ...base, [role]: value === '' ? null : Number(value) })
  }

  const current = columns ?? result?.used_columns ?? null
  return <section className={card} aria-labelledby="order-reconcile">
    <h2 id="order-reconcile" className="flex items-center gap-2 text-lg font-semibold"><Search size={18} />對單：檢查哪些訂單還沒建立</h2>
    <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
      上傳 Excel／CSV 或貼上清單（要有舊單號或訂購人，可加上課日期），系統會列出哪些訂單還沒建立；只讀取比對，不會改任何資料。
    </p>
    <div className="mt-3 flex flex-wrap gap-2" role="group" aria-label="對單資料來源">
      {([['file', '上傳檔案'], ['text', '貼上文字']] as const).map(([value, label]) => <button key={value} type="button"
        aria-pressed={mode === value} className={mode === value ? primary : secondary} disabled={busy}
        onClick={() => { setMode(value); reset() }}>{label}</button>)}
    </div>
    <form className="mt-4 grid gap-3" onSubmit={event => { event.preventDefault(); void run() }}>
      {mode === 'file' ? <div>
        <label htmlFor="order-reconcile-file" className="block text-sm font-medium">選擇清單檔案</label>
        <input id="order-reconcile-file" type="file" accept=".xlsx,.csv" className="mt-2 block max-w-full text-sm" disabled={busy}
          onChange={event => { setFile(event.target.files?.[0] ?? null); reset() }} />
        <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">Excel 或 CSV，最多 5 MB、5,000 列。表頭可用「訂單編號」「訂購人」「上課日期」等名稱。</p>
      </div> : <label className="block text-sm font-medium">貼上清單（每行一筆，可用 Tab 或逗號分隔；第一行可放欄名）
        <textarea className={field} rows={6} value={text} disabled={busy} placeholder={'訂單編號\t訂購人\t上課日期\nA-001\t王小明\t2027/01/10'}
          onChange={event => { setText(event.target.value); setResult(null) }} />
      </label>}
      <label className="block max-w-xs text-sm font-medium">年份（日期只有月／日時才填）
        <input className={field} inputMode="numeric" maxLength={4} value={year} disabled={busy} placeholder="例如 2027"
          onChange={event => setYear(event.target.value.replace(/\D/g, ''))} />
      </label>
      {labels.length > 0 && <fieldset className="grid gap-2 sm:grid-cols-3">
        <legend className="mb-1 text-sm font-medium">指定欄位（自動判斷不對時再改）</legend>
        {roles.map(([role, label]) => <label key={role} className="text-sm">{label}
          <select className={field} value={current?.[role] ?? ''} disabled={busy}
            onChange={event => chooseColumn(role, event.target.value)}>
            <option value="">不使用</option>
            {labels.map((column, index) => <option key={index} value={index}>{column}</option>)}
          </select>
        </label>)}
      </fieldset>}
      <div className="flex flex-wrap gap-2">
        <button type="submit" className={primary} disabled={!ready || busy}>
          <Search size={16} />{busy ? '檢查中…' : result ? '用目前設定重新檢查' : '開始檢查'}
        </button>
      </div>
    </form>
    {error && <div role="alert" className="mt-4 rounded-lg bg-red-50 p-4 text-sm text-red-800 dark:bg-red-950 dark:text-red-200">
      <p>{error}</p>
      <button type="button" className={secondary + ' mt-2'} disabled={!ready || busy} onClick={() => void run()}>重新檢查</button>
    </div>}
    {result && <ReconcileResults key={JSON.stringify(result.summary)} result={result} clientCode={clientCode} />}
  </section>
}
