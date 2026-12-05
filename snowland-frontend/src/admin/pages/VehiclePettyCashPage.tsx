import { useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import { Link } from 'react-router-dom'
import { currentClientCode } from '@/utils/tenant'
import adminApi from '../api/axios'

const categories = { fuel: '加油', toll: '過路費', other: '車輛雜支' }
const statuses = { pending: '待審', approved: '已核准', rejected: '已退回', reversed: '已沖正' }
const kinds = { deposit: '儲值', expense: '支出', reversal: '沖正' }
const ledgerLabels = { pending: '待入帳', posted: '已入帳' }
const money = new Intl.NumberFormat('ja-JP', { style: 'currency', currency: 'JPY' })
const dateTime = new Intl.DateTimeFormat('zh-TW', { timeZone: 'Asia/Tokyo', dateStyle: 'short', timeStyle: 'short' })
const card = 'min-w-0 space-y-3 rounded-lg border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-800'
const field = 'min-h-11 w-full rounded-md border border-gray-300 bg-white px-3 py-2 dark:border-gray-600 dark:bg-gray-900'
const primary = 'min-h-11 rounded-md bg-violet-700 px-4 py-2 text-sm font-medium text-white disabled:opacity-50'
const secondary = 'inline-flex min-h-11 items-center rounded-md border border-gray-300 px-3 py-2 text-sm font-medium disabled:opacity-50 dark:border-gray-600'
const link = 'text-sm font-medium text-violet-700 underline dark:text-violet-300'
const muted = 'text-sm text-gray-600 dark:text-gray-300'

type LedgerStatus = keyof typeof ledgerLabels
type Expense = {
  id: number; applicant: string; amount: number; expense_date: string; category: keyof typeof categories
  purpose: string; status: keyof typeof statuses; reason: string; reviewed_at: string | null
  vehicle_expense_id: number | null; ledger_status: LedgerStatus | null; receipt_url: string; can_review: boolean
}
type Entry = {
  id: number; kind: keyof typeof kinds; amount: number; expense_id: number | null; created_at: string
  source_id: string; ledger_status: LedgerStatus | null; ledger_ref: string; note: string
  balance_after?: string; voucher?: string; actor?: string; receipt_url?: string | null
}
type VehicleExpense = { id: number; kind: keyof typeof categories; amount_yen: number; trip_id: number; trip__starts_at: string }
type Page<T> = { rows: T[]; page: number; pages: number }
type Desk = {
  includes_archived_entries?: boolean
  balance: string; currency: 'JPY'; expenses: Page<Expense>; entries: Page<Entry>; vehicle_expenses?: VehicleExpense[]
}
type Save = (endpoint: string, body: FormData | object) => Promise<boolean>

function formatAmount(amount: number | string) {
  return money.format(typeof amount === 'string' ? BigInt(amount) : amount)
}

function errorText(error: unknown) {
  if (!isAxiosError(error) || !error.response?.data) return '操作失敗，請重試。'
  if (Array.isArray(error.response.data)) return error.response.data.join('、')
  return Object.values(error.response.data).flat().filter(value => typeof value === 'string').join('、') || '操作失敗，請重試。'
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="block space-y-1 text-sm font-medium"><span className="block">{label}</span>{children}</label>
}

function ReceiptInput({ required }: { required: boolean }) {
  return <Field label={required ? '收據照片（JPEG、PNG、WebP）' : '交付憑據照片（選填）'}>
    <input className={field} type="file" name="receipt" accept="image/jpeg,image/png,image/webp" required={required} />
  </Field>
}

function CashForm({ personal, sources, busy, save }: {
  personal: boolean; sources: VehicleExpense[]; busy: boolean; save: Save
}) {
  const [sourceId, setSourceId] = useState('')
  const source = sources.find(item => String(item.id) === sourceId)
  const requestId = useRef<string>()
  const categoriesOptions = Object.entries(categories).map(([key, name]) => <option key={key} value={key}>{name}</option>)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const body = new FormData(form)
    const receipt = body.get('receipt')
    if (receipt instanceof File && receipt.size === 0 && !personal) body.delete('receipt')
    if (source) {
      body.set('amount', String(source.amount_yen))
      body.set('category', source.kind)
    } else {
      body.delete('vehicle_expense_id')
    }
    requestId.current ??= crypto.randomUUID()
    body.set('request_id', requestId.current)
    if (await save('', body)) {
      requestId.current = undefined
      form.reset()
      setSourceId('')
    }
  }

  return <section className={card} aria-labelledby="cash-form-heading">
    <h2 id="cash-form-heading" className="text-lg font-semibold">{personal ? '申請支出' : '登錄儲值'}</h2>
    <form className="space-y-3" onSubmit={event => void submit(event)}>
      {!personal && <p className={muted}>依實際交付的現金登錄，首筆可登錄期初餘額。</p>}
      {personal && <>
        <Field label="支出來源">
          <select className={field} name="vehicle_expense_id" value={sourceId} onChange={event => setSourceId(event.target.value)}>
            <option value="">無對應行程的車務支出</option>
            {sources.map(item => <option value={item.id} key={item.id}>
              {dateTime.format(new Date(item.trip__starts_at))}／行程 #{item.trip_id}／{categories[item.kind]} {formatAmount(item.amount_yen)}（費用 #{item.id}）
            </option>)}
          </select>
        </Field>
        <p className={muted}>已有用車費用紀錄時，請選本人駕駛、已審核且尚未核銷的公用行程支出。私用行程請走用車費用流程。</p>
      </>}
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="金額（JPY）">
          {source ? <input key="linked" className={field} value={source.amount_yen} readOnly /> :
            <input key="standalone" className={field} type="number" name="amount" required min="1" max="10000000" step="1" />}
        </Field>
        {personal ? <Field label="支出日期（日本時間）"><input className={field} type="date" name="expense_date" required /></Field>
          : <Field label="交付憑證編號或識別"><input className={field} name="voucher" required maxLength={100} /></Field>}
      </div>
      {personal && <Field label="分類">
        {source ? <input className={field} value={categories[source.kind]} readOnly /> :
          <select className={field} name="category" required defaultValue=""><option value="" disabled>選擇分類</option>{categoriesOptions}</select>}
      </Field>}
      <Field label={personal ? '用途' : '備註'}><textarea className={field} name={personal ? 'purpose' : 'note'} required={personal} maxLength={200} /></Field>
      <ReceiptInput required={personal} />
      {personal && !source && <label className="flex min-h-11 items-start gap-2 text-sm">
        <input className="mt-1" type="checkbox" name="standalone_confirmed" value="true" required />
        <span>我確認這筆支出未登記於用車費用、薪資扣抵或其他核銷。</span>
      </label>}
      <button className={primary} disabled={busy}>{personal ? '送出申請' : '儲值'}</button>
    </form>
  </section>
}

