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

const match = (overrides = {}) => ({
  tier: 'T1', tier_label: '對上', suggest_only: false, order_id: 11, order_number: 'SL-20261201-000011',
  campus: '測試校區', contact_name: '測試客人', payment_id: 21, payment_status: 'pending', payment_status_label: '待確認付款',
  system_account: '45678', system_posted_date: null, expected_amount: 12000, order_created_date: '2026-12-01',
  first_lesson_date: '2026-12-20', flags: [], flag_labels: [],
  changes: [{ field: 'status', old: 'pending', new: 'paid' }, { field: 'bank_posted_date', old: null, new: '2026-12-10' }],
  ...overrides,
})
const row = (overrides = {}) => ({
  row_number: 2, bank_date: '2026-12-10', amount: 12000, memo: '跨行轉入 00012345678', tails: ['45678'],
  tier: 'T1', tier_label: '對上', match_total: 1, matches: [match()], flags: [], flag_labels: [], ...overrides,
})
const preview = {
  read_only: true, tolerance_days: 3, headers: ['交易日期', '存入', '摘要'],
  columns: { date: '交易日期', amount: '存入', withdraw: '', memo: ['摘要'] },
  date_range: { start: '2026-12-10', end: '2026-12-11' },
  summary: { bank_rows: 4, tiers: { T1: 1, T2: 0, T3: 1, T4: 1, unmatched: 1 }, conflict_rows: 1,
    skipped: { withdrawal: 2, fee: 1, non_positive: 0, invalid_date: 0, invalid_amount: 0, blank: 0 },
    skipped_total: 3, unposted: 1, candidates: 5 },
  rows: [
    row(),
    row({ row_number: 3, tier: 'T3', tails: ['24680'], matches: [match({ tier: 'T3', tier_label: '建議補／更正後五碼',
      changes: [{ field: 'bank_account', old: '11111', new: '24680' }] })] }),
    row({ row_number: 4, tier: 'T4', amount: 9000, memo: '=HYPERLINK("x")', tails: [], match_total: 12, flags: ['multi_order'],
      flag_labels: ['這筆銀行入帳對到多張訂單'],
      matches: [match({ tier: 'T4', suggest_only: true, flags: ['multi_order'], flag_labels: ['這筆銀行入帳對到多張訂單'] })] }),
    row({ row_number: 5, tier: 'unmatched', amount: 3210, memo: '不明, "款項"', tails: [], match_total: 0, matches: [] }),
  ],
  unposted: [{
    order_id: 31, order_number: 'SL-20261209-000031', campus: '測試校區', contact_name: '測試客人乙', payment_id: 41,
    payment_status: 'unpaid', payment_status_label: '未付款', system_account: '', system_posted_date: null,
    expected_amount: 5000, order_created_date: '2026-12-09', first_lesson_date: null, reason: '系統未入帳，銀行檔沒有對應入帳',
  }],
}

// Tier filtering and counts.
assert.deepEqual(csv.filterBankRows(preview.rows, 'all').map(r => r.row_number), [2, 3, 4, 5])
assert.deepEqual(csv.filterBankRows(preview.rows, 'T3').map(r => r.row_number), [3])
assert.deepEqual(csv.filterBankRows(preview.rows, 'unmatched').map(r => r.row_number), [5])
assert.deepEqual(csv.filterBankRows(preview.rows, 'conflict').map(r => r.row_number), [4])
assert.deepEqual({ ...csv.bankFilterCounts(preview.rows) }, { all: 4, conflict: 1, T1: 1, T2: 0, T3: 1, T4: 1, unmatched: 1 })

// Change descriptions show old → new.
assert.equal(csv.describeChange({ field: 'bank_account', old: '11111', new: '24680' }), '後五碼：11111 → 24680')
assert.equal(csv.describeChange({ field: 'status', old: 'pending', new: 'paid' }), '付款狀態：待確認付款 → 已付款')
assert.equal(csv.describeChange({ field: 'bank_posted_date', old: null, new: '2026-12-10' }), '入帳日：（空白） → 2026-12-10')

// Full CSV: BOM, every bank row including unmatched, unposted list, formula and quote escaping.
const text = csv.buildBankReconcileCsv(preview)
assert.ok(text.startsWith('﻿區塊,銀行列號,銀行日期,銀行存入金額,銀行末五碼候選'))
const lines = text.slice(1).trim().split('\r\n')
assert.equal(lines.length, 1 + 4 + 1 + 1, 'header + 4 bank lines + hidden-candidates line + 1 unposted')
assert.ok(lines[1].includes('T1 對上') && lines[1].includes('12000') && lines[1].includes('45678'))
assert.ok(lines[1].includes('付款狀態：待確認付款 → 已付款；入帳日：（空白） → 2026-12-10'))
assert.ok(lines[2].includes('後五碼：11111 → 24680'))
assert.ok(lines[3].includes(`"'=HYPERLINK(""x"")"`), 'formula cells are neutralised and quotes doubled')
assert.ok(lines[3].includes('這筆銀行入帳對到多張訂單'))
assert.ok(lines[4].includes('另有 11 張候選訂單未列出'))
assert.ok(lines[5].includes('金額待確認（系統對不到）') && lines[5].includes('"不明, ""款項"""'))
assert.ok(lines[6].startsWith('系統未入帳,') && lines[6].includes('SL-20261209-000031') && lines[6].includes('5000'))
for (const line of lines) assert.equal(line.split(',').length >= csv.BANK_CSV_HEADER.length, true)

