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
function find(node, tag, name) {
  if (!node || typeof node !== 'object') return null
  if (node.type === tag && (!name || node.props.name === name)) return node
  for (const child of React.Children.toArray(node.props.children)) {
    const result = find(child, tag, name)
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
const afternoon = { ...reservation, id: 12,
  bookings: [{ id: 10, date: '2027-02-02', start_time: '14:00:00', end_time: '18:00:00' }] }
const sameDay = renderToStaticMarkup(render({ reservations: [reservation, afternoon] }))
assert.match(sameDay, /同日 2 組一起改派/)
assert.match(sameDay, /14:00–18:00/)
assert.doesNotMatch(sameDay, /先併回/)
const declined = { ...reservation,
  split_coach_substitution: { ...reservation.split_coach_substitution, can_keep_coach: true },
  available_coaches: [{ id: 1, name: '測試原教練' }, ...reservation.available_coaches],
}
assert.match(renderToStaticMarkup(render({ reservation: declined })), /<option value="1">測試原教練<\/option>/)
assert.doesNotMatch(renderToStaticMarkup(render({ reservation: { ...declined,
  split_coach_substitution: reservation.split_coach_substitution,
} })), /<option value="1">/)
assert.equal(find(initial, 'input', 'notify_customer').props.checked, false)
assert.equal(find(initial, 'input', 'notify_coach').props.checked, false)
find(initial, 'select').props.onChange({ target: { value: '2' } })
assert.equal(find(render(), 'button').props.disabled, true)
assert.match(renderToStaticMarkup(render()), /代班教練接受後才完成排課/)
find(render(), 'input', 'notify_customer').props.onChange({ target: { checked: true } })
assert.match(renderToStaticMarkup(render()), /客人通知會在代班教練接受所有堂次後送出/)
find(render(), 'input', 'notify_customer').props.onChange({ target: { checked: false } })
find(render(), 'textarea').props.onChange({ target: { value: '  原教練停收  ' } })
assert.equal(find(render({ hasOtherEdits: true }), 'button').props.disabled, true)
assert.equal(find(render(), 'button').props.disabled, false)
find(render(), 'button').props.onClick()
assert.deepEqual(JSON.parse(JSON.stringify(calls)), [[2, '原教練停收', { notify_customer: false, notify_coach: false }]])
find(render(), 'input', 'notify_coach').props.onChange({ target: { checked: true } })
find(render(), 'button').props.onClick()
assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-1))), [2, '原教練停收', { notify_customer: false, notify_coach: true }])
console.log('PASS split-order substitution shows the original assignment, dates, fixed price and confirmation requirement')