function Decision({ expense, busy, save }: { expense: Expense; busy: boolean; save: Save }) {
  const [action, setAction] = useState<'approve' | 'reject'>('approve')
  if (!expense.can_review || !['pending', 'approved'].includes(expense.status)) return null
  const operation = expense.status === 'approved' ? 'reverse' : action
  const label = { approve: '核准並扣款', reject: '退回申請', reverse: '沖正並退回餘額' }[operation]
  return <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
    event.preventDefault()
    const reason = new FormData(event.currentTarget).get('reason')
    if (window.confirm(`確定${label}（${formatAmount(expense.amount)}）？`)) {
      void save(`expenses/${expense.id}/${operation}/`, { reason })
    }
  }}>
    {expense.status === 'pending' && <Field label="審核結果"><select className={field} value={action}
      onChange={event => setAction(event.target.value === 'reject' ? 'reject' : 'approve')}>
      <option value="approve">核准</option><option value="reject">退回</option>
    </select></Field>}
    <Field label={operation === 'approve' ? '審核理由（選填）' : '原因'}>
      <input className={field} name="reason" maxLength={200} required={operation !== 'approve'} />
    </Field>
    <button className={secondary} disabled={busy}>{label}</button>
  </form>
}

function Paging({ page, pages, change }: { page: number; pages: number; change: (page: number) => void }) {
  if (pages <= 1) return null
  return <div className="flex items-center gap-3">
    <button className={secondary} disabled={page <= 1} onClick={() => change(page - 1)}>上一頁</button>
    <span className={muted}>第 {page}／{pages} 頁</span>
    <button className={secondary} disabled={page >= pages} onClick={() => change(page + 1)}>下一頁</button>
  </div>
}