// Tail columns keep leading zeros in Excel via a visible text prefix, never a ="..." formula.
assert.equal(csv.accountText('後五碼', '00123'), '後五碼 00123')
assert.equal(csv.accountText('末五碼', ''), '')
assert.equal(csv.accountText('後五碼', null), '')
const zeroText = csv.buildBankReconcileCsv({ ...preview, rows: [row({ tails: ['00123'],
  matches: [match({ system_account: '00456' })] })], unposted: [{ ...preview.unposted[0], system_account: '00789' }] })
const zeroLines = zeroText.slice(1).trim().split(String.fromCharCode(13, 10))
assert.equal(zeroLines[1].split(',')[4], '末五碼 00123')
assert.equal(zeroLines[1].split(',')[14], '後五碼 00456')
assert.equal(zeroLines[2].split(',')[14], '後五碼 00789')
assert.equal(/(^|,)"?[=+\-@]/m.test(zeroText.slice(1)), false, 'no cell starts with a formula character')

// Permission helper mirrors the backend rule.
const { canPreviewBankReconcile } = load('permissions.ts')
const hq = { is_manager: true, role: 'hq_admin', can_view_all_campuses: true, permissions: ['order_payments'] }
assert.equal(canPreviewBankReconcile(hq), true)
assert.equal(canPreviewBankReconcile({ ...hq, role: 'assistant' }), true)
for (const user of [
  { ...hq, permissions: ['order_view'] },
  { ...hq, role: 'campus_manager' },
  { ...hq, role: 'campus_principal' },
  { ...hq, can_view_all_campuses: false },
  { ...hq, is_manager: false },
  null,
]) assert.equal(canPreviewBankReconcile(user), false)

// Page: read-only notice, retry button only on error, conflicts highlighted, no auto-refetch machinery.
const pageSource = fs.readFileSync(path.join(__dirname, '../src/admin/pages/BankReconcilePage.tsx'), 'utf8')
for (const forbidden of ['useQuery', 'setInterval', 'refetchInterval', 'refetchOnWindowFocus: true', 'retry: true', 'useMutation']) {
  assert.equal(pageSource.includes(forbidden), false, forbidden)
}
function renderPage(states) {
  const calls = []
  const { default: Page } = load('pages/BankReconcilePage.tsx', {
    '../../contexts/SiteLocale': { useSiteLocale: () => ({ t: source => source }) },
    react: { useState: initial => [states.length ? states.shift() : initial, () => {}] },
    'lucide-react': { CheckSquare: () => null, Download: () => null, RotateCcw: () => null, Undo2: () => null, Upload: () => null },
    '../api/bankReconcile': {
      previewBankReconcile: (...args) => { calls.push(args); return Promise.resolve(preview) },
      applyBankReconcile: (...args) => { calls.push(args); return Promise.resolve(null) },
      revertBankReconcile: (...args) => { calls.push(args); return Promise.resolve(null) },
      bankErrorHeaders: () => [],
    },
    '../utils/bankReconcileCsv': csv,
    '../utils/bankReconcileApply': load('utils/bankReconcileApply.ts'),
    '../components/BankReconcileRecentPanel': { default: () => null },
  })
  return { html: renderToStaticMarkup(React.createElement(Page)), calls }
}
const empty = renderPage([])
assert.ok(empty.html.includes('預覽會列出可安全套用的變更'))
assert.equal(empty.html.includes('重試'), false)
assert.equal(empty.calls.length, 0, 'nothing is fetched on render')

const file = { name: 'bank.csv', size: 10 }
const failed = renderPage([file, '3', { date: '', amount: '', memo: '' }, null, false, '預覽失敗'])
assert.ok(failed.html.includes('role="alert"') && failed.html.includes('重試'))
assert.equal(failed.calls.length, 0)

// Column detection failure: the headers the server read fill the picker's datalist.
const { bankErrorHeaders } = load('api/bankReconcile.ts', { './axios': { default: {} } })
assert.deepEqual([...bankErrorHeaders({ response: { data: { headers: ['記帳', 3, '入金'] } } })], ['記帳', '入金'])
assert.deepEqual([...bankErrorHeaders(new Error('x'))], [])
const picker = renderPage([file, '3', { date: '', amount: '', memo: '' }, null, false, '找不到日期或存入金額欄位', 'all',
  ['記帳', '入金']])
assert.ok(picker.html.includes('<datalist id="bank-headers"><option value="記帳"></option><option value="入金"></option></datalist>'))
assert.ok(picker.html.includes('檔案裡讀到的欄位：記帳、入金') && picker.html.includes('<details class="md:col-span-2 text-sm" open'))

const shown = renderPage([file, '3', { date: '', amount: '', memo: '' }, preview, false, '', 'all'])
assert.ok(shown.html.includes('下載完整對帳表（CSV）'))
assert.ok(shown.html.includes('T1 對上（1）') && shown.html.includes('有衝突（1）'))
assert.ok(shown.html.includes('border-red-300'), 'conflict rows are highlighted red')
assert.ok(shown.html.includes('金額待確認'))
assert.ok(shown.html.includes('系統未入帳（1）') && shown.html.includes('SL-20261209-000031'))
assert.ok(shown.html.includes('已略過 3 列'))

const filtered = renderPage([file, '3', { date: '', amount: '', memo: '' }, preview, false, '', 'T3'])
assert.ok(filtered.html.includes('銀行入帳（1）') && filtered.html.includes('後五碼：11111 → 24680'))

// Navigation and route registration.
const nav = fs.readFileSync(path.join(__dirname, '../src/admin/consoleNavigation.ts'), 'utf8')
assert.ok(nav.includes("{ path: 'orders/bank-reconcile', label: '銀行對帳', access: '@bank-reconcile' }"))
const routes = fs.readFileSync(path.join(__dirname, '../src/admin/AdminRoutes.tsx'), 'utf8')
assert.ok(routes.includes("'orders/bank-reconcile': <BankReconcilePage />"))
console.log('bank reconcile tests passed')
