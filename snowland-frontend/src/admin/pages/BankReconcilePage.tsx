import { useState } from 'react'
import { Download, RotateCcw, Upload } from 'lucide-react'
import { bankErrorHeaders, previewBankReconcile, type BankColumnPicks, type BankReconcilePreview, type BankRow } from '../api/bankReconcile'
import {
  bankFilterCounts, bankTierLabels, buildBankReconcileCsv, describeChange, filterBankRows, type BankTierFilter,
} from '../utils/bankReconcileCsv'

const card = 'rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800'
const primary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-violet-700 px-4 py-2 text-sm font-semibold text-white hover:bg-violet-800 disabled:cursor-not-allowed disabled:opacity-50'
const secondary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium dark:border-gray-600 disabled:opacity-50'
const input = 'mt-1 block w-full rounded-lg border border-gray-300 px-3 py-2 text-sm dark:border-gray-600 dark:bg-gray-900'
const money = new Intl.NumberFormat('zh-TW', { style: 'currency', currency: 'TWD', maximumFractionDigits: 0 })
const filters: BankTierFilter[] = ['all', 'T1', 'T2', 'T3', 'T4', 'unmatched', 'conflict']
const filterLabels: Record<BankTierFilter, string> = { ...bankTierLabels, all: '全部', conflict: '有衝突' }
const skippedLabels = {
  withdrawal: '提款／支出', fee: '手續費', non_positive: '金額為 0', invalid_date: '日期無法辨識', invalid_amount: '金額無法辨識',
} as const

function errorMessage(error: unknown) {
  const response = error as { response?: { data?: { detail?: unknown }, status?: number } }
  if (response?.response?.status === 403) return '目前沒有銀行對帳權限（需「對帳與差額」且可管理全校區的總部人員）。'
  const detail = response?.response?.data?.detail
  return typeof detail === 'string' ? detail : '預覽失敗，請確認網路後按「重試」，或重新選擇檔案。'
}

function BankRowCard({ row }: { row: BankRow }) {
  const conflict = row.flags.length > 0
  return <li className={'rounded-lg border p-3 text-sm ' + (conflict
    ? 'border-red-300 bg-red-50 dark:border-red-700 dark:bg-red-950'
    : 'border-gray-200 dark:border-gray-700')}>
    <p className="font-medium">
      第 {row.row_number} 列 · {row.bank_date} · {money.format(row.amount)}
      {row.tails.length > 0 && ` · 末五碼 ${row.tails.join('、')}`}
      <span className="ml-2 rounded bg-gray-100 px-2 py-0.5 text-xs dark:bg-gray-700">{bankTierLabels[row.tier]}</span>
    </p>
    {row.memo && <p className="mt-1 break-all text-gray-600 dark:text-gray-300">銀行摘要：{row.memo}</p>}
    {!row.matches.length && <p className="mt-1 font-semibold text-amber-800 dark:text-amber-300">金額待確認：系統找不到對應的匯款訂單</p>}
    {row.matches.map(match => <div key={match.payment_id} className="mt-2 rounded border border-gray-200 p-2 dark:border-gray-700">
      <p>
        <strong>{match.order_number}</strong> · {match.campus || '未指定校區'} · {match.contact_name || '未填聯絡人'}
        {' · '}{match.payment_status_label} · 應收 {money.format(match.expected_amount)}
      </p>
      <p className="text-gray-600 dark:text-gray-300">
        系統後五碼 {match.system_account || '（空白）'} · 系統入帳日 {match.system_posted_date || '（空白）'}
        {' · '}下單 {match.order_created_date}{match.first_lesson_date && ` · 首堂 ${match.first_lesson_date}`}
      </p>
      {match.changes.length > 0 && <p>建議：{match.changes.map(describeChange).join('；')}</p>}
      {match.suggest_only && <p className="text-amber-800 dark:text-amber-300">只是建議，需人工判斷</p>}
      {match.flag_labels.map(label => <p key={label} className="font-semibold text-red-700 dark:text-red-300">⚠ {label}</p>)}
    </div>)}
    {row.match_total > row.matches.length && <p className="mt-1 text-red-700 dark:text-red-300">另有 {row.match_total - row.matches.length} 張候選訂單未列出</p>}
  </li>
}

