const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { JSDOM } = require('jsdom')
const ts = require('typescript')

const dom = new JSDOM('<div id="app"></div>')
global.window = dom.window
global.document = dom.window.document
global.IS_REACT_ACT_ENVIRONMENT = true
const { act, createElement } = require('react')
const { createRoot } = require('react-dom/client')

function load(file, mocks = {}) {
  const source = readFileSync(join(__dirname, '../src/admin', file), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    fileName: file,
    compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS },
  })
  const exports = {}
  new Function('exports', 'require', outputText)(exports, name => mocks[name] ?? require(name))
  return exports
}

async function main() {
  let report = { isFetching: true }
  let user = { role: 'hq_admin', is_manager: true, can_view_all_campuses: true, permissions: ['scheduling', 'analytics'] }
  const { default: Panel } = load('components/CoachWorkloadPanel.tsx', {
    'react-router-dom': { useOutletContext: () => user },
    '@tanstack/react-query': { useQuery: () => report },
    '@/utils/payrollDates': { payrollMonthRange: () => ({ first: '2027-01-01', last: '2027-01-31' }) },
    '@/utils/learningProgress': {},
    '../api/schedule': {},
    '../permissions': load('permissions.ts'),
  })
  const root = createRoot(document.querySelector('#app'))
  const render = () => act(async () => root.render(createElement(Panel)))
  const exportForm = () => document.querySelector('section[aria-labelledby="resort-daily-title"]')

  try {
    await render()
    const form = exportForm()
    assert.ok(form, 'An authorized export must be available while the first summary loads')
    const from = form.querySelector('input[type="date"]')
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set
      setter.call(from, '2027-01-03')
      from.dispatchEvent(new window.Event('input', { bubbles: true }))
    })

    report = { isFetching: false, data: { resorts: [{ id: 99, display_name: 'QA 雪場' }], coaches: [] } }
    await render()
    assert.equal(form.querySelector('option[value="99"]').textContent, 'QA 雪場')
    for (const state of [{ isFetching: true }, { isError: true }]) {
      report = state
      await render()
      assert.equal(exportForm(), form)
      assert.equal(from.value, '2027-01-03')
      assert.ok(form.querySelector('option[value="99"]'))
    }

    user = { ...user, can_view_all_campuses: false }
    await render()
    assert.equal(exportForm(), null)
    user = { ...user, can_view_all_campuses: true, permissions: ['scheduling'] }
    await render()
    assert.equal(exportForm(), null)
    user = { is_superuser: true }
    await render()
    assert.ok(exportForm())
  } finally {
    await act(async () => root.unmount())
    dom.window.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
