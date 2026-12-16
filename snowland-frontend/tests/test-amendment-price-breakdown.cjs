const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { renderToStaticMarkup } = require('react-dom/server')

function load(file, requireModule) {
  const output = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src', file), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
  }).outputText
  const context = vm.createContext({ React, exports: {}, require: requireModule })
  vm.runInContext(output, context)
  return context.exports
}

const settlement = require('./helpers/settlement-harness.cjs')
const { default: Breakdown, signedMoney } = load('admin/components/AmendmentPriceBreakdown.tsx', () => settlement)

const quote = {
  quote_token: 'signed', previous_total: 10000, new_total: 12000, difference_amount: 2000, items: [],
  breakdown: {
    currency: 'TWD', paid: true, coach_fee_unrecorded: false,
    balance: { amount: 2000, currency: 'TWD', status: 'topup_due', includes_prior: false }, previous_total: 10000, new_total: 12000, difference: 2000,
    rows: [
      { key: 'course', label: '課程費', previous: 10000, new: 11000, difference: 1000 },
      { key: 'coach', label: '指定費', previous: 0, new: 1000, difference: 1000 },
      { key: 'discount', label: '折扣（人工折抵、優惠）', previous: 0, new: 0, difference: 0 },
    ],
  },
}
const html = renderToStaticMarkup(React.createElement(Breakdown, { quote }))
assert.match(html, /試算明細/)
for (const label of ['課程費', '指定費', '合計', '原', '新', '差額']) assert.ok(html.includes(label), label)
assert.match(html, /待補款/)
assert.match(html, /\+.*2,?000/)
// Paid order: the headline balance is the server's saved amount, with older differences merged in and its currency.
const refundQuote = { ...quote, breakdown: { ...quote.breakdown, currency: 'USD', difference: -1666,
  balance: { amount: 5000, currency: 'USD', status: 'topup_due', includes_prior: true } } }
const merged = renderToStaticMarkup(React.createElement(Breakdown, { quote: refundQuote }))
assert.match(merged, /確認後待補款[^<]*USD[^<]*50/)
assert.match(merged, /已併入舊的未結差額/)
// One pending-amount source: the saved balance. A paid order's headline difference never names 待補／待退.
assert.equal((merged.match(/待退款/g) || []).length, 0)
assert.equal((merged.match(/待補款/g) || []).length, 1)
const refundBalance = renderToStaticMarkup(React.createElement(Breakdown, { quote: { ...quote, breakdown: { ...quote.breakdown, difference: 2000,
  balance: { amount: -1500, currency: 'TWD', status: 'refund_account_due', includes_prior: true } } } }))
assert.equal((refundBalance.match(/待補款/g) || []).length, 0)
assert.equal((refundBalance.match(/待退款/g) || []).length, 1)
assert.doesNotMatch(merged, /確認後待退款/)
const unpaid = renderToStaticMarkup(React.createElement(Breakdown, { quote: { ...quote, breakdown: { ...quote.breakdown, paid: false,
  balance: { amount: 0, currency: 'TWD', status: 'included_in_order', includes_prior: false } } } }))
assert.doesNotMatch(unpaid, /確認後/)
// Server totals only: the rendered total equals the quote's own numbers.
assert.ok(html.includes('10,000') && html.includes('12,000'))
// No breakdown from the server (no permission or old server) renders nothing.
assert.equal(renderToStaticMarkup(React.createElement(Breakdown, { quote: { ...quote, breakdown: undefined } })), '')

// Wiring: the dialog shows the breakdown first, reads prices once, never retries by itself.
const dialog = fs.readFileSync(path.join(__dirname, '../src/admin/components/OrderAmendmentDialog.tsx'), 'utf8')
assert.ok(dialog.indexOf('<AmendmentPriceBreakdown quote={quote}/>') < dialog.indexOf('正在讀取原訂單與可用設定'))
assert.match(dialog, /fetchOrderAmendmentOptionPrices/)
assert.match(dialog, /retry: false[\s\S]*refetchOnWindowFocus: false[\s\S]*refetchOnReconnect: false/)
assert.match(dialog, /重新讀取加價金額/)
// Prices load per menu, only when the user opens it: no up-front batch that could cap or drop tags.
assert.match(dialog, /openMenu\('equipment'\)/)
assert.match(dialog, /openMenu\('coaches'\)/)
assert.match(dialog, /openMenu\('templates', course\.booking_id/)
assert.doesNotMatch(dialog, /refetchInterval/)
// The designation difference is priced only after the user ticks it, for that one coach.
assert.match(dialog, /if\(event\.target\.checked\)openMenu\('coach_reprice',undefined,draft\.preferred_coach_id/)
assert.equal(dialog.split("openMenu('coach_reprice'").length - 1, 1) // only the tick asks, never a menu
const api = fs.readFileSync(path.join(__dirname, '../src/admin/api/orders.ts'), 'utf8')
assert.match(api, /coach_id: coachId/)
for (const tag of ["priceTag(optionPrices?.equipment", 'templateTag(course, template.id)', 'optionPrices?.coaches?.[String(coach.id)]', '{repriceTag}']) {
  assert.ok(dialog.includes(tag), tag)
}
console.log('amendment price breakdown ok')
