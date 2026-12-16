import type { OrderAmendmentQuote } from '../api/orders'
import { formatPaymentValue, type PaymentCurrency } from '../../utils/settlementPreview'

export function signedMoney(amount: number, currency: PaymentCurrency = 'TWD') {
  return `${amount > 0 ? '+' : amount < 0 ? '−' : ''}${formatPaymentValue(Math.abs(amount), currency)}`
}

/** Renders server amounts only. Never derives a fee in the browser. */
export default function AmendmentPriceBreakdown({ quote }: { quote: OrderAmendmentQuote }) {
  const { breakdown, negotiated_difference: negotiated } = quote
  if (!breakdown) return null
  const { currency, difference, paid, rows, balance } = breakdown
  const value = (amount: number | null) => amount === null ? '未記錄'
    : `${amount < 0 ? '−' : ''}${formatPaymentValue(Math.abs(amount), currency).replace(/^.*\s/, '')}`
  const change = (amount: number | null) => amount === null ? '—'
    : amount === 0 ? '0' : `${amount > 0 ? '+' : ''}${value(amount)}`
  // Only the saved balance below may name 待補／待退; the difference itself just says up or down.
  const outcome = difference > 0 ? (paid ? '總額增加' : '應付增加')
    : difference < 0 ? (paid ? '總額減少' : '應付減少') : '沒有差額'
  // Paid orders: the amount saved on confirmation, which may include older unsettled differences.
  const settle = paid ? (balance.amount > 0 ? '待補款' : balance.amount < 0 ? '待退款' : '無待結差額') : ''
  const unit = currency === 'TWD' ? 'NT$' : currency
  const cell = 'break-words px-1 py-1.5 text-right align-top tabular-nums'
  return <section aria-label="試算明細" className="space-y-2 rounded-lg border border-violet-300 bg-violet-50 p-3 text-sm dark:border-violet-700 dark:bg-violet-950">
    <h3 className="font-semibold">試算明細（{unit}）</h3>
    <table className="w-full table-fixed text-xs sm:text-sm">
      <thead><tr className="border-b border-violet-300 dark:border-violet-700">
        <th scope="col" className="w-[34%] px-1 py-1.5 text-left">項目</th>
        <th scope="col" className={cell}>原</th><th scope="col" className={cell}>新</th><th scope="col" className={cell}>差額</th>
      </tr></thead>
      <tbody>{rows.map(row => <tr key={row.key} className="border-b border-violet-200 dark:border-violet-800">
        <th scope="row" className="break-words px-1 py-1.5 text-left align-top font-normal">{row.label}{row.note&&row.previous!==null&&<span className="block text-xs">{row.note}</span>}</th>
        {row.note&&row.previous===null ? <td colSpan={3} className={cell}>{row.note}</td>
          : <><td className={cell}>{value(row.previous)}</td><td className={cell}>{value(row.new)}</td><td className={cell}>{change(row.difference)}</td></>}
      </tr>)}</tbody>
      <tfoot><tr className="font-semibold">
        <th scope="row" className="px-1 py-1.5 text-left">合計</th>
        <td className={cell}>{value(breakdown.previous_total)}</td><td className={cell}>{value(breakdown.new_total)}</td><td className={cell}>{change(difference)}</td>
      </tr></tfoot>
    </table>
    <p className="text-base font-semibold">
      {negotiated ? `本次協商差額 ${signedMoney(negotiated.amount)}` : `本次差額 ${signedMoney(difference, currency)}（${outcome}）`}
    </p>
    {paid && <p className="text-base font-semibold" data-testid="amendment-balance">
      確認後{settle}{balance.amount !== 0 && ` ${signedMoney(Math.abs(balance.amount), balance.currency).replace(/^\+/, '')}`}
      {balance.includes_prior && <span className="block text-xs font-normal">已併入舊的未結差額</span>}
    </p>}
    <p className="text-xs">正數＝增加，負數＝減少。{!paid && '本單尚未付款，差額直接併入應付總額。'}</p>
    {breakdown.coach_fee_unrecorded && <p className="text-xs">
      原指定費未記錄的部分，金額含在上列課程或攝影費用內，本次不計指定費退款。
    </p>}
  </section>
}
