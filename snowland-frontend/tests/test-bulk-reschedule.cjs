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
const baseProps = {
  selectionLabel: '3 張訂單', preview: null, previewBusy: false, previewError: null, releaseImportManual: false,
  busy: false, error: null, result: null,
  onReleaseChange: noop, onRefreshPreview: noop, onConfirm: noop, onRetry: noop, onNextBatch: noop, onClose: noop,
}
const lessonRow = (reservation_id, action, extra = {}) => ({
  reservation_id, action, reason_code: action === 'skip' ? 'customer_designated' : null,
  message: action === 'skip' ? '客人指定教練，不處理' : '重新自動排課', coach: action === 'release' ? { id: 1, name: '測試教練甲' } : null,
  status: 'manual_assignment_needed', lessons: [{ date: '2027-01-28', start_time: '09:00', end_time: '13:00' }], ...extra,
})
const preview = {
  mode: 'filters', order_ids: [1, 2, 3], total_matching: 120, remaining: 120, has_more: true,
  next_after: { date: '2027-01-30', id: 3 }, release_import_manual: false,
  orders: [
    { order_id: 1, order_number: 'SL-QA-0001', message: null, reservations: [lessonRow(11, 'release')] },
    { order_id: 2, order_number: 'SL-QA-0002', message: null, reservations: [lessonRow(21, 'schedule')] },
    { order_id: 3, order_number: 'SL-QA-0003', message: null, reservations: [lessonRow(31, 'skip')] },
  ],
  summary: { orders: 3, release: 1, schedule: 1, skip: 1, orders_with_work: 2 },
}

// Before the preview arrives nothing can be confirmed; the rules are explained up front.
const loading = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, previewBusy: true }))
assert.ok(loading.includes('改回自動排課（3 張訂單）'))
assert.ok(loading.includes('正在預覽這一批會動哪些訂單'))
assert.ok(loading.includes('「人工排定」的堂次會清掉原教練，再重新自動排課'))
assert.ok(loading.includes('「不指定、沒有教練」且狀態是需人工排課或排定失敗的堂次，會直接重新自動排課'))
assert.ok(loading.includes('排不出來（沒有可用教練或排課失敗）時，會保留原教練與原狀態'))
assert.ok(loading.includes('客人指定教練的堂次永遠不會動'))
assert.ok(loading.includes('不會寄送任何教練或客人通知，也不會自動重試'))
const disabledConfirm = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, previewBusy: true }))
assert.match(disabledConfirm, /<button[^>]*disabled=""[^>]*>確認改回自動排課/)

// The import-created manual release checkbox is shown, unticked by default, and says what it does.
assert.ok(loading.includes('一併放掉匯入時建立的人工排定'))
assert.ok(loading.includes('預設不勾'))
assert.ok(!/<input[^>]*checked=""/.test(loading), 'checkbox is off by default')
const ticked = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, preview, releaseImportManual: true }))
assert.ok(/<input[^>]*type="checkbox"[^>]*checked=""/.test(ticked) || /<input[^>]*checked=""[^>]*type="checkbox"/.test(ticked))

// The preview lists which orders and lessons will be touched before anything runs.
const previewed = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, selectionLabel: '依目前篩選全選，共 120 張', preview }))
assert.ok(previewed.includes('依目前篩選共 120 張訂單，本批 3 張（上課日期早的先處理）；之後還有 117 張。'))
assert.ok(previewed.includes('會動 2 組堂次（放掉原教練重排 1、直接重新排課 1）・跳過 1 組。確認前不會排任何課。'))
assert.ok(previewed.includes('SL-QA-0001') && previewed.includes('放掉原教練後重排') && previewed.includes('目前教練：測試教練甲'))
assert.ok(previewed.includes('2027-01-28 09:00–13:00'))
assert.ok(previewed.includes('客人指定教練，不處理'))
assert.ok(previewed.includes('確認改回自動排課（本批 3 張）'))
assert.doesNotMatch(previewed, /<button[^>]*disabled=""[^>]*>確認改回自動排課/)

