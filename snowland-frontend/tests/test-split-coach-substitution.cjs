const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { renderToStaticMarkup } = require('react-dom/server')

const source = fs.readFileSync(path.join(__dirname, '../src/admin/components/SplitCoachSubstitution.tsx'), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React } }).outputText
const state = []
let index = 0
const context = vm.createContext({ React, exports: {}, require: () => ({
  useState(value) {
    const position = index++
    if (!(position in state)) state[position] = value
    return [state[position], next => { state[position] = next }]
  },
}) })
vm.runInContext(compiled, context)

const reservation = {
  preferred_coach_id: 1, preferred_coach: '測試原教練',
  split_coach_substitution: { allowed: true },
  available_coaches: [{ id: 2, name: '測試代班教練', requires_confirmation: true }],
  bookings: [{ id: 9, date: '2027-02-02', start_time: '09:00:00', end_time: '13:00:00' }],
}
const calls = []
function render(overrides) {
  index = 0
  return context.exports.default({ reservation, busy: false, hasOtherEdits: false,
    onConfirm: (...args) => calls.push(args), ...overrides })
}
function find(node, tag) {
  if (!node || typeof node !== 'object') return null
  if (node.type === tag) return node
  for (const child of React.Children.toArray(node.props.children)) {
    const result = find(child, tag)
    if (result) return result
  }
  return null
}

assert.equal(render({ reservation: { ...reservation, split_coach_substitution: undefined } }), null)
const initial = render()
const html = renderToStaticMarkup(initial)
assert.match(html, /測試原教練/)
assert.match(html, /2027-02-02.*09:00–13:00/)
assert.match(html, /客人費用不變/)
const withoutCandidates = { ...reservation, available_coaches: [] }
assert.doesNotMatch(renderToStaticMarkup(render({ reservation: withoutCandidates })), /同一天的兩組要先併回/)
const sameDay = { ...withoutCandidates, split_coach_substitution: { allowed: true, same_day_split: true } }
assert.match(renderToStaticMarkup(render({ reservation: sameDay })), /同一天的兩組要先併回，再改派/)
find(initial, 'select').props.onChange({ target: { value: '2' } })
assert.equal(find(render(), 'button').props.disabled, true)
assert.match(renderToStaticMarkup(render()), /代班教練接受後才完成排課/)
find(render(), 'textarea').props.onChange({ target: { value: '  原教練停收  ' } })
assert.equal(find(render({ hasOtherEdits: true }), 'button').props.disabled, true)
assert.equal(find(render(), 'button').props.disabled, false)
find(render(), 'button').props.onClick()
assert.deepEqual(calls, [[2, 1, '原教練停收']])
console.log('PASS split-order substitution shows the original assignment, dates, fixed price and confirmation requirement')
