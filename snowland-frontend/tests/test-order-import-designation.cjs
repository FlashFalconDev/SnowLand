const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const source = fs.readFileSync(path.resolve(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
const ast = ts.createSourceFile('OrdersPage.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
const drawer = ast.statements.find((node) => ts.isFunctionDeclaration(node) && node.name?.text === 'OrderDetailDrawer')
const bindings = new Map()
let panel
let recovery
function visit(node) {
  if (ts.isVariableDeclaration(node)) bindings.set(node.name.getText(ast), node.initializer)
  if (ts.isJsxExpression(node) && node.expression?.getText(ast).startsWith('importDesignation &&')) {
    panel = node.expression
  }
  if (ts.isJsxExpression(node) && node.expression?.getText(ast).startsWith('isSchedulingFailed &&')) {
    recovery = node.expression
  }
  ts.forEachChild(node, visit)
}
visit(drawer)
assert.ok(panel && recovery)

const calls = []
const context = vm.createContext({
  React, exports: {}, order: { id: 11 }, allCampuses: false, useMutation: (options) => options,
  restoreOrderDesignatedCoach: (...args) => calls.push([...args]),
  formatTime: (time) => time.slice(0, 5), getOrderResponseMessage: (error) => error.message,
})
const component = `
  exports.assignment = ${bindings.get('restoreDesignatedCoach').getText(ast)}
  exports.render = ({ r, canEdit, editing, restoreDesignatedCoach, isSchedulingFailed }, showRecovery = false) => {
    const importDesignation = ${bindings.get('importDesignation').getText(ast)}
    const substitution = ${bindings.get('substitution').getText(ast)}
    const originalCoachId = ${bindings.get('originalCoachId').getText(ast)}
    return showRecovery ? (${recovery.getText(ast)}) : (${panel.getText(ast)})
  }
`
vm.runInContext(ts.transpileModule(component, { compilerOptions: { jsx: ts.JsxEmit.React } }).outputText, context)

const r = {
  id: 21,
  bookings: [{ id: 31, date: '2027-01-01', start_time: '09:00:00', end_time: '12:00:00' }],
  import_designation: { coach_id: 41, coach_name: '測試指定教練', reasons: { 31: '教練時段重疊' } },
  can_restore_designated_coach: true,
}
const state = {
  r, canEdit: true, editing: false, isSchedulingFailed: true,
  restoreDesignatedCoach: { mutate: context.exports.assignment.mutationFn },
}
const panelElement = context.exports.render(state)
const markup = renderToStaticMarkup(panelElement)
assert.match(markup, /原指定教練.*測試指定教練/)
assert.match(markup, /2027-01-01 09:00–12:00.*匯入時原因：教練時段重疊/)
const rescheduled = { ...r, bookings: [{ ...r.bookings[0], date: '2027-01-02' }] }
assert.match(renderToStaticMarkup(context.exports.render({ ...state, r: rescheduled })),
  /2027-01-02 09:00–12:00.*匯入時原因：教練時段重疊/)
assert.match(markup, /修改課程／人數與差額/)
const getButton = (state) => React.Children.toArray(context.exports.render(state, true).props.children)
  .find((child) => child.type === 'button')
const button = getButton(state)
button.props.onClick()
const online = { ...r, import_designation: undefined, preferred_coach_id: 42 }
getButton({ ...state, r: online }).props.onClick()
const declinedSubstitution = { ...online, split_coach_substitution: {
  is_substitute: true, original_designated_coach_id: 41,
} }
getButton({ ...state, r: declinedSubstitution }).props.onClick()
assert.deepEqual(calls, [[11, 21, 41, false], [11, 21, 42, false], [11, 21, 41, false]])
assert.equal(context.exports.assignment.retry, false)

for (const overrides of [
  { canEdit: false },
  { editing: true },
  { r: { ...r, import_designation: { ...r.import_designation, coach_id: null } } },
  { r: { ...online, can_restore_designated_coach: false } },
]) {
  assert.doesNotMatch(renderToStaticMarkup(context.exports.render({ ...state, ...overrides }, true)), /<button/)
}
assert.equal(renderToStaticMarkup(context.exports.render({ ...state, r: { ...r, import_designation: undefined } })), '')
assert.match(renderToStaticMarkup(context.exports.render({
  ...state, restoreDesignatedCoach: { isPending: true },
}, true)), /<button[^>]*disabled/)
assert.match(renderToStaticMarkup(context.exports.render({
  ...state, restoreDesignatedCoach: { isError: true, variables: { reservationId: r.id }, error: { message: '仍有撞期' } },
}, true)), /role="alert"[^>]*>仍有撞期/)
