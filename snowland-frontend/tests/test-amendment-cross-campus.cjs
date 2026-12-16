const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const crypto = require('node:crypto').webcrypto
const React = require('react')
const ts = require('typescript')
const { renderToStaticMarkup } = require('react-dom/server')

function load(file, requireModule) {
  const output = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src', file), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
  }).outputText
  const context = vm.createContext({ React, crypto, exports: {}, require: requireModule })
  vm.runInContext(output, context)
  return context.exports
}

const settlement = require('./helpers/settlement-harness.cjs')
const choiceModule = load('admin/components/CrossCampusChoiceDialog.tsx', () => settlement)

const course = { booking_id: 9, template_id: 5, date: '2027-01-20', start_time: '09:00', end_time: '12:00', can_remove: true }
const template = { id: 5, name: 'QA半天', is_active: true, duration_hours: 3, course_type_id: 30, sessions: [] }
const settings = { templates: [template], equipment_slots: [] }
const item = {
  reservation_id: 1, resort: 'QA原雪場', course_type: 'QA課程', course_type_id: 30, number_of_people: 1, language: 'zh',
  equipment: null, equipment_assistance_time_slot_id: null, discount_amount: 0, addon_fee: null, campus_name: 'QA甲校區',
  is_preferred_coach: true, preferred_coach_id: 7, coach_fee_known: true, ability_level_counts: { no_exp: 1 },
  members: [], courses: [course], ...settings, coaches: [{ id: 7, name: 'QA原教練', customer_selectable: true }],
  resort_options: [{ id: 3, name: 'QA同區雪場', ...settings, coaches: [{ id: 7, name: 'QA原教練', customer_selectable: true }] }],
  cross_campus_options: [{ id: 8, name: 'QA遠方雪場', campus_id: 2, campus_name: 'QA乙校區', ...settings, coaches: [] }],
}
const move = {
  previous_id: 1, previous_name: 'QA原雪場', new_id: 8, new_name: 'QA遠方雪場', reprice: true, standard_amount: 15500,
  standard_difference: 6000, coach_id: null, coach_name: '', dropped_designated_coach: 'QA原教練',
  cross_campus: { source_campus_id: 1, source_campus_name: 'QA甲校區', target_campus_id: 2, target_campus_name: 'QA乙校區',
    price_mode: 'recalculate', booking_campus: 'target', manual_amount: null },
  vehicle: { review_required: true, target_needs_vehicle: false, shared_occupancy: 0, trips: [] },
}
const quote = {
  quote_token: 'signed', previous_total: 9500, new_total: 15500, difference_amount: 6000,
  items: [{ reservation_id: 1, waiver_resign_count: 1, insurance_recheck_count: 1, price_mode: 'standard', resort_change: move }],
}

