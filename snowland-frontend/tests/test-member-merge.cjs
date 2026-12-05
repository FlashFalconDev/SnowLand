const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { renderToStaticMarkup } = require('react-dom/server')

function load(file, imports = {}) {
  const source = fs.readFileSync(path.join(__dirname, '../src/admin', file), 'utf8')
  const compiled = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText
  const exports = {}
  vm.runInNewContext(compiled, { React, exports, require: name => imports[name] })
  return exports
}

const { hasAdminPermission } = load('permissions.ts')
const operator = { is_manager: true, role: 'hq_admin', can_view_all_campuses: true, permissions: ['member_merge'] }
assert.equal(hasAdminPermission(operator, 'member_merge'), true)
for (const user of [
  { ...operator, permissions: ['member_directory'] },
  { ...operator, is_superuser: true, permissions: [] },
  { ...operator, role: 'campus_manager' },
  { ...operator, can_view_all_campuses: false },
]) assert.equal(hasAdminPermission(user, 'member_merge'), false)

const from = { id: 9, name: 'QA 會員', email: 'source@example.test' }
const to = { id: 10, name: 'QA 會員', email: 'target@example.test' }
const preview = {
  accounts: [from, to], orders: [{ pk: 12, order_number: 'QA-ORDER-12', is_deleted: true }],
  counts: { orders: 1, payments: 1 }, conflicts: [], retired_referral_code: true, preview_token: 'preview',
}

function panel(state, confirmError) {
  const calls = []
  const { default: Component } = load('components/MemberMergePanel.tsx', {
    react: { useState: () => [state.shift(), () => {}] },
    axios: { isAxiosError: error => error.isAxiosError === true },
    '../api/customers': {
      async previewMemberMerge(...args) { calls.push(['preview', ...args]); return preview },
      async confirmMemberMerge(...args) {
        calls.push(['confirm', ...args])
        if (confirmError) throw confirmError
      },
    },
  })
  const tree = Component({ customer: from, targets: [to], onBusy() {}, onCancel() {},
    onMerged: id => calls.push(['completed', id]),
    onRefreshCustomers: () => calls.push(['refresh customers']),
  })
  function find(node, type, label) {
    if (!node) return
    if (node.type === type && node.props.children === label) return node.props
    for (const child of React.Children.toArray(node.props?.children)) {
      const match = find(child, type, label)
      if (match) return match
    }
  }
  return { html: renderToStaticMarkup(tree), button: label => find(tree, 'button', label), calls }
}

async function main() {
  const empty = panel(['', null, null, false, false, ''])
  assert.equal(empty.button('預覽移轉資料').disabled, true)
  assert.equal(empty.button('確認合併'), undefined)
  const selected = panel(['target', 10, null, false, false, ''])
  selected.button('預覽移轉資料').onClick()
  assert.deepEqual(selected.calls, [['preview', 9, 10]])

  const ready = panel(['', 10, preview, false, false, ''])
  const emailWarning = /來源信箱合併後無法用密碼或 Google 登入、無法重新註冊、申請重設密碼不會寄信（客人畫面仍顯示已收到）、含此信箱的訂單匯入會被拒。請先通知會員改用保留信箱。/
  assert.doesNotMatch(ready.html, /QA-ORDER-12/)
  assert.match(ready.html, /付款紀錄 1 筆/)
  assert.match(ready.html, /來源推薦碼將停用/)
  assert.match(ready.html, /來源信箱：source@example\.test/)
  assert.match(ready.html, /保留信箱：target@example\.test/)
  assert.match(ready.html, emailWarning)
  assert.match(ready.html, /已通知或將通知會員改用保留信箱/)
  assert.equal(ready.button('確認合併').disabled, true)
  for (const email of [from.email, from.email.toUpperCase()]) {
    const duplicate = {
      ...preview, accounts: [from, { ...to, email }], conflicts: ['保留帳號的信箱重複'], preview_token: null,
    }
    const sameEmail = panel(['', 10, duplicate, false, false, ''])
    assert.match(sameEmail.html, /保留帳號的信箱重複/)
    assert.doesNotMatch(sameEmail.html, /來源信箱：|保留信箱：|請先通知會員改用保留信箱/)
    assert.doesNotMatch(sameEmail.html, emailWarning)
    assert.equal(sameEmail.button('確認合併'), undefined)
  }
  const blocked = panel(['', 10, { ...preview, conflicts: ['付款待對帳'], preview_token: null }, false, false, ''])
  assert.match(blocked.html, /目前無法合併.*付款待對帳/)
  assert.equal(blocked.button('確認合併'), undefined)
  const busy = panel(['', 10, preview, true, true, ''])
  assert.equal(busy.button('確認合併').disabled, true)
  assert.equal(busy.button('取消合併').disabled, true)

  for (const [confirmError, followUp] of [
    [undefined, [['completed', 10]]],
    [{ isAxiosError: true, response: { status: 409 } }, []],
    [{ isAxiosError: true }, [['refresh customers']]],
  ]) {
    const checked = panel(['', 10, preview, true, false, ''], confirmError)
    checked.button('確認合併').onClick()
    await new Promise(resolve => setImmediate(resolve))
    assert.deepEqual(checked.calls, [['confirm', 9, 10, 'preview'], ...followUp])
  }
}

main().catch(error => { console.error(error); process.exit(1) })
