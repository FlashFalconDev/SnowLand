// LINE 2026-12-11 20:55: staff "prepare courses" can add a course to the same
// group, the coach picker sends campus and language, and a failed designated
// order shows why the coach cannot be scheduled.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const vm = require('node:vm')

const root = path.resolve(__dirname, '..')
const req = Module.createRequire(path.join(root, 'package.json'))
const React = req('react')
const ts = req('typescript')
const { renderToStaticMarkup } = req('react-dom/server')
const compilerOptions = { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS }
const read = name => fs.readFileSync(path.join(root, 'src', name), 'utf8')

function find(tree, predicate, found = []) {
  if (React.isValidElement(tree)) {
    if (predicate(tree)) found.push(tree)
    find(tree.props.children, predicate, found)
  } else if (Array.isArray(tree)) {
    tree.forEach(child => find(child, predicate, found))
  }
  return found
}
const text = node => typeof node === 'string' || typeof node === 'number' ? String(node)
  : Array.isArray(node) ? node.map(text).join('') : React.isValidElement(node) ? text(node.props.children) : ''

// 1. Staff prepare screen: each group offers "新增同組其他課程".
const source = read('pages/BookingFlowPage.tsx')
const ast = ts.createSourceFile('BookingFlowPage.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
let staffSection
ast.forEachChild(function walk(node) {
  if (ts.isConditionalExpression(node) && node.condition.getText(ast) === 'currentStep === 3 && staffPrepareMode') staffSection = node.whenTrue
  ts.forEachChild(node, walk)
})
assert.ok(staffSection, 'staff prepare step 3 section exists')
const added = []
const cart = [
  { id: 'g2', resortName: '星野 Tomamu', peopleCount: 2, totalPrice: 1000, courses: [{ courseTemplateId: 1, courseTemplateName: '半天課', date: '2027-02-05', timeSlotStart: '09:00', timeSlotEnd: '12:00' }] },
  { id: 'g1', resortName: '星野 Tomamu', peopleCount: 1, totalPrice: 500, courses: [{ courseTemplateId: 1, courseTemplateName: '半天課', date: '2027-02-05', timeSlotStart: '09:00', timeSlotEnd: '12:00' }] },
  { id: 'shared', resortName: '星野 Tomamu', peopleCount: 1, totalPrice: 500, courses: [{ courseTemplateId: 2, courseTemplateName: '湊班', date: '2027-02-06', timeSlotStart: '09:00', timeSlotEnd: '12:00', sharedClassEnabled: true }] },
]
const ctx = vm.createContext({
  React, exports: {}, cart, staffEditKey: null, staffReturnUrl: '/console',
  t: (s, vars) => s.replace(/\{(\w+)\}/g, (_, key) => vars?.[key]),
  siteText: undefined, formatCurrency: v => `NT$${v}`, Plus: () => null,
  handleEditCartGroup() {}, handleAddCartGroup() {}, handleAddCourseToGroup: id => added.push(id),
})
vm.runInContext(ts.transpileModule(read('utils/staffLinkCourseName.ts'), { compilerOptions }).outputText, ctx)
ctx.staffLinkCourseName = ctx.exports.staffLinkCourseName
vm.runInContext(ts.transpileModule(`exports.render=()=>(${staffSection.getText(ast)})`, { compilerOptions }).outputText, ctx)
const tree = ctx.exports.render()
const html = renderToStaticMarkup(tree)
assert.ok(html.includes('同一組請按「新增同組其他課程」，會以同一位教練排課；「增加新組別課程」會獨立排課。'), 'same hint as the customer cart')
assert.ok(html.includes('共 3 組預約、3 堂課'))
const addButtons = find(tree, el => el.type === 'button' && text(el.props.children).includes('新增同組其他課程'))
assert.equal(addButtons.length, 2, 'one button per group; shared classes stay single-lesson')
addButtons.forEach(button => button.props.onClick())
assert.deepEqual(added, ['g2', 'g1'], 'calls the existing handleAddCourseToGroup with the group id')
assert.ok(addButtons.every(button => button.props.className.includes('min-h-11')))
assert.ok(find(tree, el => el.type === 'button' && text(el.props.children).includes('增加新組別課程')).length === 1)

// 2. Coach picker asks the server with campus and language.
const fetchCall = source.slice(source.indexOf('fetchCoaches({'), source.indexOf('}).then((data) =>', source.indexOf('fetchCoaches({')))
assert.ok(fetchCall.includes('campus_id: selectedCampusId'), 'coach list is filtered by campus on the server')
assert.ok(fetchCall.includes('language: selectedLanguage'), 'coach list is filtered by language on the server')
assert.ok(read('api/booking.ts').includes('campus_id?: number | string'))

// 3. Failed designated order shows the computed reason, once, without polling.
const checkSource = read('admin/components/DesignatedCoachCheck.tsx')
assert.ok(!/setInterval|refetchInterval|setTimeout/.test(checkSource), 'no polling or automatic reload')
const mod = { exports: {} }
vm.runInContext(ts.transpileModule(checkSource, { compilerOptions }).outputText, vm.createContext({ React, exports: mod.exports, require: () => ({}) }))
const Check = mod.exports.default
const failed = renderToStaticMarkup(React.createElement(Check, { check: {
  status: 'ok', coach_name: 'Elma', reason_codes: ['campus_mismatch'],
  reason_details: [{ code: 'campus_mismatch', message: '2026-12-13 09:00–15:00：教練未加入此校區。請改選此校區的教練。' }],
} }))
assert.ok(failed.includes('客人指定的 Elma 排不上，原因：'))
assert.ok(failed.includes('教練未加入此校區'))
const ok = renderToStaticMarkup(React.createElement(Check, { check: { status: 'ok', coach_name: 'Elma', reason_details: [] } }))
assert.ok(ok.includes('目前符合教練資格與時段條件'))
const error = renderToStaticMarkup(React.createElement(Check, { check: { status: 'error' } }))
assert.ok(error.includes('重新開啟訂單'))
const orders = read('admin/pages/OrdersPage.tsx')
assert.ok(orders.includes('{r.designated_coach_check && <DesignatedCoachCheck check={r.designated_coach_check} />}'))

console.log('PASS staff prepare screen adds courses to the same group; coach picker sends campus/language; failed designated order shows the reason')