export default function BankReconcilePage() {
  const [file, setFile] = useState<File | null>(null)
  const [tolerance, setTolerance] = useState('3')
  const [picks, setPicks] = useState({ date: '', amount: '', memo: '' })
  const [preview, setPreview] = useState<BankReconcilePreview | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [filter, setFilter] = useState<BankTierFilter>('all')
  const [fileHeaders, setFileHeaders] = useState<string[]>([])
  const headerChoices = preview ? preview.headers : fileHeaders
  const toleranceDays = Number(tolerance)
  const validTolerance = /^\d{1,2}$/.test(tolerance) && toleranceDays <= 31

  async function run() {
    if (!file || busy) return
    if (!/\.(xlsx|csv)$/i.test(file.name)) {
      setError('請選擇 .xlsx 或 .csv 檔案（舊版 .xls 請先另存成 .xlsx）。')
      return
    }
    if (file.size > 5 * 1024 * 1024) {
      setError('檔案不可超過 5 MB。')
      return
    }
    if (!validTolerance) {
      setError('日期容許天數須為 0 至 31。')
      return
    }
    const columns: BankColumnPicks = {
      date: picks.date.trim() || undefined,
      amount: picks.amount.trim() || undefined,
      memo: picks.memo.split(/[,，、]/).map(name => name.trim()).filter(Boolean),
    }
    setBusy(true)
    setError('')
    try {
      setPreview(await previewBankReconcile(file, toleranceDays, columns))
      setFilter('all')
      setFileHeaders([])
    } catch (err) {
      setPreview(null)
      setError(errorMessage(err))
      setFileHeaders(bankErrorHeaders(err))
    } finally {
      setBusy(false)
    }
  }

  function download() {
    if (!preview) return
    const url = URL.createObjectURL(new Blob([buildBankReconcileCsv(preview)], { type: 'text/csv;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = `bank-reconcile-${preview.date_range.start || 'empty'}_${preview.date_range.end || 'empty'}.csv`
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  const counts = preview ? bankFilterCounts(preview.rows) : null
  const visible = preview ? filterBankRows(preview.rows, filter) : []

  return <div className="space-y-5 text-gray-900 dark:text-gray-100" aria-busy={busy}>
    <h1 className="text-2xl font-bold">銀行對帳（預覽）</h1>
    <p role="note" className="rounded-lg bg-sky-50 p-4 text-sm text-sky-900 dark:bg-sky-950 dark:text-sky-100">
      這一步只預覽，不會改任何訂單。銀行檔只在這次比對使用，不會存進系統。
    </p>
    <section className={card}>
      <h2 className="text-lg font-semibold">上傳銀行明細</h2>
      <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
        從網銀下載存款明細（.xlsx 或 .csv，最多 5 MB、5,000 列）。系統會自動找「交易日期」「存入金額」「摘要／備註／對方帳號」欄位；
        找不到時請在下方「欄位指定」填銀行檔的欄位名稱。
      </p>
      <form className="mt-4 grid gap-3 md:grid-cols-2" onSubmit={event => { event.preventDefault(); void run() }}>
        <label className="text-sm font-medium">銀行檔
          <input type="file" accept=".xlsx,.csv" className="mt-1 block max-w-full text-sm" disabled={busy}
            onChange={event => { setFile(event.target.files?.[0] ?? null); setPreview(null); setError(''); setFileHeaders([]) }} />
        </label>
        <label className="text-sm font-medium">日期容許天數（±）
          <input className={input} inputMode="numeric" value={tolerance} disabled={busy}
            onChange={event => setTolerance(event.target.value)} />
        </label>
        <details className="md:col-span-2 text-sm" open={fileHeaders.length > 0 || undefined}>
          <summary className="cursor-pointer font-medium">欄位指定（選填）</summary>
          <div className="mt-2 grid gap-3 md:grid-cols-3">
            <label>日期欄名稱<input className={input} list="bank-headers" value={picks.date} disabled={busy}
              onChange={event => setPicks({ ...picks, date: event.target.value })} /></label>
            <label>存入金額欄名稱<input className={input} list="bank-headers" value={picks.amount} disabled={busy}
              onChange={event => setPicks({ ...picks, amount: event.target.value })} /></label>
            <label>備註欄名稱（可多個，用逗號分開）<input className={input} value={picks.memo} disabled={busy}
              onChange={event => setPicks({ ...picks, memo: event.target.value })} /></label>
          </div>
          {fileHeaders.length > 0 && <p className="mt-2 text-gray-600 dark:text-gray-300">檔案裡讀到的欄位：{fileHeaders.join('、')}</p>}
          {headerChoices.length > 0 && <datalist id="bank-headers">{headerChoices.map(name => <option key={name} value={name} />)}</datalist>}
        </details>
        <div className="flex flex-wrap gap-2 md:col-span-2">
          <button type="submit" className={primary} disabled={!file || busy}>
            <Upload size={16} />{busy ? '比對中…' : preview ? '重新預覽' : '上傳並預覽'}
          </button>
          {preview && <button type="button" className={secondary} onClick={download}>
            <Download size={16} />下載完整對帳表（CSV）
          </button>}
        </div>
      </form>
    </section>

    {error && <div role="alert" className="flex flex-wrap items-center gap-3 rounded-lg bg-red-50 p-4 text-sm text-red-800 dark:bg-red-950 dark:text-red-200">
      <span>{error}</span>
      {file && <button type="button" className={secondary} disabled={busy} onClick={() => void run()}>
        <RotateCcw size={16} />重試
      </button>}
    </div>}

    {preview && counts && <>
      <section className={card}>
        <h2 className="text-lg font-semibold">比對摘要</h2>
        <p className="mt-2 text-sm">
          銀行入帳 {preview.summary.bank_rows} 筆（{preview.date_range.start} 至 {preview.date_range.end}），
          日期容許 ±{preview.tolerance_days} 天。使用欄位：日期「{preview.columns.date}」、金額「{preview.columns.amount}」
          {preview.columns.memo.length > 0 && `、備註「${preview.columns.memo.join('、')}」`}。
        </p>
        {preview.summary.skipped_total > 0 && <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">
          已略過 {preview.summary.skipped_total} 列：{Object.entries(skippedLabels)
            .filter(([key]) => preview.summary.skipped[key as keyof typeof skippedLabels] > 0)
            .map(([key, label]) => `${label} ${preview.summary.skipped[key as keyof typeof skippedLabels]}`).join('、')}
        </p>}
        <div className="mt-3 flex flex-wrap gap-2" role="group" aria-label="依分級篩選">
          {filters.map(value => <button key={value} type="button" aria-pressed={filter === value}
            className={(filter === value ? primary : secondary) + (value === 'conflict' && counts.conflict ? ' text-red-700 dark:text-red-300' : '')}
            onClick={() => setFilter(value)}>{filterLabels[value]}（{counts[value]}）</button>)}
        </div>
      </section>

      <section className={card}>
        <h2 className="text-lg font-semibold">銀行入帳（{visible.length}）</h2>
        {visible.length ? <ul className="mt-3 space-y-2">{visible.map(row => <BankRowCard key={row.row_number} row={row} />)}</ul>
          : <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">這個分級沒有資料。</p>}
      </section>

      <section className={card}>
        <h2 className="text-lg font-semibold">系統未入帳（{preview.unposted.length}）</h2>
        <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">銀行檔期間內下單、匯款未付款或待確認但沒有對到銀行入帳的訂單，以及已付款但沒填入帳日的訂單。</p>
        {preview.unposted.length > 0 && <ul className="mt-3 space-y-2 text-sm">{preview.unposted.map(item =>
          <li key={item.payment_id} className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
            <strong>{item.order_number}</strong> · {item.campus || '未指定校區'} · {item.contact_name || '未填聯絡人'} · {item.payment_status_label}
            {' · '}應收 {money.format(item.expected_amount)} · 後五碼 {item.system_account || '（空白）'} · 下單 {item.order_created_date}
            <p className="text-amber-800 dark:text-amber-300">{item.reason}</p>
          </li>)}</ul>}
      </section>
    </>}
  </div>
}