export default function VehiclePettyCashPage({ personal = false }: { personal?: boolean }) {
  const clientCode = currentClientCode()
  const viewId = useId()
  const endpoint = personal ? '/coach/vehicle-petty-cash/' : '/vehicle-petty-cash/'
  const [expensesPage, setExpensesPage] = useState(1)
  const [entriesPage, setEntriesPage] = useState(1)
  const [status, setStatus] = useState(personal ? '' : 'pending')
  const [entryStatus, setEntryStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState<{ error: boolean; text: string }>()
  const query = useQuery<Desk>({
    queryKey: ['vehicle-petty-cash', viewId, clientCode, personal, expensesPage, entriesPage, status, entryStatus],
    gcTime: 0,
    placeholderData: (previous, previousQuery) => previousQuery?.queryKey[2] === clientCode ? previous : undefined,
    queryFn: async ({ signal }) => {
      const params = { status, expenses_page: expensesPage, entries_page: entriesPage, entry_status: entryStatus }
      return (await adminApi.get(endpoint, { params, signal }) as unknown as { data: Desk }).data
    },
  })

  const save: Save = async (path, body) => {
    if (busy) return false
    setBusy(true)
    setFeedback(undefined)
    try {
      await adminApi.post(endpoint + path, body, body instanceof FormData ? { headers: { 'Content-Type': 'multipart/form-data' } } : undefined)
      if (!path) {
        if (personal) { setExpensesPage(1); setStatus('') }
        else { setEntriesPage(1); setEntryStatus('') }
      }
      await query.refetch()
      setFeedback({ error: false, text: personal ? '申請已送審' : '已儲存' })
      return true
    } catch (error) {
      setFeedback({ error: true, text: errorText(error) })
      return false
    } finally {
      setBusy(false)
    }
  }

  const data = query.data
  const actionsBusy = busy || query.isPlaceholderData
  return <div className="space-y-4">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <h1 className="text-2xl font-bold">{personal ? '車輛零用金' : '車輛零用金管理'}</h1>
      {personal && <Link className={secondary} to="../vehicles" relative="path">返回我的用車</Link>}
    </header>
    {query.isPending && <p role="status">載入車輛零用金…</p>}
    {query.isPlaceholderData && <p role="status" className={muted}>更新清單…</p>}
    {query.isError && <p role="alert" className="text-sm text-red-700 dark:text-red-300">
      {errorText(query.error)} <button className="underline" onClick={() => void query.refetch()}>重新載入</button>
    </p>}
    {feedback && <p role={feedback.error ? 'alert' : 'status'}
      className={`rounded-md border p-3 text-sm ${feedback.error ? 'border-red-300 text-red-800 dark:text-red-300' : 'border-emerald-300 text-emerald-800 dark:text-emerald-300'}`}>
      {feedback.text}
    </p>}
    {data && <>
      <section className={card} aria-label="可用餘額">
        <p className={muted}>全校車輛零用金可用餘額（JPY）</p>
        <p className="text-3xl font-bold tabular-nums">{formatAmount(data.balance)}</p>
        {data.includes_archived_entries && <p className={muted}>餘額含已封存項目，相關明細已隱藏。</p>}
      </section>
      <CashForm personal={personal} sources={data.vehicle_expenses ?? []} busy={actionsBusy} save={save} />
      <section className={card} aria-labelledby="cash-expenses-heading">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 className="text-lg font-semibold" id="cash-expenses-heading">{personal ? '我的申請' : '支出申請'}</h2>
          <select aria-label="申請狀態" className={`${field} max-w-36`} value={status} onChange={event => {
            setStatus(event.target.value); setExpensesPage(1)
          }}>
            <option value="">全部狀態</option>
            {Object.entries(statuses).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </div>
        {!data.expenses.rows.length && <p className={muted}>沒有符合的支出申請。</p>}
        {data.expenses.rows.map(expense => <article key={expense.id} className="space-y-2 border-t border-gray-200 pt-3 dark:border-gray-700">
          <h3 className="font-semibold">#{expense.id} · {categories[expense.category]} · {formatAmount(expense.amount)} · {statuses[expense.status]}
            {expense.ledger_status && ` · ${ledgerLabels[expense.ledger_status]}`}</h3>
          <p className={muted}>{expense.expense_date} · {expense.applicant} · {expense.vehicle_expense_id ? `用車費用 #${expense.vehicle_expense_id}` : '無對應行程'}</p>
          <p className="break-words text-sm">{expense.purpose}</p>
          {expense.reason && <p className="break-words text-sm">審核理由　{expense.reason}</p>}
          <a className={link} href={expense.receipt_url} target="_blank" rel="noreferrer">查看收據</a>
          {!personal && expense.status === 'pending' && !expense.can_review && <p className={muted}>請由另一位有權限的財務審核。</p>}
          {!personal && <Decision expense={expense} busy={actionsBusy} save={save} />}
        </article>)}
        <Paging {...data.expenses} change={setExpensesPage} />
      </section>
      <section className={card} aria-labelledby="cash-entries-heading">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 className="text-lg font-semibold" id="cash-entries-heading">{personal ? '我的流水' : '流水與入帳對帳'}</h2>
          {!personal && <a className={secondary} href={`/api/admin/${encodeURIComponent(clientCode)}${endpoint}export/`}>下載待入帳 CSV</a>}
        </div>
        {!personal && <>
          <p className={muted}>依來源 ID 核對營業帳本，入帳後回填參考號。沖正須先回填原支出。儲值列在現金流水供對帳。</p>
          <select aria-label="流水入帳狀態" className={`${field} max-w-44`} value={entryStatus} onChange={event => {
            setEntryStatus(event.target.value); setEntriesPage(1)
          }}>
            <option value="">全部流水</option><option value="pending">待入帳</option><option value="posted">已入帳</option>
          </select>
        </>}
        {!data.entries.rows.length && <p className={muted}>目前沒有流水。</p>}
        {data.entries.rows.map(entry => <article key={entry.id} className="space-y-2 border-t border-gray-200 pt-3 dark:border-gray-700">
          <h3 className="font-semibold">{kinds[entry.kind]} · {entry.kind === 'expense' ? '−' : '+'}{formatAmount(entry.amount)}
            {entry.ledger_status && ` · ${ledgerLabels[entry.ledger_status]}`}</h3>
          <p className={muted}>{dateTime.format(new Date(entry.created_at))}（日本時間）
            {entry.expense_id && ` · 申請 #${entry.expense_id}`}{entry.actor && ` · ${entry.actor}`}
            {entry.balance_after && ` · 餘額 ${formatAmount(entry.balance_after)}`}</p>
          {entry.ledger_status && <p className={`${muted} break-all`}>來源 ID　{entry.source_id}</p>}
          {entry.voucher && <p className="break-words text-sm">憑證　{entry.voucher}</p>}
          {entry.note && <p className="break-words text-sm">{entry.note}</p>}
          {entry.ledger_ref && <p className="break-words text-sm">入帳參考號　{entry.ledger_ref}</p>}
          {entry.receipt_url && <a className={link} href={entry.receipt_url} target="_blank" rel="noreferrer">查看交付憑據</a>}
          {!personal && entry.ledger_status === 'pending' && <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
            event.preventDefault()
            void save(`entries/${entry.id}/ledger-ref/`, { ledger_ref: new FormData(event.currentTarget).get('ledger_ref') })
          }}>
            <Field label="入帳參考號"><input className={field} name="ledger_ref" required maxLength={100} /></Field>
            <button className={secondary} disabled={actionsBusy}>確認入帳</button>
          </form>}
        </article>)}
        <Paging {...data.entries} change={setEntriesPage} />
      </section>
    </>}
  </div>
}