// A preview with nothing to do cannot be confirmed.
const idle = { ...preview, orders: [preview.orders[2]], summary: { orders: 1, release: 0, schedule: 0, skip: 1, orders_with_work: 0 } }
assert.match(renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, preview: idle })), /<button[^>]*disabled=""[^>]*>確認改回自動排課/)

// Review round 1: a batch where everything is skipped must not trap the user on batch 1.
const idleMarkup = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, preview: idle }))
assert.ok(idleMarkup.includes('略過這批，預覽下一批'), 'preview state with has_more offers the next batch')
assert.ok(idleMarkup.includes('這一批沒有可處理的堂次'))
const idleLast = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, preview: { ...idle, has_more: false, next_after: null } }))
assert.ok(!idleLast.includes('預覽下一批'), 'no next-batch button when the preview is the last batch')
assert.ok(idleLast.includes('這一批沒有可處理的堂次'))
const pageSource = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
assert.ok(pageSource.includes('result?.next_after ?? preview?.next_after'), 'next batch cursor also comes from the preview')
assert.ok(logic.BULK_RESCHEDULE_CONFIRM_LINES.some(line => line.includes('後台手動安排的人工排定一律不放掉')))

// A stale batch error offers a manual re-preview; a preview error too.
const stale = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, preview, error: '訂單資料已有變動，請重新預覽後再確認執行' }))
assert.ok(stale.includes('role="alert"') && stale.includes('>重新預覽<'))
const previewFailed = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, previewError: '網路中斷' }))
assert.ok(previewFailed.includes('網路中斷') && previewFailed.includes('>重新預覽<'))

// A request error shows the message and only a manual retry button.
const failed = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, preview, error: '網路中斷' }))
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
const shown = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, result }))
assert.ok(shown.includes('改回自動排課結果'))
assert.ok(shown.includes('已排 1 張・保持原教練 1 張・跳過 1 張'))
assert.ok(shown.includes('測試教練甲 → 測試教練乙'))
assert.ok(shown.includes('找不到可用教練，已保留原教練'))
assert.ok(shown.includes('客人指定教練，不處理'))
assert.equal(shown.split('>再試一次<').length - 1, 1, 'only the kept order offers a manual retry')
assert.ok(!shown.includes('確認改回自動排課'))
assert.deepEqual(plain(logic.retryableOrderIds(result.results)), [2])

// Select-all results: the next batch is a separate, manual button; the backend never auto-continues.
const batchResult = { ...result, has_more: true, remaining: 120, next_after: { date: '2027-01-30', id: 3 } }
const batchShown = renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, result: batchResult }))
assert.ok(batchShown.includes('預覽下一批') && batchShown.includes('還有 117 張') && batchShown.includes('系統不會自動繼續'))
assert.ok(!shown.includes('預覽下一批'), 'no next-batch button when everything is done')

// Retrying from a select-all batch keeps backoffice manual assignments protected and keeps the batch cursor.
const filtersSelection = { kind: 'filters', filters: {}, after: null }
assert.deepEqual(plain(logic.retrySelection(filtersSelection, [2])), { kind: 'ids', ids: [2], keepManual: true })
assert.deepEqual(plain(logic.retrySelection({ kind: 'ids', ids: [2, 3] }, [2])), { kind: 'ids', ids: [2], keepManual: false })
const retried = { summary: { rescheduled: 0, kept: 1, skipped: 0 }, results: [result.results[1]],
  mode: 'order_ids', order_ids: [2], total_matching: 1, remaining: 0, has_more: false, next_after: null }
