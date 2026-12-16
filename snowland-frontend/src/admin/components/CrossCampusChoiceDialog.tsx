import type { KeyboardEventHandler } from 'react'
import type { OrderAmendmentCrossCampus, OrderAmendmentQuote } from '../api/orders'
import { formatPaymentValue } from '../../utils/settlementPreview'

export const priceModeLabels = { recalculate: '依新雪場價格重算', original: '沿用原價', manual: '手動輸入' } as const
export const bookingCampusLabels = { target: '記在新校區', source: '留在原校區' } as const

export type CrossCampusForm = {
  price_mode: OrderAmendmentCrossCampus['price_mode']
  booking_campus: OrderAmendmentCrossCampus['booking_campus']
  manual_amount: string
  manual_reason: string
}

export const defaultCrossCampusForm: CrossCampusForm = {
  price_mode: 'recalculate', booking_campus: 'target', manual_amount: '', manual_reason: '',
}

export type CrossCampusPrice = { loading?: boolean; quote?: OrderAmendmentQuote; error?: string }

export function manualAmount(form: CrossCampusForm) {
  const value = /^[0-9]{1,10}$/.test(form.manual_amount.trim()) ? Number(form.manual_amount) : null
  return value !== null && value <= 2147483647 ? value : null
}

export function crossCampusComplete(form: CrossCampusForm) {
  return form.price_mode !== 'manual' || (manualAmount(form) !== null && Boolean(form.manual_reason.trim()))
}

export function crossCampusPayload(campusId: number, form: CrossCampusForm): OrderAmendmentCrossCampus {
  return {
    campus_id: campusId, price_mode: form.price_mode, booking_campus: form.booking_campus,
    ...(form.price_mode === 'manual'
      ? { manual_amount: manualAmount(form)!, manual_reason: form.manual_reason.trim() } : {}),
  }
}

function signedMoney(amount: number, currency?: Parameters<typeof formatPaymentValue>[1]) {
  return `${amount > 0 ? '+' : amount < 0 ? '−' : ''}${formatPaymentValue(Math.abs(amount), currency)}`
}

const field = 'mt-1 min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-900 dark:text-gray-100'
const button = 'min-h-11 rounded-lg border border-gray-300 px-4 py-2 text-sm disabled:opacity-40 dark:border-gray-600'

/** Required price and bookkeeping choices for a move to another campus. */
export default function CrossCampusChoiceDialog({ route, form, price, onChange, onPrice, onApply, onCancel, onKeyDown }: {
  route: { fromCampus: string; toCampus: string; fromResort: string; toResort: string }
  form: CrossCampusForm
  price: CrossCampusPrice | null
  onChange: (next: CrossCampusForm) => void
  onPrice: () => void
  onApply: () => void
  onCancel: () => void
  onKeyDown?: KeyboardEventHandler<HTMLDivElement>
}) {
  const quote = price?.quote
  const settlement = quote?.settlement
  const currency = settlement?.currency
  const difference = settlement?.difference_amount ?? quote?.difference_amount ?? 0
  return <div className="fixed inset-0 z-[90] flex items-end justify-center bg-black/60 p-2 sm:items-center sm:p-4">
    <div role="dialog" aria-modal="true" aria-labelledby="cross-campus-title" onKeyDown={onKeyDown}
      className="flex max-h-[calc(100dvh-16px)] w-full max-w-lg flex-col overflow-hidden rounded-xl bg-white text-gray-800 shadow-xl dark:bg-gray-800 dark:text-gray-100">
      <header className="border-b border-gray-200 px-4 py-3 dark:border-gray-700">
        <h3 id="cross-campus-title" className="text-base font-semibold">跨校區換場：請選擇價格與記帳</h3>
        <p className="mt-1 break-words text-sm">{route.fromCampus}・{route.fromResort} → {route.toCampus}・{route.toResort}</p>
      </header>
      <div className="space-y-4 overflow-y-auto p-4 text-sm">
        <fieldset className="space-y-1">
          <legend className="font-semibold">價格如何計（必選）</legend>
          {(['recalculate', 'original', 'manual'] as const).map(mode =>
            <label key={mode} className="flex min-h-11 items-center gap-3">
              <input type="radio" name="cross-campus-price" value={mode} autoFocus={mode === form.price_mode}
                checked={form.price_mode === mode} onChange={() => onChange({ ...form, price_mode: mode })} />
              {priceModeLabels[mode]}
            </label>)}
          {form.price_mode === 'manual' && <div className="space-y-2">
            <label className="block">本組新的課程應收（台幣整數）
              <input className={field} inputMode="numeric" value={form.manual_amount}
                onChange={event => onChange({ ...form, manual_amount: event.target.value })} onBlur={onPrice} />
            </label>
            <label className="block">手動金額理由（必填）
              <textarea className={field} maxLength={1000} value={form.manual_reason}
                onChange={event => onChange({ ...form, manual_reason: event.target.value })} onBlur={onPrice} />
            </label>
            {!crossCampusComplete(form) && <p role="alert">請填寫台幣整數金額與理由。</p>}
          </div>}
        </fieldset>
        <fieldset className="space-y-1">
          <legend className="font-semibold">記帳如何計（必選）</legend>
          {(['target', 'source'] as const).map(choice =>
            <label key={choice} className="flex min-h-11 items-center gap-3">
              <input type="radio" name="cross-campus-booking" value={choice} checked={form.booking_campus === choice}
                onChange={() => onChange({ ...form, booking_campus: choice })} />
              <span>{bookingCampusLabels[choice]}
                <span className="block text-xs text-gray-500 dark:text-gray-400">{choice === 'target'
                  ? `訂單校區改為 ${route.toCampus}，由該校區查看與對帳。`
                  : `訂單校區維持 ${route.fromCampus}，只換這組課程的雪場。`}</span>
              </span>
            </label>)}
        </fieldset>
        <section aria-label="新舊價格" role="status" className="space-y-1 rounded-lg border border-violet-300 bg-violet-50 p-3 dark:border-violet-700 dark:bg-violet-950">
          {price?.loading ? <p>正在試算新舊價格…</p>
            : price?.error ? <p className="whitespace-pre-wrap break-words">目前無法試算：{price.error}</p>
            : quote ? <>
              <p>原訂單金額：{formatPaymentValue(settlement?.previous_total ?? quote.previous_total, currency)}</p>
              <p>新訂單金額：{formatPaymentValue(settlement?.new_total ?? quote.new_total, currency)}</p>
              <p className="font-semibold">差額：{signedMoney(difference, currency)}（正數待補、負數待退）</p>
            </> : <p>填妥選項後顯示新舊價格與差額。</p>}
        </section>
        <p className="rounded-lg bg-amber-50 p-3 leading-6 text-amber-900 dark:bg-amber-950 dark:text-amber-100">跨校區：保險與聲明書需重新辦理。新的集合地點與接送也要重新確認。</p>
      </div>
      <footer className="flex flex-wrap justify-end gap-2 border-t border-gray-200 p-3 dark:border-gray-700">
        <button type="button" className={button} onClick={onCancel}>取消</button>
        <button type="button" className={`${button} border-violet-600 bg-violet-600 font-semibold text-white`}
          disabled={!crossCampusComplete(form)} onClick={onApply}>套用選擇</button>
      </footer>
    </div>
  </div>
}
