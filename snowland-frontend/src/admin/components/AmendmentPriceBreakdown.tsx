import type { OrderAmendmentQuote } from '../api/orders'
import { formatPaymentValue, type PaymentCurrency } from '../../utils/settlementPreview'

export function signedMoney(amount: number, currency: PaymentCurrency = 'TWD') {
  return `${amount > 0 ? '+' : amount < 0 ? '−' : ''}${formatPaymentValue(Math.abs(amount), currency)}`
}

/** Renders server amounts only. Never derives a fee in the browser. */
export default function AmendmentPriceBreakdown({ quote, onEditCrossCampus }: {
  quote: OrderAmendmentQuote; onEditCrossCampus?: () => void
}) {
  const { breakdown, negotiated_difference: negotiated } = quote
  if (!breakdown) return null
  const { currency, difference, paid, rows } = breakdown
  const value = (amount: number | null) => amount === null ? '未記錄'
    : `${amount < 0 ? '−' : ''}${formatPaymentValue(Math.abs(amount), currency).replace(/^.*\s/, '')}`
  const change = (amount: number | null) => amount === null ? '—'
    : amount === 0 ? '0' : `${amount > 0 ? '+' : ''}${value(amount)}`
  const outcome = difference > 0 ? (paid ? '待補款' : '應付增加')
    : difference < 0 ? (paid ? '待退款' : '應付減少') : '沒有差額'
  const unit = currency === 'TWD' ? 'NT$' : currency
  const cell = 'break-words px-1 py-1.5 text-right align-top tabular-nums'
  const priceModes = { recalculate: '依新雪場價格重算', original: '沿用原價', manual: '手動輸入' }
  const moves = quote.items.flatMap(item => item.resort_change?.cross_campus ? [item.resort_change.cross_campus] : [])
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
    {moves.map(move => <div key={move.target_campus_id} className="space-y-1">
      <p>跨校區：{move.source_campus_name} → {move.target_campus_name}。價格：{priceModes[move.price_mode]}；記帳：{move.booking_campus === 'target' ? '記在新校區' : '留在原校區'}</p>
      <p className="font-semibold">跨校區：保險與聲明書需重新辦理</p>
      {onEditCrossCampus && <button type="button" className="min-h-11 rounded-lg border border-violet-400 px-4 py-2 text-sm" onClick={onEditCrossCampus}>修改跨校區選擇</button>}
    </div>)}
    <p className="text-xs">正數＝待補款，負數＝待退款。{!paid && '本單尚未付款，差額直接併入應付總額。'}</p>
    {quote.items.map((item, index) => item.coach_fee_known === false && <p key={item.reservation_id} className="text-xs">
      {quote.items.length > 1 && `第 ${index + 1} 組：`}原指定費未記錄的部分，金額含在上列課程或攝影費用內，本次不計指定費退款。
    </p>)}
    {quote.items.map(item => item.price_note && <p key={item.reservation_id} className={item.keeps_agreed_price ? 'font-semibold' : ''}>
      {!item.keeps_agreed_price ? '計價方式' : item.price_mode === 'preserve' ? '沿用原應收' : '以原應收為底'}：{item.price_note}
    </p>)}
  </section>
}
