const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

// 假資料：假姓名、假單號。
const order = (id, extra = {}) => ({
  id, display_number: `20261201-${String(id).padStart(4, '0')}`, order_number: `SL-20261201-${String(id).padStart(6, '0')}`,
  campus: '測試校區', contact_name: '王小明', source_numbers: ['A-001'], dates: ['2027-01-10'], cancelled_dates: [],
  status: 'active', status_label: '有效', archived: false, ...extra,
})
const labels = {
  confirmed: '確定', key_mismatch: '單號對到、內容不同', likely_created: '可能已建立（姓名＋日期）', needs_review: '需人工確認',
  name_only: '只有姓名', missing: '未建立', archived_only: '只在封存單', invalid: '無法判讀',
}
const grades = { confirmed: 1, key_mismatch: 0, likely_created: 0, needs_review: 1, name_only: 0, missing: 1, archived_only: 0, invalid: 0 }
const result = {
  summary: { rows: 4, orders: 3, grades, system_only: 1 },
  grade_labels: labels,
  results: [
    { grade: 'confirmed', grade_label: '確定', row_number: 2, row_numbers: [2, 3], source_number: 'A-001', name: '王小明',
      dates: ['2027-01-10', '2027-01-11'], flags: ['cancelled'], note: '', orders: [order(9)] },
    { grade: 'needs_review', grade_label: '需人工確認', row_number: 4, row_numbers: [4], source_number: '', name: '陳 "大" 文',
      dates: ['2027-01-12'], flags: [], note: '有 2 張同名單都有這些日期的課，請人工確認是哪一張。', orders: [order(10), order(11)] },
    { grade: 'missing', grade_label: '未建立', row_number: 5, row_numbers: [5], source_number: '=HYPERLINK("x")', name: '林測試',
      dates: [], flags: [], note: '舊單號在系統裡找不到。', orders: [] },
  ],
  system_only: [order(12, { source_numbers: ['B-9'], contact_name: '張假名' })],
  system_only_truncated: false,
  date_range: ['2027-01-10', '2027-01-12'],
  columns: ['第 1 欄「訂單編號」', '第 2 欄「訂購人」', '第 3 欄「上課日期」'],
  used_columns: { key: 0, name: 1, date: 2 },
  header_row: 1,
}

let calls = []
let failNext = false
const fakeApi = {
  async reconcileOrders(input, options) {
    calls.push([input, options])
    if (failNext) {
      failNext = false
      throw { response: { status: 400, data: { detail: '找不到表頭。', columns: ['第 1 欄', '第 2 欄'] } } }
    }
    return result
  },
}
let states = []
let cursor = 0
function load(useRealReact) {
  const context = vm.createContext({
    React, exports: {}, Intl, JSON,
    URL: { createObjectURL: () => 'blob:test', revokeObjectURL() {} },
    Blob: class { constructor(parts) { this.parts = parts } },
    setTimeout: callback => callback(),
    document: { createElement: () => ({ click() {} }) },
    require(name) {
      if (name === 'react') return useRealReact ? React : {
        useState(initial) {
          const index = cursor++
          if (!(index in states)) states[index] = initial
          return [states[index], value => { states[index] = value }]
        },
      }
      if (name === 'react-router-dom') return { Link: ({ to, ...props }) => React.createElement('a', { href: to, ...props }) }
      if (name === 'lucide-react') return { Download: () => null, Search: () => null }
      if (name === '../api/orderImport') return fakeApi
      throw new Error(name)
    },
  })
  const source = fs.readFileSync(path.join(__dirname, '..', 'src/admin/components/OrderReconcileCard.tsx'), 'utf8')
  vm.runInContext(ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText, context)
  return context.exports
}

function nodes(element, predicate) {
  if (Array.isArray(element)) return element.flatMap(node => nodes(node, predicate))
  if (!React.isValidElement(element)) return []
  return [...(predicate(element) ? [element] : []), ...nodes(element.props.children, predicate)]
}
const text = element => nodes(element, () => true).map(node => typeof node.props.children === 'string' ? node.props.children : '')

