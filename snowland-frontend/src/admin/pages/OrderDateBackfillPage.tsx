import { useState } from 'react'
import { Download, Upload } from 'lucide-react'
import {
  applyBackfill, apiErrorText, downloadBackfillTemplate, previewBackfill, saveBlob,
  type BackfillResult, type BackfillRow,
} from '../api/orderDates'

const card = 'rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800'
const primary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-violet-700 px-4 py-2 text-sm font-semibold text-white hover:bg-violet-800 disabled:cursor-not-allowed disabled:opacity-50'
const secondary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium dark:border-gray-600 disabled:opacity-50'

const statusLabel: Record<BackfillRow['status'], string> = {
  ok: '可套用', overwrite: '會覆蓋既有日期', unchanged: '與現有相同', error: '錯誤',
}
const statusColor: Record<BackfillRow['status'], string> = {
  ok: 'text-emerald-700 dark:text-emerald-300', overwrite: 'text-amber-800 dark:text-amber-300',
  unchanged: 'text-gray-600 dark:text-gray-300', error: 'font-semibold text-red-700 dark:text-red-300',
}

export default function OrderDateBackfillPage() {
  const [file, setFile] = useState<File | null>(null)
  const [result, setResult] = useState<BackfillResult | null>(null)
  const [applied, setApplied] = useState<number | null>(null)
  const [confirmOverwrite, setConfirmOverwrite] = useState(false)
  const [action, setAction] = useState<'template' | 'preview' | 'apply' | null>(null)
  const [error, setError] = useState('')

  const summary = result?.summary
  const blocked = !summary || summary.errors > 0 || summary.will_change === 0
  const needsOverwriteConfirm = (summary?.overwrite ?? 0) > 0

  async function download() {
    setAction('template')
    setError('')
    try {
      saveBlob(await downloadBackfillTemplate(), 'original-order-date-template.xlsx')
    } catch (failure) {
      setError(await apiErrorText(failure, '範本下載失敗，請按「下載範本」重試。'))
    } finally {
      setAction(null)
    }
  }

  function choose(next: File | null) {
    setFile(next)
    setResult(null)
    setApplied(null)
    setConfirmOverwrite(false)
    setError('')
  }

  async function preview() {
    if (!file || action) return
    setAction('preview')
    setError('')
    setApplied(null)
    setConfirmOverwrite(false)
    try {
      setResult(await previewBackfill(file))
    } catch (failure) {
      setResult(null)
      setError(await apiErrorText(failure, '預覽失敗，請檢查檔案後按「預覽」重試。'))
    } finally {
      setAction(null)
    }
  }

  async function apply() {
    if (!file || blocked || action || (needsOverwriteConfirm && !confirmOverwrite)) return
    setAction('apply')
    setError('')
    try {
      const done = await applyBackfill(file, confirmOverwrite)
      setResult(done)
      setApplied(done.applied ?? 0)
    } catch (failure) {
      const reason = await apiErrorText(failure, '套用失敗，整批都沒有寫入。請按「確認套用」重試。')
      if ((failure as { response?: { status?: number } }).response?.status === 409) {
        // 預覽之後訂單可能被別人改過：清掉舊預覽，請使用者手動重新預覽。
        setResult(null)
        setError(`${reason} 畫面上的預覽可能已過期，請重新按「預覽」確認最新內容。`)
      } else {
        setError(reason)
      }
    } finally {
      setAction(null)
    }
  }

  return <div className="space-y-5 text-gray-900 dark:text-gray-100" aria-busy={action !== null}>
    <h1 className="text-2xl font-bold">批次補原始訂購日期</h1>
    <section className={card}>
      <h2 className="text-lg font-semibold">1. 下載範本並填寫</h2>
      <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
        匯入的舊訂單，訂購日期會變成匯入當天。這裡用「訂單編號」對應訂單，補上客人實際下單的日期，之後的訂單篩選、匯出與訂課月報都會用這個日期。
        不會更動訂單編號與系統建立時間。支援 .xlsx 與 .csv，日期可填 YYYY-MM-DD 或 YYYY/MM/DD（可加時間，例如 2025-12-20 14:30）。
      </p>
      <button type="button" className={secondary + ' mt-3'} disabled={Boolean(action)} onClick={() => void download()}>
        <Download size={16} />{action === 'template' ? '下載中…' : '下載範本'}
      </button>
    </section>
    <section className={card}>
      <h2 className="text-lg font-semibold">2. 上傳並預覽</h2>
      <form className="mt-3 flex flex-wrap items-end gap-3" onSubmit={event => { event.preventDefault(); void preview() }}>
        <div>
          <label htmlFor="backfill-file" className="block text-sm font-medium">選擇檔案</label>
          <input id="backfill-file" type="file" accept=".xlsx,.csv" className="mt-2 block max-w-full text-sm"
            disabled={Boolean(action)} onChange={event => choose(event.target.files?.[0] ?? null)} />
        </div>
        <button type="submit" className={primary} disabled={!file || Boolean(action)}>
          <Upload size={16} />{action === 'preview' ? '預覽中…' : '預覽'}
        </button>
      </form>
      {error && <p role="alert" className="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-800 dark:bg-red-950 dark:text-red-200">{error}</p>}
    </section>
    {result && summary && <section className={card} aria-labelledby="backfill-preview">
      <h2 id="backfill-preview" className="text-lg font-semibold">{applied === null ? '預覽結果' : '套用結果'}</h2>
      <dl className="mt-3 grid grid-cols-2 gap-3 md:grid-cols-5">
        {[['檔案列數', summary.total], ['可對應訂單', summary.mappable], ['找不到訂單', summary.not_found],
          ['日期有問題', summary.bad_date], ['會覆蓋既有值', summary.overwrite]].map(([label, value]) =>
          <div key={label} className="rounded-lg bg-gray-50 p-3 dark:bg-gray-900">
            <dt className="text-sm text-gray-600 dark:text-gray-300">{label}</dt><dd className="mt-1 text-lg font-semibold">{value} 筆</dd>
          </div>)}
      </dl>
      {applied !== null && <p role="status" className="mt-3 rounded-lg bg-emerald-50 p-3 text-sm font-medium text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">已套用，共更新 {applied} 張訂單的原始訂購日期。</p>}
      {applied === null && summary.errors > 0 && <p role="alert" className="mt-3 text-sm font-medium text-red-700 dark:text-red-300">有 {summary.errors} 列錯誤。只要有錯誤就不能套用，請改檔後重新上傳預覽。</p>}
      <ul aria-label="逐列結果" className="mt-3 max-h-[28rem] space-y-2 overflow-y-auto sm:hidden">
        {result.rows.map(row => <li key={row.row_number} className="break-words rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
          <p className="font-medium">第 {row.row_number} 列 · {row.order_number || '（空白）'}</p>
          <p className={statusColor[row.status]}>{statusLabel[row.status]}</p>
          <p>{row.new_value ? `原始訂購日期：${row.new_value}` : `填寫內容：${row.input_date || '（空白）'}`}</p>
          {row.message_zh && <p className="text-gray-600 dark:text-gray-300">{row.message_zh}</p>}
        </li>)}
      </ul>
      <div className="mt-3 hidden max-h-[28rem] overflow-auto rounded-lg border border-gray-200 dark:border-gray-700 sm:block">
        <table className="w-full text-left text-sm">
          <thead className="sticky top-0 bg-gray-50 dark:bg-gray-900"><tr>
            {['列', '訂單編號', '填寫的日期', '套用後', '目前', '狀態與說明'].map(head => <th key={head} scope="col" className="px-3 py-2 font-medium">{head}</th>)}
          </tr></thead>
          <tbody>
            {result.rows.map(row => <tr key={row.row_number} className="border-t border-gray-200 align-top dark:border-gray-700">
              <td className="px-3 py-2">{row.row_number}</td>
              <td className="px-3 py-2 font-mono">{row.order_number || '—'}</td>
              <td className="px-3 py-2">{row.input_date || '—'}</td>
              <td className="px-3 py-2">{row.new_value || '—'}</td>
              <td className="px-3 py-2">{row.old_value || '—'}</td>
              <td className="px-3 py-2"><span className={statusColor[row.status]}>{statusLabel[row.status]}</span>{row.message_zh && <span className="block text-gray-600 dark:text-gray-300">{row.message_zh}</span>}</td>
            </tr>)}
          </tbody>
        </table>
      </div>
      {applied === null && <div className="mt-4 space-y-3">
        {needsOverwriteConfirm && <label className="flex min-h-11 items-start gap-2 text-sm">
          <input type="checkbox" className="mt-1" checked={confirmOverwrite} disabled={Boolean(action)} onChange={event => setConfirmOverwrite(event.target.checked)} />
          我了解有 {summary.overwrite} 張訂單已經有原始訂購日期，套用後會被檔案裡的日期覆蓋。
        </label>}
        <button type="button" className={primary} disabled={blocked || Boolean(action) || (needsOverwriteConfirm && !confirmOverwrite)} onClick={() => void apply()}>
          {action === 'apply' ? '套用中…' : `確認套用（${summary.will_change} 張）`}
        </button>
        <p className="text-xs text-gray-500 dark:text-gray-400">所有列在同一次作業內一起寫入；中途失敗會全部還原，不會只更新一部分。</p>
      </div>}
    </section>}
  </div>
}
