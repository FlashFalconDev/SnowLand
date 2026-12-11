const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { renderToStaticMarkup } = require('react-dom/server')

function load(file, imports = {}) {
  const source = fs.readFileSync(path.join(__dirname, '../src/admin', file), 'utf8')
  const compiled = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText
  const exports = {}
  vm.runInNewContext(compiled, { React, exports, require: name => imports[name] })
  return exports
}

const logic = load('bulkReschedule.ts')
const plain = value => JSON.parse(JSON.stringify(value))  // values from the vm realm
const Dialog = load('components/BulkRescheduleDialog.tsx', {
  '../hooks/useAdminDialog': { useAdminDialog: () => ({ current: null }) },
  '../bulkReschedule': logic,
}).default

// Selection is capped at 50, per order and when selecting a whole page.
assert.equal(logic.BULK_RESCHEDULE_LIMIT, 50)
const fifty = Array.from({ length: 50 }, (_, index) => index + 1)
assert.deepEqual(plain(logic.toggleOrderSelection(fifty, 51, true)), { next: fifty, limited: true })
assert.deepEqual(plain(logic.toggleOrderSelection([1, 2], 3, true)), { next: [1, 2, 3], limited: false })
assert.deepEqual(plain(logic.toggleOrderSelection([1, 2], 2, true)), { next: [1, 2], limited: false })
assert.deepEqual(logic.toggleOrderSelection(fifty, 7, false).next.length, 49)
const page = logic.selectOrderPage(fifty.slice(0, 45), [44, 45, 60, 61, 62, 63, 64, 65, 66])
assert.equal(page.next.length, 50)
assert.equal(page.limited, true)
assert.deepEqual(plain(page.next.slice(-5)), [60, 61, 62, 63, 64])

// Drawer shortcut only for admin-assigned lessons, never customer designation.
const lesson = (overrides = {}) => ({ status: 'manually_assigned', is_preferred_coach: false, preferred_coach_id: 3, ...overrides })
assert.equal(logic.hasManualNonDesignated({ reservations: [lesson()] }), true)
assert.equal(logic.hasManualNonDesignated({ reservations: [lesson({ is_preferred_coach: true })] }), false)
assert.equal(logic.hasManualNonDesignated({ reservations: [lesson({ status: 'auto_assigned' })] }), false)
assert.equal(logic.hasManualNonDesignated({ reservations: [lesson({ preferred_coach_id: null })] }), false)

const noop = () => {}
// Confirmation explains the clear-and-reschedule, keep-on-failure and customer-designation rules.
const confirm = renderToStaticMarkup(React.createElement(Dialog, {
  count: 3, busy: false, error: null, result: null, onConfirm: noop, onRetry: noop, onClose: noop,
}))
assert.ok(confirm.includes('改回自動排課（3 張訂單）'))
assert.ok(confirm.includes('會清掉這些訂單中「人工排定」堂次的原教練，並重新自動排課'))
assert.ok(confirm.includes('排不出來（沒有可用教練或排課失敗）時，會保留原教練與原狀態'))
assert.ok(confirm.includes('客人指定教練的堂次會被跳過'))
assert.ok(confirm.includes('確認改回自動排課'))

// A request error shows the message and only a manual retry button.
const failed = renderToStaticMarkup(React.createElement(Dialog, {
  count: 3, busy: false, error: '網路中斷', result: null, onConfirm: noop, onRetry: noop, onClose: noop,
}))
assert.ok(failed.includes('role="alert"') && failed.includes('網路中斷'))
assert.ok(failed.includes('>再試一次<'))

// Results list each outcome with reasons; only kept orders get a retry button.
const coach = (id, name) => ({ id, name })
const result = {
  summary: { rescheduled: 1, kept: 1, skipped: 1 },
  results: [
    { order_id: 1, order_number: 'SL-QA-0001', outcome: 'rescheduled', reason_code: null, message: '已重新排課 1 組堂次',
      reservations: [{ reservation_id: 11, outcome: 'rescheduled', reason_code: null, message: '已重新排課',
        previous_coach: coach(1, '測試教練甲'), coach: coach(2, '測試教練乙') }] },
    { order_id: 2, order_number: 'SL-QA-0002', outcome: 'kept', reason_code: 'no_coach', message: '找不到可用教練，已保留原教練',
      reservations: [{ reservation_id: 21, outcome: 'kept', reason_code: 'no_coach', message: '找不到可用教練，已保留原教練',
        previous_coach: coach(1, '測試教練甲'), coach: coach(1, '測試教練甲') }] },
    { order_id: 3, order_number: 'SL-QA-0003', outcome: 'skipped', reason_code: 'customer_designated',
      message: '客人指定教練，不處理；如需改為不指定請走訂單異動流程',
      reservations: [{ reservation_id: 31, outcome: 'skipped', reason_code: 'customer_designated',
        message: '客人指定教練，不處理；如需改為不指定請走訂單異動流程', previous_coach: coach(3, '測試教練丙'), coach: coach(3, '測試教練丙') }] },
  ],
}
const shown = renderToStaticMarkup(React.createElement(Dialog, {
  count: 3, busy: false, error: null, result, onConfirm: noop, onRetry: noop, onClose: noop,
}))
assert.ok(shown.includes('改回自動排課結果'))
assert.ok(shown.includes('已排 1 張・保持原教練 1 張・跳過 1 張'))
assert.ok(shown.includes('測試教練甲 → 測試教練乙'))
assert.ok(shown.includes('找不到可用教練，已保留原教練'))
assert.ok(shown.includes('客人指定教練，不處理'))
assert.equal(shown.split('>再試一次<').length - 1, 1, 'only the kept order offers a manual retry')
assert.ok(!shown.includes('確認改回自動排課'))
assert.deepEqual(plain(logic.retryableOrderIds(result.results)), [2])

// No automatic retry, polling or refetch in the new code paths.
const sources = ['bulkReschedule.ts', 'components/BulkRescheduleDialog.tsx']
  .map(file => fs.readFileSync(path.join(__dirname, '../src/admin', file), 'utf8'))
for (const source of sources) assert.ok(!/setInterval|refetchInterval|retry:\s*[1-9]|retry:\s*true/.test(source))
const page_ = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
const hook = page_.slice(page_.indexOf('function useBulkReschedule'), page_.indexOf('function FullOrdersPage'))
assert.ok(hook.includes('retry: false'))
const listQuery = page_.slice(page_.indexOf("queryKey: ['admin', 'orders', { page"), page_.indexOf('const orders = pageData?.items'))
assert.ok(listQuery.includes('manual_non_designated') && listQuery.includes('retry: false') && listQuery.includes('refetchOnWindowFocus: false'))
