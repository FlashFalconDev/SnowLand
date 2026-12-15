// 補原始訂購日期（預覽→確認）與訂課月報：失敗只顯示錯誤、不自動重試，重試只能由使用者按鈕觸發。
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const { JSDOM } = require('jsdom')
const React = require('react')
const { createRoot } = require('react-dom/client')
const ts = require('typescript')

function compile(rel) {
  const source = readFileSync(join(__dirname, '../src/admin', rel), 'utf8')
  return ts.transpileModule(source, { compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText
}

function loadModule(rel, modules) {
  const exports = {}
  const sandbox = { exports, module: { exports }, React, setTimeout: () => 0, URL: { createObjectURL: () => 'blob:x', revokeObjectURL: () => {} },
    Blob, FormData, require: name => {
      if (name === 'react') return React
      if (name === 'react/jsx-runtime') return require('react/jsx-runtime')
      if (name in modules) return modules[name]
      if (name === 'lucide-react') return new Proxy({}, { get: () => () => null })
      throw new Error(`unexpected import ${name}`)
    } }
  vm.runInNewContext(compile(rel), vm.createContext({ ...sandbox, document: global.document, window: global.window }))
  return sandbox.module.exports
}

async function mount(t, rel, modules) {
  const { window } = new JSDOM('<main></main>')
  global.window = window
  global.document = window.document
  global.IS_REACT_ACT_ENVIRONMENT = true
  const root = createRoot(document.querySelector('main'))
  t.after(async () => {
    await React.act(async () => root.unmount())
    window.close()
    delete global.window
    delete global.document
    delete global.IS_REACT_ACT_ENVIRONMENT
  })
  const page = loadModule(rel, modules).default
  await React.act(async () => root.render(React.createElement(page)))
  return window
}

const click = async el => React.act(async () => { el.dispatchEvent(new window.MouseEvent('click', { bubbles: true })) })
const byText = (text, tag = 'button') => [...document.querySelectorAll(tag)].find(el => el.textContent.includes(text))
const chooseFile = async name => {
  const input = document.querySelector('input[type=file]')
  const file = new window.File(['x'], name)
  Object.defineProperty(input, 'files', { value: [file], configurable: true })
  await React.act(async () => { input.dispatchEvent(new window.Event('change', { bubbles: true })) })
  return file
}

const row = (n, status, extra = {}) => ({ row_number: n, order_number: `SL-${n}`, input_date: '2026-03-05', status, message_zh: '', new_value: '2026-03-05 00:00', old_value: '', overwrite: status === 'overwrite', ...extra })
const summary = (extra = {}) => ({ total: 2, mappable: 2, will_change: 2, overwrite: 0, not_found: 0, bad_date: 0, errors: 0, file_sha256: 'x', ...extra })
const helpers = { saveBlob: () => {}, apiErrorText: async (_e, fallback) => fallback }

test('預覽有錯誤列時顯示中文錯誤且不能套用', async t => {
  const calls = { preview: 0, apply: 0 }
  await mount(t, 'pages/OrderDateBackfillPage.tsx', { '../api/orderDates': { ...helpers,
    downloadBackfillTemplate: async () => new Blob(['x']),
    previewBackfill: async () => { calls.preview++; return { summary: summary({ errors: 1, not_found: 1, mappable: 1, will_change: 1 }), rows: [row(2, 'ok'), row(3, 'error', { code: 'not_found', message_zh: '找不到這張訂單（編號不存在、不是本校的訂單，或訂單已刪除）', new_value: '' })] } },
    applyBackfill: async () => { calls.apply++; return {} } } })
  await chooseFile('dates.xlsx')
  await click(byText('預覽'))
  assert.equal(calls.preview, 1)
  assert.match(document.body.textContent, /找不到這張訂單/)
  assert.match(document.body.textContent, /有 1 列錯誤/)
  const apply = byText('確認套用')
  assert.equal(apply.disabled, true)
  await click(apply)
  assert.equal(calls.apply, 0)
})

test('覆蓋既有值要先勾選確認才能套用，套用成功顯示張數', async t => {
  const applies = []
  await mount(t, 'pages/OrderDateBackfillPage.tsx', { '../api/orderDates': { ...helpers,
    downloadBackfillTemplate: async () => new Blob(['x']),
    previewBackfill: async () => ({ summary: summary({ overwrite: 1 }), rows: [row(2, 'ok'), row(3, 'overwrite', { old_value: '2026-01-01 00:00', message_zh: '這張訂單已有原始訂購日期 2026-01-01 00:00，套用後會被覆蓋為 2026-03-05 00:00' })] }),
    applyBackfill: async (file, overwrite) => { applies.push(overwrite); return { summary: summary({ overwrite: 1 }), rows: [], applied: 2 } } } })
  await chooseFile('dates.csv')
  await click(byText('預覽'))
  assert.match(document.body.textContent, /會被覆蓋/)
  const apply = byText('確認套用')
  assert.equal(apply.disabled, true)
  await click(document.querySelector('input[type=checkbox]'))
  assert.equal(byText('確認套用').disabled, false)
  await click(byText('確認套用'))
  assert.deepEqual(applies, [true])
  assert.match(document.body.textContent, /共更新 2 張訂單/)
})

test('套用失敗只顯示錯誤，不自動重送；使用者再按才重試', async t => {
  let applies = 0
  await mount(t, 'pages/OrderDateBackfillPage.tsx', { '../api/orderDates': { ...helpers,
    downloadBackfillTemplate: async () => new Blob(['x']),
    previewBackfill: async () => ({ summary: summary(), rows: [row(2, 'ok')] }),
    applyBackfill: async () => { applies++; throw new Error('boom') } } })
  await chooseFile('dates.xlsx')
  await click(byText('預覽'))
  await click(byText('確認套用'))
  assert.equal(applies, 1)
  assert.match(document.querySelector('[role=alert]').textContent, /整批都沒有寫入/)
  await React.act(async () => { await new Promise(resolve => setImmediate(resolve)) })
  assert.equal(applies, 1)
  await click(byText('確認套用'))
  assert.equal(applies, 2)
})

test('訂課月報：按查詢才送一次請求，顯示各月數量與合計；失敗不自動重抓', async t => {
  const fetches = []
  let fail = true
  await mount(t, 'pages/OrderMonthlyReportPage.tsx', { '../api/orderDates': { ...helpers,
    fetchOrderReport: async params => {
      fetches.push(params)
      if (fail) throw new Error('boom')
      return { start: params.start, end: params.end, granularity: 'month', totals: { orders: 3, participants: 4, amount: 20000 },
        rows: [{ period: '2026-03-01', label: '2026-03', orders: 2, participants: 3, amount: 15000 }, { period: '2026-04-01', label: '2026-04', orders: 0, participants: 0, amount: 0 }] }
    },
    downloadOrderReport: async () => new Blob(['x']) } })
  assert.equal(fetches.length, 0, '進頁面不自動查詢')
  await click(byText('查詢'))
  assert.equal(fetches.length, 1)
  assert.match(document.querySelector('[role=alert]').textContent, /報表載入失敗/)
  await React.act(async () => { await new Promise(resolve => setImmediate(resolve)) })
  assert.equal(fetches.length, 1, '失敗後不自動重試')
  fail = false
  await click(byText('查詢'))
  assert.equal(fetches.length, 2)
  const march = document.querySelector('tr[data-period="2026-03"]')
  assert.deepEqual([...march.querySelectorAll('td')].map(td => td.textContent.replace(/[^\d]/g, '')), ['2', '3', '15000'])
  assert.match(document.querySelector('tfoot').textContent, /合計.*3.*4/)
  assert.equal(fetches[1].granularity, 'month')
})

test('訂單詳情顯示原始訂購日期（有值才顯示）、匯出表單有 Excel 按鈕、導覽入口在匯入旁', () => {
  const orders = readFileSync(join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
  assert.match(orders, /order\.original_ordered_at && .*原始訂購日期：/s)
  const form = readFileSync(join(__dirname, '../src/admin/components/OrderExportForm.tsx'), 'utf8')
  assert.match(form, /匯出訂單 Excel/)
  const nav = readFileSync(join(__dirname, '../src/admin/consoleNavigation.ts'), 'utf8')
  const paths = [...nav.matchAll(/path: '(orders\/[a-z-]+)'/g)].map(match => match[1])
  assert.equal(paths.indexOf('orders/date-backfill'), paths.indexOf('orders/import') + 1)
  assert.match(nav, /path: 'orders\/date-backfill', label: '補原始訂購日期', access: '@order-import'/)
  assert.match(nav, /path: 'orders\/monthly-report', label: '訂課月報', access: 'order_export'/)
  const routes = readFileSync(join(__dirname, '../src/admin/AdminRoutes.tsx'), 'utf8')
  assert.match(routes, /'orders\/date-backfill': <OrderDateBackfillPage \/>/)
  assert.match(routes, /'orders\/monthly-report': <OrderMonthlyReportPage \/>/)
})
