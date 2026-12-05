const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

const source = name => fs.readFileSync(path.join(__dirname, '../src/admin', name), 'utf8')
const page = source('pages/OrdersPage.tsx')
assert.match(page, /!readOnly && !editing && workflow !== 'refunds' && <ExpiredOrderRecoveryPanel/)
assert.match(page, /hasPaymentChanges && paymentStatus === 'paid' && order.expired_course_recovery/)
assert.match(page, /res.restore_expired_courses \? '付款已儲存/)

function loadModule(name, moduleRequire) {
  const context = vm.createContext({ exports: {}, require: moduleRequire })
  const { outputText } = ts.transpileModule(source(name), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
  })
  vm.runInContext(outputText, context)
  return context.exports
}

const quote = {
  legacy: true, quote_token: 'qa-signed-preview', payment_status: 'paid', receipt_base: 1000,
  payable: { currency: 'TWD', amount: 1000 },
  courses: [{
    reservation_id: 2, original_coach_name: 'QA coach', coach_retained: false, reason_codes: ['schedule_conflict'],
    lessons: [{ id: 3, date: '2026-10-01', start_time: '09:00:00', end_time: '11:00:00', started: true }],
  }],
  capacity: [{ kind: 'private', label: 'QA course', date: '2026-10-01', start_time: '09:00:00', occupied: 1, added: 1, limit: 2 }],
  redemption: { points_delta: 0, rewards_delta: -5 },
}

function harness() {
  const state = []
  let index = 0
  let prepared = quote
  let error
  const calls = []
  const requests = []
  const api = loadModule('api/orders.ts', () => ({ default: {
    get: async url => { requests.push(['GET', url]); return { data: prepared } },
    post: async (url, body) => {
      requests.push(['POST', url, JSON.parse(JSON.stringify(body))])
      if (error) throw error
      return { data: { ...prepared, audit_id: 19 } }
    },
    put: async (url, body) => { requests.push(['PUT', url, body]); return { code: 200, restore_expired_courses: true } },
  } }))
  const modules = {
    'react': { useState(initial) {
      const slot = index++
      if (!(slot in state)) state[slot] = initial
      return [state[slot], value => { state[slot] = value }]
    } },
    '@tanstack/react-query': {
      useQueryClient: () => ({ invalidateQueries: ({ queryKey }) => calls.push(queryKey.join('/')) }),
      useMutation: options => ({ isPending: false, async mutate(...args) {
        options.onMutate?.()
        try { options.onSuccess(await options.mutationFn(...args)) }
        catch (error) { options.onError(error) }
      } }),
    },
    '../api/orders': api,
  }
  const { ExpiredOrderRecoveryPanel } = loadModule('components/ExpiredOrderRecoveryPanel.tsx', name => modules[name] ?? require(name))
  const order = { id: 42, expired_course_recovery: { can_restore: true } }
  function render(overrides) {
    index = 0
    return ExpiredOrderRecoveryPanel({ order: { ...order, ...overrides } })
  }
  function find(node, predicate) {
    if (!node || typeof node !== 'object') return null
    if (predicate(node)) return node
    for (const child of React.Children.toArray(node.props?.children)) {
      const found = find(child, predicate)
      if (found) return found
    }
    return null
  }
  return {
    order, api, calls, requests, render, button: label => find(render(), node => node.type === 'button' && node.props.children === label),
    checkbox: () => find(render(), node => node.type === 'input' && node.props.type === 'checkbox'),
    setQuote: value => { prepared = value }, setError: value => { error = value },
  }
}

async function main() {
  const ui = harness()
  assert.equal(ui.render({ expired_course_recovery: undefined }), null)
  assert.doesNotMatch(renderToStaticMarkup(ui.render({ expired_course_recovery: { can_restore: false } })), /<button/)
  assert.equal(ui.button('確認復原課程'), null)

  const payment = await ui.api.updateOrder(42, { action: 'save', payment_status: 'paid' })
  assert.equal(payment.restore_expired_courses, true)
  assert.deepEqual(ui.requests, [['PUT', '/orders/42/', { action: 'save', payment_status: 'paid' }]])

  await ui.button('預覽復原').props.onClick()
  assert.deepEqual(ui.requests[1], ['GET', '/orders/42/restore-expired/'])
  const preview = renderToStaticMarkup(ui.render())
  for (const message of ['已開始或已過', '未指派／待排', '原教練時段撞期', '1 ＋ 1／2', '對沖逾期退回的紅利 5 點']) {
    assert.ok(preview.includes(message), message)
  }
  assert.equal(ui.button('確認復原課程').props.disabled, true)
  ui.checkbox().props.onChange({ target: { checked: true } })
  assert.equal(ui.button('確認復原課程').props.disabled, false)

  ui.setError({ response: { data: { detail: '名額已變動，請重新預覽。' } } })
  ui.button('確認復原課程').props.onClick()
  await new Promise(setImmediate)
  assert.match(renderToStaticMarkup(ui.render()), /role="alert"[^>]*>名額已變動/)
  assert.equal(ui.button('確認復原課程'), null)
  ui.setError(undefined)
  await ui.button('預覽復原').props.onClick()
  assert.equal(ui.button('確認復原課程').props.disabled, true)
  ui.checkbox().props.onChange({ target: { checked: true } })
  ui.button('確認復原課程').props.onClick()
  await new Promise(setImmediate)
  assert.deepEqual(ui.requests.at(-1), ['POST', '/orders/42/restore-expired/', {
    quote_token: 'qa-signed-preview', legacy_verified: true,
  }])
  assert.deepEqual(ui.calls, ['admin/orders', 'admin/bookings'])
  assert.match(renderToStaticMarkup(ui.render()), /已復原逾期取消的課程（稽核 #19）/)

  const unpaid = harness()
  unpaid.setQuote({ ...quote, payment_status: 'expired' })
  await unpaid.button('預覽復原').props.onClick()
  assert.equal(unpaid.button('確認復原課程'), null)
  assert.match(renderToStaticMarkup(unpaid.render()), /再重新預覽/)
}

main().catch(error => { console.error(error); process.exitCode = 1 })