function dialog(items = [item]) {
  const state = []
  const refs = []
  const calls = []
  let stateIndex = 0
  let refIndex = 0
  let failure
  const api = {
    fetchOrderAmendmentOptionPrices: async () => undefined,
    previewOrderAmendment: async (id, changes) => { calls.push(changes[0]); if (failure) throw failure; return quote },
    confirmOrderAmendment: async (id, body) => { calls.push(body.changes[0]); return {
      version: 2, new_total: 15500, balance_amount: 6000, status: 'topup_due', notice: 'QA', resort_changes: [move] } },
  }
  const hooks = {
    useEffect() {},
    useState(initial) {
      const index = stateIndex++
      if (!(index in state)) state[index] = initial
      return [state[index], value => { state[index] = typeof value === 'function' ? value(state[index]) : value }]
    },
    useRef(value) { const index = refIndex++; return refs[index] || (refs[index] = { current: value }) },
  }
  const module = load('admin/components/OrderAmendmentDialog.tsx', name => {
    if (name === 'react') return hooks
    if (name === 'react-router-dom') return { Link: ({ to, ...rest }) => React.createElement('a', { ...rest, href: to }) }
    if (name.includes('settlementPreview')) return settlement
    if (name.includes('AmendmentNoticeStatus')) return { default: () => null }
    if (name.includes('AmendmentPriceBreakdown')) return { default: () => null, signedMoney: value => String(value) }
    if (name.includes('CrossCampusChoiceDialog')) return choiceModule
    if (name === '@tanstack/react-query') return {
      useQuery: ({ queryKey }) => queryKey[1] === 'order-amendment-option-prices'
        ? { data: undefined } : { data: { items }, isLoading: false },
      useQueries: () => [],
      useQueryClient: () => ({ invalidateQueries() {} }),
    }
    return api
  })
  const render = () => { stateIndex = 0; refIndex = 0; return module.default({ orderId: 42, onClose() {} }) }
  // The choice window holds no state, so they can be expanded in place.
  const find = (node, match) => {
    if (!node || typeof node !== 'object') return null
    if (match(node)) return node
    if (typeof node.type === 'function') return find(node.type(node.props), match)
    for (const child of React.Children.toArray(node.props?.children)) {
      const found = find(child, match)
      if (found) return found
    }
    return null
  }
  const button = name => find(render(), node => node.type === 'button' && node.props.children === name)
  const html = () => renderToStaticMarkup(render())
  const choose = () => find(render(), node => node.type === 'select').props.onChange({ target: { value: '1' } })
  const resort = value => find(render(), node => node.type === 'select' && React.Children.toArray(node.props.children)
    .some(child => child.type === 'optgroup' && child.props.label?.startsWith('其他校區'))).props.onChange({ target: { value } })
  const radio = (name, value) => find(render(), node => node.type === 'input' && node.props.name === name && node.props.value === value)
  const manualField = type => find(render(), node => type === 'amount'
    ? node.type === 'input' && node.props.inputMode === 'numeric' : node.type === 'textarea' && Boolean(node.props.onBlur))
  return { calls, render, find, button, html, choose, resort, radio, manualField, fail(value) { failure = value } }
}

const modal = /跨校區換場：請選擇價格與記帳/
const settle = () => new Promise(resolve => setImmediate(resolve))

