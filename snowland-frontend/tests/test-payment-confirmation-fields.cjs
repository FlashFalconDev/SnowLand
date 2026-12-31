const assert = require('node:assert/strict')
const fs = require('node:fs'), path = require('node:path')
const root = path.resolve(__dirname, '..')
const page = fs.readFileSync(path.join(root, 'src/admin/pages/OperationsHubPage.tsx'), 'utf8')
const api = fs.readFileSync(path.join(root, 'src/admin/api/operations.ts'), 'utf8')

// Options exist only for the payment_confirmed Email form, and are independent checkboxes.
assert.match(page, /const paymentFieldsApply = form\.event === 'payment_confirmed' && form\.channel === 'email'/)
assert.match(page, /\{paymentFieldsApply && <fieldset data-testid="payment-fields"/)
assert.match(page, /checked=\{form\.show_order_number\} onChange=\{e => setForm\(\{ \.\.\.form, show_order_number: e\.target\.checked \}\)\}/)
assert.match(page, /checked=\{form\.show_customer_name\} onChange=\{e => setForm\(\{ \.\.\.form, show_customer_name: e\.target\.checked \}\)\}/)
assert.ok(page.includes('顯示訂單號碼') && page.includes('顯示姓名'))

// New forms start unchecked; edit loads the saved template's own flags (no inference from text).
assert.match(page, /show_order_number: false, show_customer_name: false, is_active: true/)
assert.match(page, /show_order_number: !!template\.show_order_number, show_customer_name: !!template\.show_customer_name/)

// Switching event/channel away sends both flags as false so stale choices are cleared.
assert.match(page, /show_order_number: paymentFieldsApply && form\.show_order_number, show_customer_name: paymentFieldsApply && form\.show_customer_name/)

// Server validation messages for the new fields are surfaced.
assert.ok(page.includes('data?.show_order_number?.[0]') && page.includes('data?.show_customer_name?.[0]'))
assert.match(api, /show_order_number\?: boolean; show_customer_name\?: boolean/)
console.log('payment confirmation field controls ok')
