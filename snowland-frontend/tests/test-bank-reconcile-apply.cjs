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

const csv = load('utils/bankReconcileCsv.ts')
const apply = load('utils/bankReconcileApply.ts')
const siteLocale = { useSiteLocale: () => ({ t: (source, values = {}) =>
  source.replace(/\{(\w+)\}/g, (_, key) => values[key] ?? '') }) }

const match = (overrides = {}) => ({
  tier: 'T1', tier_label: '對上', suggest_only: false, order_id: 11, order_number: 'SL-20261201-000011',
  campus: '測試校區', contact_name: '測試客人', payment_id: 21, payment_status: 'pending', payment_status_label: '待確認付款',
  system_account: '45678', system_posted_date: null, expected_amount: 12000, order_created_date: '2026-12-01',
  first_lesson_date: '2026-12-20', flags: [], flag_labels: [], applied: false, applied_other_rows: [],
  changes: [{ field: 'status', old: 'pending', new: 'paid' }, { field: 'bank_posted_date', old: null, new: '2026-12-10' }],
  ...overrides,
})
const row = (overrides = {}) => ({
  row_number: 2, bank_date: '2026-12-10', amount: 12000, memo: '跨行轉入 00012345678', tails: ['45678'],
  tier: 'T1', tier_label: '對上', match_total: 1, matches: [match()], flags: [], flag_labels: [], ...overrides,
})
const rows = [
  row(),
  row({ row_number: 3, tier: 'T2', matches: [match({ tier: 'T2', payment_id: 22, system_posted_date: '2026-12-08',
    changes: [{ field: 'status', old: 'pending', new: 'paid' }, { field: 'bank_posted_date', old: '2026-12-08', new: '2026-12-10' }] })] }),
  row({ row_number: 4, tier: 'T3', tails: ['24680'], matches: [match({ tier: 'T3', suggest_only: true, payment_id: 23,
    changes: [{ field: 'status', old: 'pending', new: 'paid' }, { field: 'bank_account', old: '11111', new: '24680' }] })] }),
  row({ row_number: 5, tier: 'T4', tails: [], matches: [match({ tier: 'T4', suggest_only: true, payment_id: 24 })] }),
  // Unflagged-looking T1 but the bank row carries a flag (several orders): never bulk-selected.
  row({ row_number: 6, flags: ['multi_order'], flag_labels: ['這筆銀行入帳對到多張訂單'],
    matches: [match({ payment_id: 25 }), match({ payment_id: 26 })] }),
  row({ row_number: 7, tails: ['45678', '99999'], matches: [match({ payment_id: 27, suggest_only: true, flags: ['multi_tail'],
    flag_labels: ['銀行摘要有多組末五碼，請人工確認是哪一組'] })] }),
  row({ row_number: 8, matches: [match({ payment_id: 28, applied: true })] }),
  row({ row_number: 9, matches: [match({ payment_id: 29, status: 'paid', payment_status: 'paid', changes: [] })] }),
  // Paid with another date: flagged, only an explicit 確認覆蓋 adds the date change.
  row({ row_number: 10, tier: 'T2', matches: [match({ tier: 'T2', payment_id: 30, payment_status: 'paid', suggest_only: true,
    system_posted_date: '2026-12-05', changes: [], flags: ['paid_date_differs'], flag_labels: ['系統已付款但入帳日不同，不會覆蓋'] })] }),
]

// 全選 only takes unflagged T1/T2 with something to write, not yet applied.
assert.deepEqual([...apply.bulkSafeKeys(rows)], ['2:21', '3:22'])
assert.deepEqual([...apply.bulkSafeKeys(rows, new Set(['2:21']))], ['3:22'])
for (const [index, expected] of [[2, true], [3, true], [4, true], [5, true], [0, false], [1, false]]) {
  assert.equal(apply.needsConfirmation(rows[index], rows[index].matches[0]), expected, `row ${rows[index].row_number}`)
}

// Overwrite of a paid payment is opt-in and shows old → new.
const paidRow = rows[8]
assert.deepEqual([...apply.overwriteChanges(paidRow, paidRow.matches[0]).map(csv.describeChange)], ['入帳日：2026-12-05 → 2026-12-10'])
assert.deepEqual([...apply.plannedChanges(paidRow, paidRow.matches[0], false)], [])
assert.equal(apply.plannedChanges(paidRow, paidRow.matches[0], true).length, 1)
assert.deepEqual([...apply.overwriteChanges(rows[0], rows[0].matches[0])], [], 'unpaid rows never get overwrite options')

