import { useState } from 'react'
import { CheckSquare, Download, RotateCcw, Undo2, Upload } from 'lucide-react'
import { useSiteLocale } from '../../contexts/SiteLocale'
import {
  applyBankReconcile, bankErrorHeaders, previewBankReconcile, revertBankReconcile,
  type BankApplyItem, type BankApplyResponse, type BankAppliedEntry, type BankColumnPicks, type BankMatch,
  type BankReconcilePreview, type BankRow,
} from '../api/bankReconcile'
import {
  bankFilterCounts, bankTierLabels, buildBankReconcileCsv, describeChange, filterBankRows, type BankTierFilter,
} from '../utils/bankReconcileCsv'
import {
  appliedElsewhereHint, bulkSafeKeys, buildApplyItem, needsConfirmation, overwriteChanges, plannedChanges, rowTakenByOther, selectedPairs,
  selectionKey, type BankSelection,
} from '../utils/bankReconcileApply'
import BankReconcileRecentPanel from '../components/BankReconcileRecentPanel'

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

function errorMessage(error: unknown, fallback = '預覽失敗，請確認網路後按「重試」，或重新選擇檔案。') {
  const response = error as { response?: { data?: { detail?: unknown }, status?: number } }
  if (response?.response?.status === 403) return '目前沒有銀行對帳權限（需「對帳與差額」且可管理全校區的總部人員）。'
  const detail = response?.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

interface MatchControls {
  selected: Record<string, BankSelection>
  overwrite: Record<string, boolean>
  applied: ReadonlySet<string>
  disabled: boolean
  onToggle: (row: BankRow, match: BankMatch, checked: boolean) => void
  onOverwrite: (row: BankRow, match: BankMatch, checked: boolean) => void
}

function MatchSelect({ row, match, controls }: { row: BankRow; match: BankMatch; controls: MatchControls }) {
  const { t } = useSiteLocale()
  const key = selectionKey(row, match)
  const applied = match.applied || controls.applied.has(key)
  const overwriteOptions = overwriteChanges(row, match)
  const planned = plannedChanges(row, match, !!controls.overwrite[key])
  const confirmFirst = needsConfirmation(row, match)
  const taken = !applied && rowTakenByOther(row, match, controls.selected, controls.applied)
  const elsewhere = applied ? '' : appliedElsewhereHint(match)
  return <div className="mt-2 space-y-1 border-t border-gray-100 pt-2 dark:border-gray-700">
    {applied && <p className="font-semibold text-emerald-700 dark:text-emerald-300">✓ 已套用</p>}
    {elsewhere && <p className="text-amber-700 dark:text-amber-300">{elsewhere}</p>}
    {overwriteOptions.length > 0 && !applied && <label className="flex items-start gap-2">
      <input type="checkbox" className="mt-1" checked={!!controls.overwrite[key]} disabled={controls.disabled}
        onChange={event => controls.onOverwrite(row, match, event.target.checked)} />
      <span>{t('確認覆蓋入帳日 {old} → {next}', { old: overwriteOptions[0].old ?? '', next: overwriteOptions[0].new })}</span>
    </label>}
    {!applied && planned.length > 0 && <label className="flex items-start gap-2 font-medium">
      <input type="checkbox" className="mt-1" checked={!!controls.selected[key]} disabled={controls.disabled || taken}
        aria-label={`勾選套用 ${match.order_number}`}
        onChange={event => controls.onToggle(row, match, event.target.checked)} />
      <span>勾選套用{confirmFirst && '（建議列，需逐筆確認）'}
        {taken && <span className="ml-1 text-gray-600 dark:text-gray-300">（這筆銀行入帳已勾選或已套用另一張訂單，一筆入帳只能銷一張單）</span>}</span>
    </label>}
  </div>
}

function BankRowCard({ row, controls }: { row: BankRow; controls?: MatchControls }) {
  const { t } = useSiteLocale()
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
      {!match.blocked_reasons?.length && match.changes.length > 0 && <p>建議：{match.changes.map(describeChange).join('；')}</p>}
      {match.suggest_only && !match.blocked_reasons?.length && <p className="text-amber-800 dark:text-amber-300">只是建議，需人工判斷</p>}
      {match.flag_labels.filter(label => !match.blocked_reasons?.some(reason => reason.detail === label))
        .map(label => <p key={label} className="font-semibold text-red-700 dark:text-red-300">⚠ {t(label)}</p>)}
      {match.blocked_reasons?.map(({ code, detail }) => <p key={code} className="font-semibold text-red-700 dark:text-red-300">
        {t('暫停套用：{reason}', { reason: t(detail) })}
      </p>)}
      {!match.applied && !match.blocked_reasons?.length && !plannedChanges(row, match, true).length
        && <p className="text-gray-600 dark:text-gray-300">{t('這筆付款沒有可套用的變更。')}</p>}
      {controls && <MatchSelect row={row} match={match} controls={controls} />}
    </div>)}
    {row.match_total > row.matches.length && <p className="mt-1 text-red-700 dark:text-red-300">另有 {row.match_total - row.matches.length} 張候選訂單未列出</p>}
  </li>
}