const merged = logic.mergeRetryResult(batchResult, retried)
assert.deepEqual(plain(merged.results), plain(retried.results))
assert.deepEqual(plain(merged.summary), plain(retried.summary))
assert.equal(merged.has_more, true)
assert.equal(merged.remaining, 120)
assert.deepEqual(plain(merged.next_after), { date: '2027-01-30', id: 3 })
assert.ok(renderToStaticMarkup(React.createElement(Dialog, { ...baseProps, result: merged })).includes('預覽下一批'), 'next batch survives a retry')
assert.equal(logic.mergeRetryResult(null, retried), retried)
const ordersApi = fs.readFileSync(path.join(__dirname, '../src/admin/api/orders.ts'), 'utf8')
assert.ok(ordersApi.includes("keep_manual: true") && ordersApi.includes('selection.keepManual'), 'retry body carries keep_manual')
const pageSrc = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
assert.ok(pageSrc.includes('retrySelection(selection, ids)') && pageSrc.includes('mergeRetryResult(prev, data)'))

// Select-all sends the list filters (same keys as the list query) and never loads all orders into the page.
assert.deepEqual(plain(logic.filtersFromList({
  search: '', status: '', paymentStatus: 'paid', includeTest: false, manualOnly: false,
  dateBasis: 'lesson', start: '2027-01-28', end: '2027-01-31', unassignedCoach: '1',
})), { payment_status: 'paid', date_basis: 'lesson', start: '2027-01-28', end: '2027-01-31', unassigned_coach: '1' })
assert.deepEqual(plain(logic.filtersFromList({
  search: 'QA', status: 'manual_assignment_needed', paymentStatus: '', includeTest: true, manualOnly: true,
  dateBasis: '', start: '', end: '', unassignedCoach: '',
})), { search: 'QA', status: 'manual_assignment_needed', include_test: '1', manual_non_designated: '1' })

// The drawer shortcut also covers unassigned lessons that are waiting for manual scheduling.
const waiting = (overrides = {}) => ({ status: 'manual_assignment_needed', is_preferred_coach: false, preferred_coach_id: null, ...overrides })
assert.equal(logic.hasBulkReschedulable({ reservations: [waiting()] }), true)
assert.equal(logic.hasBulkReschedulable({ reservations: [waiting({ status: 'auto_assignment_failed' })] }), true)
assert.equal(logic.hasBulkReschedulable({ reservations: [waiting({ status: 'created' })] }), true)
assert.equal(logic.hasBulkReschedulable({ reservations: [waiting({ is_preferred_coach: true })] }), false)
assert.equal(logic.hasBulkReschedulable({ reservations: [waiting({ status: 'auto_assigned', preferred_coach_id: 3 })] }), false)
assert.equal(logic.hasBulkReschedulable({ reservations: [lesson()] }), true)

// No automatic retry, polling or refetch in the new code paths.
const sources = ['bulkReschedule.ts', 'components/BulkRescheduleDialog.tsx']
  .map(file => fs.readFileSync(path.join(__dirname, '../src/admin', file), 'utf8'))
for (const source of sources) assert.ok(!/setInterval|refetchInterval|retry:\s*[1-9]|retry:\s*true/.test(source))
const page_ = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
const hook = page_.slice(page_.indexOf('function useBulkReschedule'), page_.indexOf('function FullOrdersPage'))
assert.ok(hook.includes('retry: false'))
assert.ok(!/refetchInterval|setInterval|setTimeout/.test(hook), 'the batch hook never polls or auto-continues')
assert.ok(hook.includes('previewBulkReschedule') && hook.includes('expected'), 'executing a select-all batch sends the previewed order ids')
assert.ok(page_.includes("kind: 'filters'") && page_.includes('依目前篩選全選並預覽'), 'the list offers select-all by current filters')
const listQuery = page_.slice(page_.indexOf("queryKey: ['admin', 'orders', { page"), page_.indexOf('const orders = pageData?.items'))
assert.ok(listQuery.includes('manual_non_designated') && listQuery.includes('retry: false') && listQuery.includes('refetchOnWindowFocus: false'))
