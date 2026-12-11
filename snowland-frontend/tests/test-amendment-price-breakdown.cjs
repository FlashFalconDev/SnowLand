const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const crypto = require('node:crypto').webcrypto
const React = require('react')
const ts = require('typescript')
const { renderToStaticMarkup } = require('react-dom/server')

function load(file, requireModule, globals = {}) {
  const output = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src', file), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
  }).outputText
  const context = vm.createContext({ React, crypto, exports: {}, require: requireModule, ...globals })
  vm.runInContext(output, context)
  return context.exports
}

const settlement = require('./helpers/settlement-harness.cjs')
const breakdownModule = load('admin/components/AmendmentPriceBreakdown.tsx', () => settlement)

const course = { booking_id: 9, template_id: 5, date: '2027-01-20', start_time: '09:00', end_time: '12:00', can_remove: true }
const template = { id: 5, name: 'QA半天', is_active: true, duration_hours: 3, course_type_id: 30, sessions: [] }
const item = {
  reservation_id: 1, resort: 'QA雪場', course_type: 'QA課程', course_type_id: 30, number_of_people: 1, language: 'zh',
  equipment: 'ownWithoutAssistance', equipment_assistance_time_slot_id: null, discount_amount: 0, addon_fee: null,
  is_preferred_coach: true, preferred_coach_id: 7, coach_fee_known: false, recorded_course_and_coach_fee: 10000,
  ability_level_counts: { no_exp: 1 }, members: [], courses: [course], equipment_slots: [], resort_options: [],
  templates: [template, { ...template, id: 6, name: 'QA全天', duration_hours: 6, sessions: [{ start_time: '09:00', end_time: '15:00' }] },
    { ...template, id: 8, name: 'QA未定價' }],
  coaches: [{ id: 7, name: 'QA原教練', customer_selectable: true }, { id: 11, name: 'QA教練乙', customer_selectable: true }],
}
const optionPrices = {
  currency: 'TWD', equipment: 350, coaches: { 11: 600 }, coach_reprice: { 11: 1400 },
  templates: { 9: { 6: { amount: 8000, start_time: '09:00:00', end_time: '15:00:00' }, 8: null } },
}
const refundQuote = {
  quote_token: 'signed', previous_total: 10000, new_total: 8600, difference_amount: -1400,
  items: [{ reservation_id: 1, waiver_resign_count: 0, insurance_recheck_count: 0, price_mode: 'coach_fee',
    keeps_agreed_price: true, price_note: '只更換指定教練，另計指定費差額，其他費用不變' }],
  breakdown: {
    currency: 'TWD', paid: true, coach_fee_unrecorded: false, previous_total: 10000, new_total: 8600, difference: -1400,
    rows: [
      { key: 'course', label: '課程費', previous: 8600, new: 8600, difference: 0 },
      { key: 'coach', label: '指定費', previous: 1400, new: 0, difference: -1400 },
    ],
  },
}

function dialog({ canRecord = false, saved, props = {}, items = [item], prices = optionPrices, pricesFailed = false } = {}) {
  const state = []
  const refs = []
  const calls = []
  let stateIndex = 0
  let refIndex = 0
  const api = {
    fetchOrderAmendmentOptionPrices: async () => prices,
    previewOrderAmendment: async (id, changes) => { calls.push(changes[0]); return refundQuote },
    confirmOrderAmendment: async (id, body) => {
      calls.push(body.changes[0])
      return saved
    },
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
    if (name.includes('AmendmentPriceBreakdown')) return breakdownModule
    if (name === '@tanstack/react-query') return {
      useQuery: ({ queryKey }) => queryKey[1] === 'order-amendment-option-prices'
        ? { data: state[0] && !pricesFailed ? prices : undefined, isError: pricesFailed }
        : { data: { items, original_coach_fee_available: canRecord }, isLoading: false },
      useQueryClient: () => ({ invalidateQueries() {} }),
    }
    return api
  })
  const render = () => { stateIndex = 0; refIndex = 0; return module.default({ orderId: 42, onClose() {}, ...props }) }
  const find = (node, match) => {
    if (!node || typeof node !== 'object') return null
    if (match(node)) return node
    for (const child of React.Children.toArray(node.props?.children)) {
      const found = find(child, match)
      if (found) return found
    }
    return null
  }
  const html = () => renderToStaticMarkup(render())
  const button = name => find(render(), node => node.type === 'button' && node.props.children === name)
  const control = (label, type) => find(find(render(), node => node.type === 'label'
    && React.Children.toArray(node.props.children).some(child => typeof child === 'string' && child.startsWith(label))), node => node.type === type)
  const open = () => find(render(), node => node.type === 'select').props.onChange({ target: { value: '1' } })
  const removeDesignation = () => control('客人是否指定教練', 'select').props.onChange({ target: { value: 'none' } })
  return { state, calls, render, find, html, button, control, open, removeDesignation }
}

