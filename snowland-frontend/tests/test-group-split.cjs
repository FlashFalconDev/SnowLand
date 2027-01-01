const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { JSDOM } = require('jsdom')

const dom = new JSDOM('<div id="root"></div>')
global.window = dom.window
global.document = dom.window.document
global.navigator = dom.window.navigator
global.IS_REACT_ACT_ENVIRONMENT = true
const { createRoot } = require('react-dom/client')
const { act } = React

const rows = [1, 2, 3, 4].map((id, i) => ({
  id, date: i === 0 ? '2027-01-01' : i < 3 ? '2027-01-02' : '2027-01-03',
  start_time: i === 2 ? '14:00' : '09:00', end_time: i === 2 ? '17:00' : '13:00',
  course_name: '虛構滑雪課',
}))
const group = (lessons, coach_id, coach_name, amount) => ({
  lessons, coach_id, coach_name, status: 'manually_assigned',
  fees: { payment_amount: amount, total_fee: amount, equipment_rental_fee: 0, addon_fee: null },
})
const calls = []
let blocked = false
let allocationCase = false
const callsToApi = {
  async previewGroupSplit(orderId, reservationId, ids, coachId, allocation) {
    calls.push(['preview', orderId, reservationId, [...ids], coachId])
    if (allocationCase) {
      calls.push(['allocation', JSON.parse(JSON.stringify(allocation))])
      blocked = !allocation.addon_booking_id || allocation.coach_fees?.['2'] !== 0 || !allocation.reference
    }
    return {
      number_of_people: 2,
      before: group(rows, 10, '虛構甲', 4000),
      retained: group(rows.filter(row => !ids.includes(row.id)), 10, '虛構甲', 2000),
      moved: group(rows.filter(row => ids.includes(row.id)), coachId || 10, coachId ? '虛構乙' : '虛構甲', 2000),
      order_totals: { payment_amount: 4000 },
      allocation_requirements: allocationCase ? {
        equipment: { amount: 0, default_booking_id: 1, bundled_addon: false },
        addon: { amount: 1200, default_booking_id: null },
        unknown_coach_booking_ids: [2],
      } : { equipment: null, addon: null, unknown_coach_booking_ids: [] },
      allocation: allocationCase ? { ...allocation, equipment_booking_id: 1 } : {},
      payments: [{ id: 1, status: 'paid', expires_at: null }],
      blockers: blocked ? [{ code: 'participant_source_required', message: '需逐堂學員來源介面' }] : [],
      candidate_coaches: [{ id: 20, name: '虛構乙', requires_confirmation: false }],
      can_confirm: !blocked, preview_token: blocked ? undefined : 'signed-token', restore_available: false,
    }
  },
  async confirmGroupSplit(orderId, token) { calls.push(['confirm', orderId, token]); return { data: { source_reservation_id: 91, new_reservation_id: 92, restored_original_group: false } } },
}
const source = fs.readFileSync(path.join(__dirname, '../src/admin/components/GroupSplitDialog.tsx'), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const exportsObj = {}
vm.runInNewContext(compiled, {
  exports: exportsObj,
  require: name => ({
    react: React, 'react/jsx-runtime': require('react/jsx-runtime'),
    '../api/groupSplit': callsToApi, '../hooks/useAdminDialog': { useAdminDialog: () => ({ current: null }) },
  })[name],
})

const root = createRoot(document.getElementById('root'))
let confirmed = 0
const button = name => [...document.querySelectorAll('button')].find(node => node.textContent === name)
const checkbox = text => [...document.querySelectorAll('label')].find(node => node.textContent.includes(text)).querySelector('input')
const click = async element => act(async () => element.click())
const field = text => [...document.querySelectorAll('label')].find(node => node.textContent.includes(text))
const selectValue = async (element, value) => act(async () => {
  element.value = value
  element.dispatchEvent(new window.Event('change', { bubbles: true }))
})
const fill = async (element, value) => act(async () => {
  Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(element, value)
  element.dispatchEvent(new window.Event('input', { bubbles: true }))
})

async function run() {
  await act(async () => root.render(React.createElement(exportsObj.default, {
    orderId: 71, reservation: { id: 91, bookings: rows, preferred_coach_id: 10, preferred_coach: '虛構甲' },
    label: '課程 #1', onClose() {}, onConfirmed() { confirmed++ },
  })))
  assert.equal(calls.length, 0)
  assert.equal(button('預覽拆組').disabled, true)
  assert.equal(button('確認拆組').disabled, true)

  await click(checkbox('2027-01-02（整日）'))
  assert.equal(calls.length, 0)
  await click(button('預覽拆組'))
  assert.deepEqual(calls[0], ['preview', 71, 91, [2, 3], null])
  assert.match(document.body.textContent, /原組保留（2 堂）/)
  assert.match(document.body.textContent, /新獨立組（2 堂）/)
  assert.match(document.body.textContent, /已付款/)
  assert.equal(button('確認拆組').disabled, true)
  await click(checkbox('已核對新舊組'))
  assert.equal(button('確認拆組').disabled, false)

  const select = document.getElementById('split-coach')
  await act(async () => {
    select.value = '20'
    select.dispatchEvent(new window.Event('change', { bubbles: true }))
  })
  assert.equal(calls.length, 1)
  assert.equal(button('確認拆組').disabled, true, 'changing coach invalidates the previous preview')
  blocked = true
  await click(button('預覽拆組'))
  assert.deepEqual(calls[1], ['preview', 71, 91, [2, 3], 20])
  assert.match(document.querySelector('[role=alert]').textContent, /逐堂學員來源/)
  assert.equal(button('確認拆組').disabled, true)

  blocked = false
  await click(button('預覽拆組'))
  await click(checkbox('已核對新舊組'))
  await click(button('確認拆組'))
  assert.deepEqual(calls.at(-1), ['confirm', 71, 'signed-token'])
  assert.equal(confirmed, 1)
  assert.equal(calls.length, 4, 'all requests follow an explicit click')
  allocationCase = true
  await click(button('預覽拆組'))
  assert.equal(field('裝備協助歸屬').querySelector('select').value, '1')
  const addon = field('一次性加購歸屬').querySelector('select')
  await selectValue(addon, '2')
  await fill(field('原指定費').querySelector('input'), '0')
  await fill(field('核對依據').querySelector('input'), 'QA-source')
  await click(button('預覽拆組'))
  assert.deepEqual(calls.at(-1), ['allocation', {
    addon_booking_id: 2, coach_fees: { 2: 0 }, reference: 'QA-source',
  }])
  await click(checkbox('已核對新舊組'))
  assert.equal(button('確認拆組').disabled, false)
  await selectValue(addon, '1')
  assert.equal(button('確認拆組').disabled, true, 'changing allocation invalidates a signed preview')
  await act(async () => root.unmount())
  console.log('group split selection, blocked preview, allocation defaults, explicit zero and confirmation passed')
}
run().catch(error => { console.error(error); process.exitCode = 1 })
