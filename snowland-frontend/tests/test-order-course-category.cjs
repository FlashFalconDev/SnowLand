const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const filename = 'OrdersPage.tsx'
const source = fs.readFileSync(path.join(__dirname, '../src/admin/pages', filename), 'utf8')
const ast = ts.createSourceFile(filename, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
const component = name => ast.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === name)
function find(node, predicate) {
  return predicate(node) ? node : ts.forEachChild(node, child => find(child, predicate))
}

const drawerFields = find(component('OrderDetailDrawer'), node => ts.isJsxSelfClosingElement(node)
  && node.tagName.getText(ast) === 'OrderCourseCategory')
assert.ok(drawerFields)

const categories = ['單板', '雙板', '雪地攝影', '未設定']
const reservations = categories.map((name, index) => ({
  id: index + 1, course_type: `測試課程 ${index + 1}`,
  course_category_name: index === 3 ? null : name,
  course_category_id: index === 3 ? null : index + 1,
}))
const sessions = reservations.map(row => ({
  ...row, date: '2026-11-30', start_time: '09:00:00', end_time: '11:00:00',
  number_of_people: 2, ability_level: '', age_ranges: [],
}))
const order = { id: 1, sn: 'QA-0001', course_dates: ['2026-11-30'], sessions }
const context = vm.createContext({
  React, PAGE_SIZE: 10,
  useSearchParams: () => [new URLSearchParams()],
  useState: initial => [initial === null ? order.id : typeof initial === 'function' ? initial() : initial, () => {}],
  useEffect: () => {},
  readOrderListFilters: () => ({}), OrderDateFilters: () => null,
  useQuery: () => ({ data: { list: [order], total_pages: 1 } }),
  CapacityConflictBanner: () => null, formatAbilityLevel: () => '未填',
})
vm.runInContext(ts.transpileModule(`
  ${component('OrderCourseCategory').getText(ast)}
  ${component('CampusManagerOrdersPage').getText(ast)}
  function DrawerCategory({ r }) { return ${drawerFields.getText(ast)} }
`, { compilerOptions: { jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 } }).outputText, context)

const values = html => [...html.matchAll(/>課程大類<\/span><span[^>]*>([^<]*)<\/span>/g)].map(match => match[1])
const drawerHtml = renderToStaticMarkup(React.createElement(React.Fragment, null,
  ...reservations.map(r => React.createElement(context.DrawerCategory, { r, key: r.id })),
))
assert.deepEqual(values(drawerHtml), categories)
for (const isPrincipal of [false, true]) {
  const campusHtml = renderToStaticMarkup(React.createElement(context.CampusManagerOrdersPage, { isPrincipal }))
  assert.deepEqual(values(campusHtml), categories)
  assert.match(campusHtml, /測試課程 1.*?課程大類.*?單板.*?測試課程 2.*?課程大類.*?雙板/)
}
console.log('PASS reservation and campus order detail course categories, including mixed, photo, and missing categories')