async function verify() {
  const real = load(true)

  // CSV：BOM、表頭、每個候選單一行、公式字元與引號跳脫、系統有檔案沒有。
  const csv = real.reconcileCsv(result)
  assert.ok(csv.startsWith('﻿分級,檔案列號,檔案舊單號,檔案姓名,檔案日期,系統單號,系統訂單編號,校區,系統課程日期,狀態,說明\r\n'))
  const lines = csv.slice(1).trim().split('\r\n')
  assert.equal(lines.length, 1 + 1 + 2 + 1 + 1)
  assert.equal(lines[1], '確定,2、3,A-001,王小明,2027-01-10、2027-01-11,20261201-0009,SL-20261201-000009,測試校區,2027-01-10,有效,')
  assert.match(lines[2], /^需人工確認,4,,"陳 ""大"" 文",.*20261201-0010/)
  assert.match(lines[3], /20261201-0011/)
  assert.match(lines[4], /^未建立,5,"'=HYPERLINK\(""x""\)",林測試,,,,,,,舊單號在系統裡找不到。$/)
  assert.match(lines[5], /^系統有、檔案沒有,,B-9,張假名,,20261201-0012,/)

  // 結果表：每級筆數、系統單號連結、已取消標記、系統有檔案沒有。
  const html = renderToStaticMarkup(React.createElement(real.ReconcileResults, { result, clientCode: 'test-school' }))
  assert.match(html, /檔案共 4 列、3 筆訂單；未建立 1 筆、需人工確認 1 筆。/)
  assert.match(html, /未建立 1<\/button>/)
  assert.match(html, /需人工確認 1<\/button>/)
  assert.match(html, /確定 1<\/button>/)
  assert.doesNotMatch(html, /只有姓名 0/)
  assert.match(html, /href="\/test-school\/console\/orders\/edit\?order_id=9"/)
  assert.match(html, /20261201-0009（SL-20261201-000009）/)
  assert.match(html, /href="\/test-school\/console\/orders\/edit\?order_id=11"/)
  assert.match(html, /已建立（已取消）/)
  assert.match(html, /系統有、檔案沒有：1 張（2027-01-10 至 2027-01-12 有課的匯入單）/)
  assert.match(html, /下載 CSV/)

  // 卡片：說明、貼上送出、失敗只顯示錯誤與手動重新檢查（不自動重試）。
  const mocked = load(false)
  const card = () => { cursor = 0; return mocked.default({ clientCode: 'test-school' }) }
  let tree = card()
  const intro = renderToStaticMarkup(tree)
  assert.match(intro, /對單：檢查哪些訂單還沒建立/)
  assert.match(intro, /不會改任何資料/)
  nodes(tree, node => node.type === 'button' && node.props.children === '貼上文字')[0].props.onClick()
  tree = card()
  const submit = () => nodes(card(), node => node.type === 'button' && node.props.type === 'submit')[0]
  assert.equal(submit().props.disabled, true)
  nodes(tree, node => node.type === 'textarea')[0].props.onChange({ target: { value: '甲\t乙\nA-1\t王小明' } })
  assert.equal(submit().props.disabled, false)
  failNext = true
  nodes(card(), node => node.type === 'form')[0].props.onSubmit({ preventDefault() {} })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(calls.length, 1)
  assert.equal(JSON.stringify(calls[0][0]), JSON.stringify({ text: '甲\t乙\nA-1\t王小明' }))
  tree = card()
  const alert = nodes(tree, node => node.props.role === 'alert')[0]
  assert.match(renderToStaticMarkup(alert), /找不到表頭。/)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(calls.length, 1, '失敗後不可自動重試')
  // 錯誤回傳的欄位讓使用者手動指定。
  const selects = nodes(tree, node => node.type === 'select')
  assert.equal(selects.length, 3)
  selects[0].props.onChange({ target: { value: '0' } })
  nodes(card(), node => node.type === 'select')[1].props.onChange({ target: { value: '1' } })
  const retry = nodes(card(), node => node.type === 'button' && node.props.children === '重新檢查')[0]
  retry.props.onClick()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(calls.length, 2)
  assert.equal(JSON.stringify(calls[1][1]), JSON.stringify({ columns: { key: 0, name: 1, date: null }, year: null }))
  tree = card()
  assert.equal(nodes(tree, node => node.props.role === 'alert').length, 0)
  assert.ok(nodes(tree, node => node.type === mocked.ReconcileResults).length === 1)
  assert.ok(text(tree).includes('用目前設定重新檢查') || renderToStaticMarkup(nodes(tree, node => node.type === 'form')[0]).includes('用目前設定重新檢查'))
  // 改貼上內容：清掉舊結果與手動指定的欄位，下次檢查重新自動判斷欄位。
  nodes(tree, node => node.type === 'textarea')[0].props.onChange({ target: { value: '訂單編號\nB-2' } })
  tree = card()
  assert.equal(nodes(tree, node => node.type === mocked.ReconcileResults).length, 0)
  assert.equal(nodes(tree, node => node.type === 'select').length, 0)
  nodes(tree, node => node.type === 'form')[0].props.onSubmit({ preventDefault() {} })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(calls.length, 3)
  assert.equal(JSON.stringify(calls[2][1]), JSON.stringify({ columns: null, year: null }))
}

verify().then(() => console.log('order reconcile tests passed')).catch(error => {
  console.error(error)
  process.exitCode = 1
})