// The apply item carries the preview's old values, the exact new values and the row + match flags.
const item = apply.buildApplyItem(rows[4], rows[4].matches[0], { overwrite: false, confirmed: true })
assert.deepEqual(JSON.parse(JSON.stringify(item)), {
  payment_id: 25,
  bank: { row_number: 6, date: '2026-12-10', amount: 12000, tails: ['45678'], flags: ['multi_order'] },
  expected: { status: 'pending', bank_account: '45678', bank_posted_date: null },
  changes: [{ field: 'status', new: 'paid' }, { field: 'bank_posted_date', new: '2026-12-10' }],
  confirm_suggestion: true, confirm_overwrite: false,
})
const overwriteItem = apply.buildApplyItem(paidRow, paidRow.matches[0], { overwrite: true, confirmed: true })
assert.deepEqual(JSON.parse(JSON.stringify(overwriteItem.changes)), [{ field: 'bank_posted_date', new: '2026-12-10' }])
assert.equal(overwriteItem.confirm_overwrite, true)
const legacyPaid = { ...paidRow.matches[0], system_account: '11111',
  changes: [{ field: 'bank_account', old: '11111', new: '45678' }] }
assert.deepEqual([...apply.plannedChanges(paidRow, legacyPaid, true)].map(change => change.field), ['bank_posted_date'])
assert.deepEqual(apply.selectedPairs(rows, { '4:23': { overwrite: false, confirmed: true }, '2:21': { overwrite: false, confirmed: false } })
  .map(pair => pair.key), ['2:21', '4:23'], 'pairs follow bank-row order')

// CSV gets an 已套用 column: preview-applied or applied in this session.
assert.equal(csv.BANK_CSV_HEADER.at(-1), '已套用')
const preview = {
  read_only: true, tolerance_days: 3, headers: [], columns: { date: '交易日期', amount: '存入', withdraw: '', memo: [] },
  date_range: { start: '2026-12-10', end: '2026-12-10' },
  summary: { bank_rows: rows.length, tiers: { T1: 5, T2: 2, T3: 1, T4: 1, unmatched: 0 }, conflict_rows: 3,
    skipped: { withdrawal: 0, fee: 0, non_positive: 0, invalid_date: 0, invalid_amount: 0, blank: 0 },
    skipped_total: 0, unposted: 0, candidates: 10 },
  rows, unposted: [],
}
const csvLines = csv.buildBankReconcileCsv(preview, new Set(['3:22'])).slice(1).trim().split('\r\n')
const appliedColumn = line => line.split(',').at(-1)
assert.equal(appliedColumn(csvLines[1]), '否')
assert.equal(appliedColumn(csvLines[2]), '是', 'applied in this session')
assert.equal(appliedColumn(csvLines.find(line => line.includes(',8,'))), '是', 'applied before (preview flag)')

// Page: no auto-refetch machinery anywhere in the bank reconcile UI.
const pageSource = fs.readFileSync(path.join(__dirname, '../src/admin/pages/BankReconcilePage.tsx'), 'utf8')
const panelSource = fs.readFileSync(path.join(__dirname, '../src/admin/components/BankReconcileRecentPanel.tsx'), 'utf8')
for (const source of [pageSource, panelSource]) {
  for (const forbidden of ['setInterval', 'refetchInterval', 'refetchOnWindowFocus: true', 'retry: true', 'useMutation']) {
    assert.equal(source.includes(forbidden), false, forbidden)
  }
}
assert.ok(panelSource.includes('retry: false') && panelSource.includes('refetchOnWindowFocus: false'))

