import { useQuery } from '@tanstack/react-query'
import { RotateCcw, Undo2 } from 'lucide-react'
import { useSiteLocale } from '../../contexts/SiteLocale'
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
  const { t } = useSiteLocale()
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
      {t('這裡列出最近 50 筆套用。符合條件時，可還原該次對帳變更。舊版付款狀態變更須人工核對，已發送的通知無法收回。')}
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
            : <p className="text-amber-800 dark:text-amber-300">{t('不能還原：{reason}', { reason: t(entry.blocked_reason) })}</p>}
      </li>)}</ul>}
  </section>
}