export default function BankReconcilePage() {
  const { t } = useSiteLocale()
  const [file, setFile] = useState<File | null>(null)
  const [tolerance, setTolerance] = useState('3')
  const [picks, setPicks] = useState({ date: '', amount: '', memo: '' })
  const [preview, setPreview] = useState<BankReconcilePreview | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [filter, setFilter] = useState<BankTierFilter>('all')
  const [fileHeaders, setFileHeaders] = useState<string[]>([])
  const [selected, setSelected] = useState<Record<string, BankSelection>>({})
  const [overwrite, setOverwrite] = useState<Record<string, boolean>>({})
  const [confirming, setConfirming] = useState<{ row: BankRow; match: BankMatch } | null>(null)
  const [applying, setApplying] = useState(false)
  const [applyError, setApplyError] = useState('')
  const [applyResult, setApplyResult] = useState<BankApplyResponse | null>(null)
  const [appliedKeys, setAppliedKeys] = useState<string[]>([])
  const [lastApply, setLastApply] = useState<BankApplyItem[] | null>(null)
  const [reverting, setReverting] = useState<string | null>(null)
  const [revertMessage, setRevertMessage] = useState('')
  const [revertedIds, setRevertedIds] = useState<string[]>([])
  const [refreshToken, setRefreshToken] = useState(0)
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
      resetApply()
    } catch (err) {
      setPreview(null)
      setError(errorMessage(err))
      setFileHeaders(bankErrorHeaders(err))
    } finally {
      setBusy(false)
    }
  }

  function resetApply() {
    setSelected({})
    setOverwrite({})
    setConfirming(null)
    setApplyError('')
    setApplyResult(null)
    setAppliedKeys([])
    setLastApply(null)
  }

  function toggle(row: BankRow, match: BankMatch, checked: boolean) {
    const key = selectionKey(row, match)
    if (checked && !plannedChanges(row, match, !!overwrite[key]).length) return
    if (checked && rowTakenByOther(row, match, selected, new Set(appliedKeys))) return
    if (!checked) {
      const next = { ...selected }
      delete next[key]
      setSelected(next)
    } else if (needsConfirmation(row, match)) {
      setConfirming({ row, match })
    } else {
      setSelected({ ...selected, [key]: { overwrite: !!overwrite[key], confirmed: false } })
    }
  }

  function toggleOverwrite(row: BankRow, match: BankMatch, checked: boolean) {
    const key = selectionKey(row, match)
    setOverwrite({ ...overwrite, [key]: checked })
    // A different set of changes must be confirmed again.
    const next = { ...selected }
    delete next[key]
    setSelected(next)
  }

  function confirmSelection() {
    if (!confirming) return
    const key = selectionKey(confirming.row, confirming.match)
    setSelected({ ...selected, [key]: { overwrite: !!overwrite[key], confirmed: true } })
    setConfirming(null)
  }

  function selectSafe() {
    if (!preview) return
    const next = { ...selected }
    const applied = new Set(appliedKeys)
    for (const row of preview.rows) {
      for (const match of row.matches) {
        const key = selectionKey(row, match)
        if (bulkSafeKeys([row], applied).includes(key) && !rowTakenByOther(row, match, next, applied)) {
          next[key] = { overwrite: false, confirmed: false }
        }
      }
    }
    setSelected(next)
  }

  async function sendApply(items: BankApplyItem[]) {
    if (!preview || applying || !items.length) return
    setApplying(true)
    setApplyError('')
    setLastApply(items)
    try {
      const result = await applyBankReconcile(items, preview.tolerance_days)
      setApplyResult(result)
      setAppliedKeys([...appliedKeys, ...result.results.flatMap(item =>
        item.status === 'applied' ? [`${item.bank_row}:${item.payment_id}`] : [])])
      setSelected({})
      setLastApply(null)
      setRefreshToken(refreshToken + 1)
    } catch (err) {
      setApplyError(errorMessage(err, '尚未收到套用結果。請先查看最近套用紀錄，再決定是否重試。'))
    } finally {
      setApplying(false)
    }
  }

  async function revert(paymentId: number, entryId: string, label: string) {
    if (reverting) return
    setReverting(entryId)
    setRevertMessage('')
    try {
      const result = await revertBankReconcile(paymentId, entryId)
      setRevertedIds([...revertedIds, entryId])
      setRevertMessage([`已還原 ${label}。`, ...result.notes].join(' '))
    } catch (err) {
      setRevertMessage(errorMessage(err, '還原失敗，請確認網路後再按一次「還原」。'))
    } finally {
      setReverting(null)
      setRefreshToken(refreshToken + 1)
    }
  }

  function download() {
    if (!preview) return
    const url = URL.createObjectURL(new Blob([buildBankReconcileCsv(preview, new Set(appliedKeys))], { type: 'text/csv;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = `bank-reconcile-${preview.date_range.start || 'empty'}_${preview.date_range.end || 'empty'}.csv`
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  const counts = preview ? bankFilterCounts(preview.rows) : null
  const visible = preview ? filterBankRows(preview.rows, filter) : []
  const appliedSet = new Set(appliedKeys)
  const pairs = preview ? selectedPairs(preview.rows, selected) : []
  const safeCount = preview ? bulkSafeKeys(preview.rows, appliedSet).length : 0
  const controls: MatchControls = {
    selected, overwrite, applied: appliedSet, disabled: applying || busy,
    onToggle: toggle, onOverwrite: toggleOverwrite,
  }
  const confirmingChanges = confirming
    ? plannedChanges(confirming.row, confirming.match, !!overwrite[selectionKey(confirming.row, confirming.match)]) : []
  const onRecentRevert = (entry: BankAppliedEntry) => void revert(entry.payment_id, entry.entry_id, entry.order_number)

  return <div className="space-y-5 text-gray-900 dark:text-gray-100" aria-busy={busy}>
    <h1 className="text-2xl font-bold">銀行對帳</h1>
    <p role="note" className="rounded-lg bg-sky-50 p-4 text-sm text-sky-900 dark:bg-sky-950 dark:text-sky-100">
      {t('預覽會列出可安全套用的變更及須人工核對的原因。勾選並送出時，系統會重新核對。請在「最近套用紀錄」查看還原資格。')}
      {' '}{t('銀行檔只在這次比對使用。')}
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
        {visible.length ? <ul className="mt-3 space-y-2">{visible.map(row => <BankRowCard key={row.row_number} row={row} controls={controls} />)}</ul>
          : <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">這個分級沒有資料。</p>}
      </section>

      <section className={card} aria-busy={applying}>
        <h2 className="text-lg font-semibold">勾選套用</h2>
        <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">
          「全選」只會選沒有旗標的 T1／T2。T3、T4 與有旗標的列只是建議，要逐筆勾選並確認。
          {' '}{t('已付款單只能改入帳日。已有日期時，須勾選確認覆蓋。後五碼請人工核對。')}
          {' '}一筆銀行入帳只能套用到一張訂單。
        </p>
        <div className="mt-3 flex flex-wrap gap-2">
          <button type="button" className={secondary} disabled={applying || !safeCount} onClick={selectSafe}>
            <CheckSquare size={16} />全選可安全套用的列（{safeCount}）
          </button>
          {pairs.length > 0 && <button type="button" className={secondary} disabled={applying} onClick={() => setSelected({})}>清除勾選</button>}
        </div>
        {pairs.length > 0 && <div className="mt-3 text-sm">
          <p className="font-semibold">將寫入 {pairs.length} 筆：</p>
          <ol className="mt-1 list-decimal space-y-1 pl-6">{pairs.map(({ key, row, match, selection }) => <li key={key}>
            {match.order_number} · 銀行第 {row.row_number} 列 {row.bank_date} {money.format(row.amount)} · {match.tier}
            {selection.confirmed && '（已逐筆確認）'}：{plannedChanges(row, match, selection.overwrite).map(describeChange).join('；')}
          </li>)}</ol>
        </div>}
        <button type="button" className={primary + ' mt-3'} disabled={applying || !pairs.length}
          onClick={() => void sendApply(pairs.map(({ row, match, selection }) => buildApplyItem(row, match, selection)))}>
          {applying ? '套用中…' : `套用 ${pairs.length} 筆`}
        </button>
        {applyError && <div role="alert" className="mt-3 flex flex-wrap items-center gap-3 rounded-lg bg-red-50 p-3 text-sm text-red-800 dark:bg-red-950 dark:text-red-200">
          <span>{applyError}</span>
          {lastApply && <button type="button" className={secondary} disabled={applying} onClick={() => void sendApply(lastApply)}>
            <RotateCcw size={16} />重試
          </button>}
        </div>}
        {applyResult && <div className="mt-3 text-sm" role="status">
          <p className="font-semibold">套用結果：成功 {applyResult.applied} 筆，被拒 {applyResult.rejected} 筆</p>
          <ul className="mt-1 space-y-1">{applyResult.results.map((item, index) => <li key={index}
            className={item.status === 'applied' ? 'text-emerald-800 dark:text-emerald-300' : 'text-red-700 dark:text-red-300'}>
            {item.status === 'applied' ? <>
              成功：{item.order_number}（銀行第 {item.bank_row} 列）
              {(['status', 'bank_account', 'bank_posted_date'] as const).filter(field => item.before[field] !== item.after[field])
                .map(field => describeChange({ field, old: item.before[field] || null, new: item.after[field] || '' })).join('；')}
              {item.restore_expired_courses && '。逾期取消的課程須另行預覽並確認復原。'}
              {revertedIds.includes(item.entry_id)
                ? <span className="ml-2 text-gray-600 dark:text-gray-300">已還原</span>
                : item.payment_id !== null && <button type="button" className={secondary + ' ml-2'} disabled={reverting !== null}
                  onClick={() => void revert(item.payment_id as number, item.entry_id, item.order_number)}>
                  <Undo2 size={16} />{reverting === item.entry_id ? '還原中…' : '還原'}
                </button>}
            </> : <>被拒：付款 #{item.payment_id ?? '?'}（銀行第 {item.bank_row ?? '?'} 列）— {item.detail}</>}
          </li>)}</ul>
        </div>}
        {applyResult && applyResult.applied > 0 && <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
          {t('還原時會再次核對付款及相關紀錄。若有後續異動，請依畫面原因人工處理。')}
        </p>}
        {revertMessage && <p className="mt-3 rounded-lg bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-100" role="status">{revertMessage}</p>}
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

    {confirming && <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4">
      <div role="dialog" aria-modal="true" aria-labelledby="bank-confirm-title"
        className="w-full max-w-lg rounded-xl bg-white p-5 text-sm shadow-xl dark:bg-gray-800">
        <h2 id="bank-confirm-title" className="text-lg font-semibold">確認勾選這筆建議</h2>
        <p className="mt-2">
          {confirming.match.order_number} · {confirming.match.contact_name || '未填聯絡人'} · {confirming.match.tier} {confirming.match.tier_label}
        </p>
        <p className="mt-1">銀行第 {confirming.row.row_number} 列 · {confirming.row.bank_date} · {money.format(confirming.row.amount)}</p>
        <p className="mt-2 font-semibold">套用後會改：</p>
        <ul className="list-disc pl-6">{confirmingChanges.map(change => <li key={change.field}>{describeChange(change)}</li>)}</ul>
        {[...confirming.match.flag_labels, ...confirming.row.flag_labels.filter(label => !confirming.match.flag_labels.includes(label))]
          .map(label => <p key={label} className="mt-1 font-semibold text-red-700 dark:text-red-300">⚠ {label}</p>)}
        <p className="mt-2 text-amber-800 dark:text-amber-300">這列只是建議，請先確認這筆銀行入帳確實屬於這張訂單。</p>
        <div className="mt-4 flex flex-wrap justify-end gap-2">
          <button type="button" className={secondary} onClick={() => setConfirming(null)}>取消</button>
          <button type="button" className={primary} onClick={confirmSelection}>確認勾選這一列</button>
        </div>
      </div>
    </div>}

    <BankReconcileRecentPanel refreshToken={refreshToken} reverting={reverting} onRevert={onRecentRevert} />
  </div>
}