function renderPage(states) {
  const calls = []
  const { default: Page } = load('pages/BankReconcilePage.tsx', {
    '../../contexts/SiteLocale': siteLocale,
    react: { useState: initial => [states.length ? states.shift() : initial, () => {}] },
    'lucide-react': { CheckSquare: () => null, Download: () => null, RotateCcw: () => null, Undo2: () => null, Upload: () => null },
    '../api/bankReconcile': new Proxy({}, { get: (_, name) => name === 'bankErrorHeaders' ? () => [] : (...args) => { calls.push([name, args]); return Promise.resolve(null) } }),
    '../utils/bankReconcileCsv': csv,
    '../utils/bankReconcileApply': apply,
    '../components/BankReconcileRecentPanel': { default: () => React.createElement('div', { id: 'recent-panel' }) },
  })
  return { html: renderToStaticMarkup(React.createElement(Page)), calls }
}
const file = { name: 'bank.csv', size: 10 }
// useState order: file, tolerance, picks, preview, busy, error, filter, fileHeaders, selected, overwrite, confirming,
// applying, applyError, applyResult, appliedKeys, lastApply, reverting, revertMessage, revertedIds, refreshToken
const base = [file, '3', { date: '', amount: '', memo: '' }, preview, false, '', 'all', []]

const idle = renderPage([...base])
assert.ok(idle.html.includes('全選可安全套用的列（2）'))
assert.ok(idle.html.includes('套用 0 筆') && /<button[^>]*disabled=""[^>]*>套用 0 筆/.test(idle.html), 'nothing selected: apply disabled')
assert.ok(idle.html.includes('（建議列，需逐筆確認）'))
assert.ok(idle.html.includes('✓ 已套用'))
assert.ok(idle.html.includes('確認覆蓋入帳日 2026-12-05 → 2026-12-10'))
assert.ok(idle.html.includes('id="recent-panel"'))
assert.equal(idle.calls.length, 0, 'nothing is fetched or written on render')
const blockedRow = row({ matches: [match({ blocked_reasons: [{ code: 'loyalty', detail: '需要人工核對會員紅利' }] })] })
const blockedPreview = { ...preview, rows: [blockedRow] }
const blocked = renderPage([file, '3', { date: '', amount: '', memo: '' }, blockedPreview, false, '', 'all', [],
  { '2:21': { overwrite: false, confirmed: false } }])
assert.ok(blocked.html.includes('暫停套用：需要人工核對會員紅利'))
assert.ok(blocked.html.includes('全選可安全套用的列（0）'))
assert.ok(!blocked.html.includes('aria-label="勾選套用'))
assert.ok(csv.buildBankReconcileCsv(blockedPreview).includes('需要人工核對會員紅利'))

const chosen = renderPage([...base, { '2:21': { overwrite: false, confirmed: false }, '4:23': { overwrite: false, confirmed: true } }])
assert.ok(chosen.html.includes('將寫入 2 筆'))
assert.ok(chosen.html.includes('套用 2 筆'))
assert.ok(chosen.html.includes('SL-20261201-000011 · 銀行第 4 列 2026-12-10'))
assert.ok(chosen.html.includes('（已逐筆確認）：付款狀態：待確認付款 → 已付款；後五碼：11111 → 24680'))

// Confirmation dialog for a suggestion row lists old → new and the flags.
const dialog = renderPage([...base, {}, {}, { row: rows[5], match: rows[5].matches[0] }])
assert.ok(dialog.html.includes('role="dialog"') && dialog.html.includes('確認勾選這筆建議'))
assert.ok(dialog.html.includes('付款狀態：待確認付款 → 已付款') && dialog.html.includes('入帳日：（空白） → 2026-12-10'))
assert.ok(dialog.html.includes('銀行摘要有多組末五碼'))
assert.ok(dialog.html.includes('確認勾選這一列') && dialog.html.includes('取消'))

