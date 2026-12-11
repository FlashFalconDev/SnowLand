const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

const admin = path.resolve(__dirname, '../src/admin')
const read = file => fs.readFileSync(path.join(admin, file), 'utf8')
const load = (file, overrides = {}) => {
  const context = vm.createContext({ React, URLSearchParams, exports: {}, ...overrides })
  vm.runInContext(ts.transpileModule(read(file), {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText, context)
  return context.exports
}

async function main() {
  const { readOrderListFilters, updateOrderListFilters, unassignedOrdersUrl } = load('orderListFilters.ts')
  const expected = { date_basis: 'lesson', start: '2026-12-01', end: '2026-12-31', unassigned_coach: '1' }
  const link = unassignedOrdersUrl('/snowland/console/orders', expected.start, expected.end)
  const entry = new URL(link, 'https://example.test')
  assert.equal(entry.pathname, '/snowland/console/orders')
  assert.deepEqual(Object.fromEntries(entry.searchParams), expected)
  const filters = readOrderListFilters(entry.searchParams)
  assert.equal(JSON.stringify(filters), JSON.stringify(expected))
  const original = new URLSearchParams(entry.searchParams)
  original.set('search', 'QA-42')
  const changed = updateOrderListFilters(original, { date_basis: 'created', start: '', end: '' })
  assert.deepEqual(Object.fromEntries(changed), { date_basis: 'created', unassigned_coach: '1', search: 'QA-42' })
  assert.equal(original.get('start'), expected.start)

  const requests = []
  const { fetchOrdersPaged, fetchCampusManagerOrdersPaged } = load('api/orders.ts', { require: () => ({
    default: { get: async (url, options) => {
      requests.push({ url, ...options })
      return { data: { list: [] } }
    } },
  }) })
  await fetchOrdersPaged(filters)
  await fetchCampusManagerOrdersPaged(filters)
  for (const request of requests) {
    assert.equal(request.url, '/orders/')
    for (const [key, value] of Object.entries(expected)) assert.equal(request.params[key], value)
  }
  await fetchOrdersPaged({ workflow: 'payments', search: '07891' })
  assert.equal(requests.at(-1).params.search, '07891')
  assert.equal(requests.at(-1).params.workflow, 'payments')

  const Filter = load('components/OrderDateFilters.tsx').default
  const html = renderToStaticMarkup(React.createElement(Filter, { filters, onChange() {} }))
  assert.match(html, /value="lesson" selected="">上課日期/)
  assert.match(html, /type="date" value="2026-12-01"/)
  assert.match(html, /type="date" value="2026-12-31"/)
  assert.match(html, /type="checkbox" checked=""\/>只看未指派教練/)
  assert.match(read('pages/SchedulingPage.tsx'), /<Link to=\{unassignedOrdersUrl\(ordersUrl, rangeStart, rangeEnd\)\}/)
  assert.equal((read('pages/OrdersPage.tsx').match(/readOrderListFilters\(searchParams\)/g) || []).length, 2)
  assert.match(read('pages/OrdersPage.tsx'), /placeholder="單號、原匯入單號、聯絡人／訂課人／學員、Email、電話、匯款後五碼"/)
  assert.match(read('pages/OrdersPage.tsx'), /placeholder="搜尋訂單編號或學員暱稱"/)
}

main().catch(error => { console.error(error); process.exitCode = 1 })
