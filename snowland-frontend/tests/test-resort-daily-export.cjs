const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const file = 'CoachWorkloadPanel.tsx'
const source = fs.readFileSync(path.join(__dirname, '../src/admin/components', file), 'utf8')
const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
const wanted = new Set(['inputClass', 'exportErrorText', 'ResortDailyExport'])
const picked = ast.statements.filter(node => {
  if (ts.isFunctionDeclaration(node)) return wanted.has(node.name?.text)
  if (ts.isVariableStatement(node)) return node.declarationList.declarations.some(item => wanted.has(item.name.getText(ast)))
  return false
}).map(node => node.getText(ast).replace(/^export /, ''))
assert.equal(picked.length, wanted.size)
const { outputText } = ts.transpileModule(`${picked.join('\n')}\nexports.ResortDailyExport = ResortDailyExport`, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
})

// Minimal hook harness: state persists across renders by call order.
let states = []
let index = 0
const calls = []
const downloads = []
let failWith = null
const context = {
  React, exports: {}, JSON, Object, Date, Blob,
  useState: initial => {
    const slot = index++
    if (!(slot in states)) states[slot] = initial
    return [states[slot], value => { states[slot] = value }]
  },
  exportResortDaily: async (query, format) => {
    calls.push({ query: { ...query }, format })
    if (failWith) throw failWith
    return new Blob(['x'])
  },
  URL: { createObjectURL: () => 'blob:qa-only', revokeObjectURL: () => {} },
  setTimeout: fn => fn(),
  document: { createElement: () => ({ click() { downloads.push(this.download) } }) },
}
vm.runInNewContext(outputText, context)
const { ResortDailyExport } = context.exports
const props = { resorts: [{ id: 3, display_name: 'QA 雪場' }], initial: { start: '2026-12-01', end: '2026-12-31' } }
const render = () => { index = 0; return ResortDailyExport(props) }
const find = (tree, predicate) => {
  if (!tree || typeof tree !== 'object') return undefined
  if (Array.isArray(tree)) { for (const child of tree) { const found = find(child, predicate); if (found) return found } return undefined }
  if (predicate(tree)) return tree
  return find(tree.props?.children, predicate)
}
const flush = () => new Promise(resolve => setImmediate(resolve))
const button = (tree, label) => find(tree, node => node.type === 'button' && node.props.children === label)

async function main() {
  const html = renderToStaticMarkup(render())
  for (const text of ['只計已排教練的課；待確認付款算未付款', '匯出每日雪場堂數／人數', '含未付款已排課', '匯出 CSV', '匯出 Excel', 'QA 雪場']) assert.ok(html.includes(text), text)

  // Default (paid only) file name matches the server's -paid suffix.
  button(render(), '匯出 CSV').props.onClick()
  await flush()
  assert.deepEqual(downloads.splice(0), ['SnowLand-resort-daily-2026-12-01-2026-12-31-paid.csv'])
  calls.splice(0)

  // Toggle include_unpaid and resort, then one click = one request.
  let tree = render()
  find(tree, node => node.type === 'input' && node.props.type === 'checkbox').props.onChange({ target: { checked: true } })
  tree = render()
  find(tree, node => node.type === 'select').props.onChange({ target: { value: '3' } })
  tree = render()
  button(tree, '匯出 CSV').props.onClick()
  await flush()
  assert.equal(calls.length, 1)
  assert.deepEqual(calls[0], {
    query: { start: '2026-12-01', end: '2026-12-31', resort_id: '3', include_unpaid: true }, format: 'csv',
  })
  assert.deepEqual(downloads, ['SnowLand-resort-daily-2026-12-01-2026-12-31-with-unpaid.csv'])
  button(render(), '匯出 Excel').props.onClick()
  await flush()
  assert.equal(calls.length, 2)
  assert.equal(calls[1].format, 'xlsx')

  // Server error: show text only, no second request.
  failWith = { response: { data: new Blob([JSON.stringify({ resort_id: ['請選擇目前校區可查看的雪場'] })]) } }
  button(render(), '匯出 CSV').props.onClick()
  await flush()
  assert.equal(calls.length, 3)
  assert.match(renderToStaticMarkup(render()), /role="alert"[^>]*>匯出失敗：請選擇目前校區可查看的雪場</)
  failWith = new Error('network')
  button(render(), '匯出 CSV').props.onClick()
  await flush()
  assert.equal(calls.length, 4)
  assert.match(renderToStaticMarkup(render()), /匯出失敗，請確認日期範圍與權限後再按一次。/)

  // Invalid range: no request.
  find(render(), node => node.type === 'input' && node.props.type === 'date' && node.props.value === '2026-12-31')
    .props.onChange({ target: { value: '2026-11-01' } })
  button(render(), '匯出 CSV').props.onClick()
  await flush()
  assert.equal(calls.length, 4)
  assert.match(renderToStaticMarkup(render()), /結束日須在開始日之後或同一天/)

  const panel = source.slice(source.indexOf('export function ResortDailyExport'), source.indexOf('export default function CoachWorkloadPanel'))
  assert.doesNotMatch(panel, /setInterval|refetchInterval|retry|useQuery/)
  console.log('PASS resort daily export: one request per click, include-unpaid flag, error text only, date validation')
}
main().catch(error => { console.error(error); process.exitCode = 1 })