// Apply results per row: success with 還原, rejection with the server reason; failure shows a manual 重試 only.
const result = {
  applied: 1, rejected: 1, results: [
    { status: 'applied', payment_id: 21, bank_row: 2, entry_id: 'e1', tier: 'T1', order_id: 11, order_number: 'SL-20261201-000011',
      before: { status: 'pending', bank_account: '45678', bank_posted_date: null },
      after: { status: 'paid', bank_account: '45678', bank_posted_date: '2026-12-10' }, restore_expired_courses: false },
    { status: 'rejected', payment_id: 22, bank_row: 3, code: 'changed_since_preview', detail: '預覽後付款資料已被修改：後五碼：45678 → 現在 45679' },
  ],
}
const done = renderPage([...base, {}, {}, null, false, '', result, ['2:21']])
assert.ok(done.html.includes('套用結果：成功 1 筆，被拒 1 筆'))
assert.ok(done.html.includes('成功：SL-20261201-000011（銀行第 2 列）付款狀態：待確認付款 → 已付款；入帳日：（空白） → 2026-12-10'))
assert.ok(done.html.includes('被拒：付款 #22（銀行第 3 列）— 預覽後付款資料已被修改'))
assert.ok(done.html.includes('還原'))
assert.ok(done.html.includes('全選可安全套用的列（1）'), 'applied pairs drop out of 全選')
const reverted = renderPage([...base, {}, {}, null, false, '', result, ['2:21'], null, null, '已還原 SL-20261201-000011。已送出的付款確認通知不會收回', ['e1']])
assert.ok(reverted.html.includes('已還原 SL-20261201-000011。已送出的付款確認通知不會收回'))
assert.ok(reverted.html.includes('>已還原</span>'))

const failedItems = [apply.buildApplyItem(rows[0], rows[0].matches[0], { overwrite: false, confirmed: false })]
const failed = renderPage([...base, {}, {}, null, false, '套用失敗，沒有寫入任何資料。請確認網路後按「重試」。', null, [], failedItems])
assert.ok(failed.html.includes('role="alert"') && failed.html.includes('套用失敗') && failed.html.includes('重試'))
assert.equal(failed.calls.length, 0, 'no automatic resend')

// Recent panel: one query with retry/refetch off, per-entry 還原 or the reason it is blocked.
const entries = [
  { entry_id: 'e1', payment_id: 21, order_id: 11, order_number: 'SL-20261201-000011', campus: '測試校區',
    applied_at: '2026-12-10T02:00:00+00:00', applied_by: 'lily-test', bank_row: 2, bank_date: '2026-12-10', amount: 12000, tier: 'T1',
    before: { status: 'pending', bank_account: '45678', bank_posted_date: null },
    after: { status: 'paid', bank_account: '45678', bank_posted_date: '2026-12-10' },
    current: { status: 'paid', bank_account: '45678', bank_posted_date: '2026-12-10' },
    reverted_at: null, reverted_by: '', can_revert: true, blocked_reason: '' },
  { entry_id: 'e2', payment_id: 22, order_id: 12, order_number: 'SL-20261201-000012', campus: '',
    applied_at: '2026-12-10T01:00:00+00:00', applied_by: 'lily-test', bank_row: 3, bank_date: '2026-12-10', amount: 8000, tier: 'T3',
    before: { status: 'pending', bank_account: '11111', bank_posted_date: null },
    after: { status: 'paid', bank_account: '24680', bank_posted_date: '2026-12-10' },
    current: { status: 'paid', bank_account: '99999', bank_posted_date: '2026-12-10' },
    reverted_at: null, reverted_by: '', can_revert: false, blocked_reason: '套用後已被修改' },
]
let queryOptions = null
const { default: Panel, entryChanges } = load('components/BankReconcileRecentPanel.tsx', {
  '../../contexts/SiteLocale': siteLocale,
  '@tanstack/react-query': { useQuery: options => { queryOptions = options; return { data: entries, isLoading: false, isFetching: false, error: null, refetch: () => {} } } },
  'lucide-react': { RotateCcw: () => null, Undo2: () => null },
  '../api/bankReconcile': { fetchRecentBankApplies: () => Promise.resolve(entries) },
  '../utils/bankReconcileCsv': csv,
})
const panel = renderToStaticMarkup(React.createElement(Panel, { refreshToken: 4, reverting: null, onRevert: () => {} }))
assert.equal(queryOptions.retry, false)
assert.equal(queryOptions.refetchOnWindowFocus, false)
assert.deepEqual([...queryOptions.queryKey], ['admin', 'bank-reconcile', 'applied', 4])
assert.deepEqual([...entryChanges(entries[1])], ['付款狀態：待確認付款 → 已付款', '後五碼：11111 → 24680', '入帳日：（空白） → 2026-12-10'])
assert.ok(panel.includes('lily-test 於') && panel.includes('套用'))
assert.ok(panel.includes('不能還原：套用後已被修改'))
assert.equal((panel.match(/>還原</g) || []).length, 1)
console.log('bank reconcile apply tests passed')