async function main() {
  // Itemised table: old, new, signed differences, and the reason for keeping the agreed amount.
  const table = renderToStaticMarkup(React.createElement(breakdownModule.default, { quote: refundQuote }))
  assert.match(table, /<th[^>]*>原<\/th><th[^>]*>新<\/th><th[^>]*>差額<\/th>/)
  assert.match(table, /指定費<\/th><td[^>]*>1,400<\/td><td[^>]*>0<\/td><td[^>]*>−1,400<\/td>/)
  assert.match(table, /合計<\/th><td[^>]*>10,000<\/td><td[^>]*>8,600<\/td><td[^>]*>−1,400<\/td>/)
  assert.match(table, /本次差額 −NT\$ 1,400（待退款）/)
  assert.match(table, /以原應收為底：只更換指定教練/)
  assert.match(renderToStaticMarkup(React.createElement(breakdownModule.default, { quote: { ...refundQuote,
    items: [{ ...refundQuote.items[0], price_mode: 'preserve', price_note: '只調整上課時間' }] } })), /沿用原應收：只調整上課時間/)
  assert.match(table, /table-fixed/, 'Columns must stay inside a narrow phone screen')
  const topUp = renderToStaticMarkup(React.createElement(breakdownModule.default, { quote: {
    ...refundQuote, items: [], breakdown: { ...refundQuote.breakdown, currency: 'USD', previous_total: 10000,
      new_total: 40000, difference: 30000, coach_fee_unrecorded: true,
      rows: [{ key: 'coach', label: '指定費', previous: null, new: null, difference: null }] },
  } }))
  assert.match(topUp, /試算明細（USD）/)
  assert.match(topUp, /<td[^>]*>未記錄<\/td><td[^>]*>未記錄<\/td><td[^>]*>—<\/td>/)
  assert.match(topUp, /本次差額 \+USD 300\.00（待補款）/)

  // Price tags come from the server; unknown ones say「依試算」.
  const tags = dialog()
  tags.open()
  let html = tags.html()
  assert.match(html, /QA全天・6小時（\+NT\$ 8,000）<\/option>/)
  assert.match(html, /QA未定價・3小時（依試算）<\/option>/)
  assert.match(html, /加購裝備協助（\+NT\$ 350）<\/option>/)
  assert.match(html, /QA教練乙（\+NT\$ 600）<\/option>/)
  assert.match(html, /QA原教練<\/option>/, 'The current choice adds nothing')
  tags.control('新的人數', 'input').props.onChange({ target: { value: '2' } })
  html = tags.html()
  assert.match(html, /加購裝備協助（依試算）/)
  assert.match(html, /QA教練乙（依試算）/)
  assert.doesNotMatch(html, /\+NT\$/, 'Other edits make single-change amounts unreliable')

  // The designation checkbox carries the reprice amount; the default choice does not.
  const known = dialog({ items: [{ ...item, coach_fee_known: true }], prices: { ...optionPrices, coaches: { 11: 0 } } })
  known.open()
  assert.match(known.html(), /QA教練乙<\/option>/, 'The default draft costs nothing')
  assert.doesNotMatch(known.html(), /1,400/)
  known.control('客人是否指定教練', 'select').props.onChange({ target: { value: '11' } })
  assert.match(known.html(), /另計指定教練費差額 （\+NT\$ 1,400）/)

  // A different time selection than the priced one, or a failed load, waits for the preview.
  const moved = dialog({ prices: { ...optionPrices,
    templates: { 9: { 6: { amount: 8000, start_time: '08:00:00', end_time: '14:00:00' } } } } })
  moved.open()
  assert.match(moved.html(), /QA全天・6小時（依試算）/)
  const failed = dialog({ pricesFailed: true })
  failed.open()
  assert.match(failed.html(), /QA全天・6小時（依試算）/)
  assert.match(failed.html(), /加購裝備協助（依試算）/)
  assert.match(failed.html(), /QA教練乙（依試算）/)

  // A filled supplement turns every single-change tag into an estimate, equipment included.
  const supplementing = dialog({ canRecord: true })
  supplementing.open()
  assert.match(supplementing.html(), /QA全天・6小時（\+NT\$ 8,000）/)
  supplementing.control('原指定費（台幣整數）', 'input').props.onChange({ target: { value: '1400' } })
  supplementing.control('補登理由', 'textarea').props.onChange({ target: { value: 'QA收據' } })
  html = supplementing.html()
  assert.match(html, /QA全天・6小時（依試算）/)
  assert.match(html, /加購裝備協助（依試算）/)
  assert.match(html, /QA教練乙（依試算）/)
  assert.doesNotMatch(html, /\+NT\$/, 'Single-change amounts do not describe a draft with a supplement')
  supplementing.control('原指定費（台幣整數）', 'input').props.onChange({ target: { value: '' } })
  supplementing.control('補登理由', 'textarea').props.onChange({ target: { value: '' } })
  assert.match(supplementing.html(), /QA全天・6小時（\+NT\$ 8,000）/)

  // A missing original fee can be recorded even after the designation was already removed.
  const undesignated = { ...item, is_preferred_coach: false, preferred_coach_id: null }
  const later = dialog({ canRecord: true, items: [undesignated] })
  later.open()
  assert.match(later.html(), /原指定費：未記錄/)
  later.control('原指定費（台幣整數）', 'input').props.onChange({ target: { value: '1400' } })
  later.control('補登理由', 'textarea').props.onChange({ target: { value: 'QA收據' } })
  await later.button('預覽差額').props.onClick()
  assert.equal(later.calls[0].original_coach_fee.amount, 1400)
  assert.equal(later.calls[0].is_preferred_coach, false)
  assert.equal(later.calls[0].reprice_coach_fee, false)
  const noAccess = dialog({ items: [undesignated] })
  noAccess.open()
  assert.match(noAccess.html(), /原指定費未記錄，請財務補登/)
  const recorded = dialog({ canRecord: true, items: [{ ...undesignated, coach_fee_known: true }] })
  recorded.open()
  assert.doesNotMatch(recorded.html(), /原指定費：未記錄|請財務補登/)

  // Without finance permission: only the unrecorded notice.
  const editor = dialog()
  editor.open()
  editor.removeDesignation()
  assert.match(editor.html(), /原指定費未記錄，請財務補登/)
  assert.doesNotMatch(editor.html(), /補登理由|另計指定教練費差額 <span/)
  await editor.button('預覽差額').props.onClick()
  assert.equal(editor.calls[0].original_coach_fee, undefined)
  assert.equal(editor.calls[0].reprice_coach_fee, false)

  // With permission: amount and reason are required together, then sent with the quote and the save.
  const finance = dialog({
    canRecord: true, props: { refundAccess: { enabled: true, request: true }, onRequestRefund: id => finance.calls.push(['refund', id]) },
    saved: { id: 55, version: 2, new_total: 8600, balance_amount: -1400, status: 'refund_account_due', notice: 'QA' },
  })
  finance.open()
  finance.removeDesignation()
  assert.match(finance.html(), /原指定費：未記錄.*原指定費（台幣整數）.*補登理由/)
  finance.control('原指定費（台幣整數）', 'input').props.onChange({ target: { value: '1400' } })
  assert.equal(finance.button('預覽差額').props.disabled, true, 'A reason is required')
  finance.control('補登理由', 'textarea').props.onChange({ target: { value: ' QA收據 ' } })
  assert.equal(finance.button('預覽差額').props.disabled, false)
  finance.control('原指定費（台幣整數）', 'input').props.onChange({ target: { value: '10001' } })
  assert.equal(finance.button('預覽差額').props.disabled, true)
  finance.control('原指定費（台幣整數）', 'input').props.onChange({ target: { value: '1400' } })
  // Switching the choice keeps the request to reprice; reverting it sends neither field.
  finance.control('客人是否指定教練', 'select').props.onChange({ target: { value: '11' } })
  assert.equal(finance.state[1].reprice_coach_fee, true)
  finance.control('客人是否指定教練', 'select').props.onChange({ target: { value: '7' } })
  // Keeping the coach records the split only, never a separate difference.
  await finance.button('預覽差額').props.onClick()
  assert.equal(finance.calls[0].original_coach_fee.amount, 1400)
  assert.equal(finance.calls.shift().reprice_coach_fee, false)
  assert.match(finance.html(), /只做補登：合計不變/)
  finance.removeDesignation()
  await finance.button('預覽差額').props.onClick()
  assert.equal(finance.calls[0].original_coach_fee.amount, 1400)
  assert.equal(finance.calls[0].original_coach_fee.reason, 'QA收據')
  assert.equal(finance.calls[0].reprice_coach_fee, true)
  html = finance.html()
  assert.ok(html.indexOf('試算明細') < html.indexOf('要修改哪一組課程'), 'The breakdown sits at the top of the window')
  finance.state[4] = 'QA取消指定'
  finance.state[5] = true
  await finance.button('確認保存修改').props.onClick()
  assert.equal(finance.calls[1].original_coach_fee.amount, 1400)
  finance.button('前往申請差額退款').props.onClick()
  assert.equal(finance.calls[2][1], 55)

  const result = (props, balance_amount = -1400, status = 'refund_account_due') => {
    const ui = dialog({ props })
    ui.render()
    ui.state[3] = { id: 55, version: 2, new_total: 8600, balance_amount, status, notice: 'QA' }
    return ui.html()
  }
  assert.match(result({ refundAccess: { enabled: false, request: false } }), /未啟用差額退款申請流程.*記錄已於系統外退款/)
  assert.match(result({ refundAccess: { enabled: true, request: false } }), /請由具「差額退款申請」權限的人員/)
  // The order edit page cannot reconcile: its link names the order and this balance.
  const links = load('admin/refundRequestLink.ts', () => ({}), { URLSearchParams })
  const direct = links.refundRequestHref('qa', { id: 42 }, 55)
  assert.equal(direct, '/qa/console/orders/payments?order_id=42&refund_amendment=55')
  assert.match(links.refundRequestHref('qa', { id: 42, is_test: true }, 55), /&include_test=1$/)
  assert.match(result({ refundAccess: { enabled: true, request: true }, paymentsHref: '/qa/payments',
    refundHref: id => links.refundRequestHref('qa', { id: 42 }, id) }),
  /href="\/qa\/console\/orders\/payments\?order_id=42&amp;refund_amendment=55"[^>]*>前往申請差額退款/)
  const query = new URL(direct, 'https://example.test').searchParams
  assert.equal(links.readRefundRequest(query, 42), 55)
  assert.equal(links.readRefundRequest(query, 43), null)
  assert.equal(links.readRefundRequest(new URLSearchParams('order_id=42&refund_amendment=abc'), 42), null)
  const page = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
  assert.match(page, /initialRefundRequest=\{readRefundRequest\(searchParams, viewing\.id\)\}/)
  assert.match(page, /useState<number \| null>\(initialRefundRequest\)/)
  assert.match(page, /refundHref=\{mayReconcile \? amendmentId => refundRequestHref\(currentClientCode\(\), order, amendmentId\)/)
  assert.doesNotMatch(result({ refundAccess: { enabled: true, request: true } }, 3000, 'topup_due'), /申請差額退款/)

  // The existing balance panel opens its own refund request for the saved record.
  const opened = []
  let arrival
  const panel = load('admin/components/AmendmentBalancesPanel.tsx', name => {
    if (name === 'react') return { ...React, useId: () => 'qa', useRef: () => ({ current: {
      focus() { opened.push('focus') }, scrollIntoView() {},
    } }), useState: initial => [initial, value => opened.push(value)] }
    if (name === 'react-router-dom') return { Link: () => null }
    if (name === '@tanstack/react-query') return { useQuery: () => ({ data: { items: [
      { id: 55, version: 2, balance_amount: -1400, status: 'refund_account_due', events: [] },
    ] } }) }
    if (name.includes('settlementPreview')) return settlement
    return { default: () => null }
  }, { window: { matchMedia: () => ({ matches: true }) } })
  const tree = panel.default({
    order: { id: 42 }, canReconcile: true, canRefund: false, requestRefundFor: 55,
    onRefundRequestOpened: () => opened.push('done'),
    workflowAccess: { enabled: true, charge: false, request: true, review: false },
  })
  const walk = node => {
    if (Array.isArray(node)) return node.forEach(walk)
    if (!React.isValidElement(node)) return
    if (typeof node.type === 'function' && node.type.name === 'OnArrival') arrival = node
    walk(node.props.children)
  }
  walk(tree)
  assert.ok(arrival)
  arrival.props.run()
  assert.equal(opened[0], 'focus')
  assert.equal(opened[1].action, 'request_refund')
  assert.equal(opened[1].row.id, 55)
  assert.equal(opened[2], 'done')

  // A photography record without its own amount spans the amount columns instead of showing zero.
  const unsplit = renderToStaticMarkup(React.createElement(breakdownModule.default, { quote: { ...refundQuote,
    breakdown: { ...refundQuote.breakdown, rows: [
      { key: 'photo', label: '攝影', previous: null, new: null, difference: null, note: '金額未拆分，含於加購' },
      { key: 'addon', label: '加購（含攝影）', previous: 300, new: 300, difference: 0 },
    ] } } }))
  assert.match(unsplit, /攝影<\/th><td colSpan="3"[^>]*>金額未拆分，含於加購<\/td><\/tr>/)
  assert.match(unsplit, /加購（含攝影）<\/th><td[^>]*>300<\/td>/)

  // The saved designation of a coach who can no longer teach stays selected and is labelled.
  const gone = dialog({ items: [{ ...item, coaches: [{ id: 7, name: 'QA原教練', customer_selectable: false, unavailable: true }] }] })
  gone.open()
  assert.match(gone.html(), /QA原教練（原指定，目前不可接課）<\/option>/)

  console.log('PASS amendment price breakdown, price tags, original fee entry and refund request entry')
}

main().catch(error => { console.error(error); process.exitCode = 1 })
