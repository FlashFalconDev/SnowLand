import { useQuery } from '@tanstack/react-query'
import { RotateCcw, Undo2 } from 'lucide-react'
import { fetchRecentBankApplies, type BankAppliedEntry, type PaymentValues } from '../api/bankReconcile'
import { describeChange } from '../utils/bankReconcileCsv'

const card = 'rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800'
const secondary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium dark:border-gray-600 disabled:opacity-50'
const fields: (keyof PaymentValues)[] = ['status', 'bank_account', 'bank_posted_date']

export function entryChanges(entry: Pick<BankAppliedEntry, 'before' | 'after'>) {
  return fields.filter(field => entry.before[field] !== entry.after[field])
    .map(field => describeChange({ field, old: entry.before[field] || null, new: entry.after[field] || '' }))
}

function when(value: string | null) {
  if (!value) return ''
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString('zh-TW', { timeZone: 'Asia/Taipei', hour12: false })
}

/** 「最近套用紀錄」: loads once per refresh token; no retry, no window-focus refetch, no polling. */
export default function BankReconcileRecentPanel({ refreshToken, reverting, onRevert }: {
  refreshToken: number
  reverting: string | null
  onRevert: (entry: BankAppliedEntry) => void
}) {
  const { data, isLoading, isFetching, error, refetch } = useQuery({
    queryKey: ['admin', 'bank-reconcile', 'applied', refreshToken],
    queryFn: () => fetchRecentBankApplies(50),
    retry: false,
    refetchOnWindowFocus: false,
  })
  return <section className={card} aria-busy={isFetching}>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-lg font-semibold">最近套用紀錄</h2>
      <button type="button" className={secondary} disabled={isFetching} onClick={() => void refetch()}>
        <RotateCcw size={16} />重新整理
      </button>
    </div>
    <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">
      本租戶最近 50 筆銀行對帳套用。還原會把付款狀態、後五碼、入帳日改回套用前；套用後已被別人改過的不能還原。
      還原被拒時會顯示原因：有開會員紅利的租戶，網站訂單改已付款後會記錄紅利基準，系統會拒絕還原付款狀態（整筆不會改）。
      已送出的付款確認通知不會收回，已排程還沒送出的也不會取消。
    </p>
    {isLoading && <p className="mt-2 text-sm">讀取中…</p>}
    {error && <div role="alert" className="mt-2 flex flex-wrap items-center gap-3 rounded-lg bg-red-50 p-3 text-sm text-red-800 dark:bg-red-950 dark:text-red-200">
      <span>最近套用紀錄讀取失敗。</span>
      <button type="button" className={secondary} disabled={isFetching} onClick={() => void refetch()}><RotateCcw size={16} />重試</button>
    </div>}
    {data && !data.length && <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">還沒有套用紀錄。</p>}
    {data && data.length > 0 && <ul className="mt-3 space-y-2 text-sm">{data.map(entry =>
      <li key={entry.entry_id} className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <p className="font-medium">
          {entry.order_number} · {entry.campus || '未指定校區'} · 銀行第 {entry.bank_row} 列 {entry.bank_date} · {entry.tier}
        </p>
        <p className="text-gray-600 dark:text-gray-300">{entry.applied_by} 於 {when(entry.applied_at)} 套用</p>
        <p>{entryChanges(entry).join('；')}</p>
        {entry.reverted_at
          ? <p className="text-gray-600 dark:text-gray-300">已由 {entry.reverted_by} 於 {when(entry.reverted_at)} 還原</p>
          : entry.can_revert
            ? <button type="button" className={secondary + ' mt-2'} disabled={reverting !== null}
              onClick={() => onRevert(entry)}><Undo2 size={16} />{reverting === entry.entry_id ? '還原中…' : '還原'}</button>
            : <p className="text-amber-800 dark:text-amber-300">不能還原：{entry.blocked_reason}</p>}
      </li>)}</ul>}
  </section>
}