// One bank deposit pays one order: ticking one pair on a bank row locks the row's other pairs.
const multiRow = rows[4]
const [firstPair, secondPair] = multiRow.matches
assert.equal(apply.rowTakenByOther(multiRow, firstPair, {}), false)
assert.equal(apply.rowTakenByOther(multiRow, secondPair, { '6:25': { overwrite: false, confirmed: true } }), true)
assert.equal(apply.rowTakenByOther(multiRow, firstPair, { '6:25': { overwrite: false, confirmed: true } }), false,
  'the ticked pair itself stays editable')
assert.equal(apply.rowTakenByOther(multiRow, secondPair, {}, new Set(['6:25'])), true, 'applied in this session')
assert.equal(apply.rowTakenByOther(row({ row_number: 6, matches: [match({ payment_id: 25, applied: true }), match({ payment_id: 26 })] }),
  { payment_id: 26 }, {}), true, 'applied before (from the preview)')
assert.equal(apply.rowTakenByOther(rows[0], rows[0].matches[0], { '3:22': { overwrite: false, confirmed: false } }), false,
  'other bank rows do not lock this one')
console.log('bank reconcile same-row single-select tests passed')

// Review r2: re-upload of the same file. P and Q are two 12,000 orders without tails; bank rows 2 and 3 are both
// 12/10, 12,000, cash. Row 2 was applied to P. The server now reports P on row 3 as applied_other_rows [2], not
// applied, so Q on row 3 stays tickable and only a hint is shown.
const cashMatch = (payment_id, overrides = {}) => match({ tier: 'T4', suggest_only: true, payment_id, system_account: '',
  flags: ['multi_order', 'multi_bank'], flag_labels: ['這筆銀行入帳對到多張訂單', '同一張訂單對到多筆銀行入帳'], ...overrides })
const cashRow = (row_number, matches) => row({ row_number, tier: 'T4', tails: [], memo: '現金存入', match_total: 2,
  flags: ['multi_order', 'multi_bank'], flag_labels: [], matches })
const reuploaded = [
  cashRow(2, [cashMatch(41, { applied: true, payment_status: 'paid', changes: [] }), cashMatch(42, { order_number: 'SL-Q' })]),
  cashRow(3, [cashMatch(41, { applied_other_rows: [2], payment_status: 'paid', changes: [] }), cashMatch(42, { order_number: 'SL-Q' })]),
]
const [rowTwo, rowThree] = reuploaded
assert.equal(apply.rowTakenByOther(rowThree, rowThree.matches[1], {}), false, 'row 3 / Q is not locked by P applied on row 2')
assert.equal(apply.rowTakenByOther(rowTwo, rowTwo.matches[1], {}), true, 'row 2 / Q is locked: row 2 itself is applied to P')
assert.equal(apply.appliedElsewhereHint(rowThree.matches[0]), '第 2 列已套用到此單（同日同額已套用，請確認不是同一筆入帳）')
assert.equal(apply.appliedElsewhereHint(rowThree.matches[1]), '')
const tailedElsewhere = { ...rows[0], matches: [match({ applied_other_rows: [5] })] }
assert.deepEqual([...apply.bulkSafeKeys([tailedElsewhere])], [], 'same date + amount applied from another row: never 全選')
const reuploadPreview = { ...preview, rows: reuploaded, summary: { ...preview.summary, bank_rows: 2 } }
const reuploadPage = renderPage([file, '3', { date: '', amount: '', memo: '' }, reuploadPreview, false, '', 'all', []])
assert.ok(reuploadPage.html.includes('第 2 列已套用到此單'), 'same-day same-amount hint is kept')
const qOnRowThree = reuploadPage.html.match(/<input[^>]*aria-label="勾選套用 SL-Q"[^>]*>/g) || []
assert.equal(qOnRowThree.length, 2, 'Q has a checkbox on rows 2 and 3')
assert.equal(qOnRowThree[0].includes('disabled'), true, 'row 2: Q locked, P is applied to this very row')
assert.equal(qOnRowThree[1].includes('disabled'), false, 'row 3: Q can be ticked')
assert.equal((reuploadPage.html.match(/一筆入帳只能銷一張單/g) || []).length, 1, 'only row 2 shows the lock note')
console.log('bank reconcile re-upload tests passed')