async function main() {
  const same = dialog()
  same.choose()
  assert.match(same.html(), /<optgroup label="其他校區：QA乙校區">/)
  assert.match(same.html(), /QA遠方雪場（其他校區：QA乙校區）/)
  await same.resort('3')
  assert.doesNotMatch(same.html(), modal, 'A same-campus move never opens the window')
  assert.doesNotMatch(same.html(), /保險與聲明書需重新辦理/)
  assert.equal(same.button('預覽差額').props.disabled, false)
  await same.button('預覽差額').props.onClick()
  assert.equal(same.calls.at(-1).cross_campus, undefined)
  assert.equal(same.calls.at(-1).reprice_resort, false)

  const ui = dialog()
  ui.choose()
  await ui.resort('campus:2:8')
  await settle()
  assert.match(ui.html(), modal)
  assert.equal(ui.radio('cross-campus-price', 'recalculate').props.checked, true)
  assert.equal(ui.radio('cross-campus-booking', 'target').props.checked, true)
  assert.match(ui.html(), /原訂單金額：NT\$ 9,500/)
  assert.match(ui.html(), /新訂單金額：NT\$ 15,500/)
  assert.match(ui.html(), /差額：\+NT\$ 6,000/)
  assert.match(ui.html(), /跨校區：保險與聲明書需重新辦理/)
  assert.match(ui.html(), /原指定教練 QA原教練 不在 QA乙校區/)
  assert.equal(ui.button('預覽差額').props.disabled, true, 'Preview waits for the choices')
  assert.equal(ui.button('確認保存修改').props.disabled, true)
  const priced = ui.calls.length
  await ui.button('預覽差額').props.onClick()
  assert.equal(ui.calls.length, priced)

  ui.radio('cross-campus-price', 'manual').props.onChange()
  assert.equal(ui.button('套用選擇').props.disabled, true)
  ui.manualField('amount').props.onChange({ target: { value: '12000' } })
  assert.equal(ui.button('套用選擇').props.disabled, true, 'A manual amount needs a reason')
  ui.manualField('reason').props.onChange({ target: { value: ' QA理由 ' } })
  assert.equal(ui.button('套用選擇').props.disabled, false)
  ui.radio('cross-campus-booking', 'source').props.onChange()
  await settle()
  ui.button('套用選擇').props.onClick()
  assert.doesNotMatch(ui.html(), modal)
  assert.match(ui.html(), /價格：手動輸入 NT\$ 12,000；記帳：留在原校區/)
  assert.equal(ui.button('預覽差額').props.disabled, false)
  await ui.button('預覽差額').props.onClick()
  const sent = ui.calls.at(-1)
  assert.deepEqual(JSON.parse(JSON.stringify(sent.cross_campus)),
    { campus_id: 2, price_mode: 'manual', booking_campus: 'source', manual_amount: 12000, manual_reason: 'QA理由' })
  assert.equal(sent.resort_id, 8)
  assert.equal('reprice_resort' in sent, false)
  assert.equal(sent.is_preferred_coach, false)
  assert.match(ui.html(), /校區：QA甲校區 → QA乙校區/)

  // The choice section reopens the window; cancelling keeps the applied choice.
  ui.button('修改跨校區選擇').props.onClick()
  await settle()
  assert.match(ui.html(), modal)
  assert.equal(ui.radio('cross-campus-price', 'manual').props.checked, true)
  assert.equal(ui.button('確認保存修改').props.disabled, true)
  ui.button('取消').props.onClick()
  assert.match(ui.html(), /價格：手動輸入 NT\$ 12,000/)

  // Cancelling before any choice returns to the original resort.
  const cancelled = dialog()
  cancelled.choose()
  await cancelled.resort('campus:2:8')
  cancelled.button('取消').props.onClick()
  assert.doesNotMatch(cancelled.html(), modal)
  assert.doesNotMatch(cancelled.html(), /保險與聲明書需重新辦理/)
  await cancelled.button('預覽差額').props.onClick()
  assert.equal(cancelled.calls.at(-1).cross_campus, undefined)
  assert.equal(cancelled.calls.at(-1).resort_id, undefined)

  // A server refusal is shown inside the window.
  const refused = dialog()
  refused.choose()
  refused.fail({ response: { status: 400, data: { changes: '其他課程組仍在原校區，請改選留在原校區或一起移' } } })
  await refused.resort('campus:2:8')
  await settle()
  assert.match(refused.html(), /目前無法試算：其他課程組仍在原校區/)

  // Several groups: explain that overlapping groups move across campuses one at a time.
  const many = dialog([item, { ...item, reservation_id: 2 }])
  many.choose()
  await many.resort('campus:2:8')
  assert.match(many.html(), /同一時段的多個課程組不能一起跨校區換雪場，請一組一組改/)
  const single = dialog()
  single.choose()
  await single.resort('campus:2:8')
  assert.doesNotMatch(single.html(), /請一組一組改/)

  const none = dialog([{ ...item, resort_options: [], cross_campus_options: [] }])
  none.choose()
  assert.doesNotMatch(none.html(), /上課雪場/, 'No authority on another campus, no cross-campus choices')

  // Narrow screens: the window scrolls inside the viewport and long names wrap.
  const source = fs.readFileSync(path.join(__dirname, '../src/admin/components/CrossCampusChoiceDialog.tsx'), 'utf8')
  assert.match(source, /max-h-\[calc\(100dvh-16px\)\] w-full max-w-lg/)
  assert.match(source, /overflow-y-auto/)
  assert.match(source, /flex flex-wrap justify-end/)
}

main().then(() => console.log('cross-campus amendment checks passed')).catch(error => { console.error(error); process.exitCode = 1 })
