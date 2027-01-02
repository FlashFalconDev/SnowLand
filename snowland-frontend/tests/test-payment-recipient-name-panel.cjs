const assert = require('node:assert/strict')
const fs = require('node:fs'), path = require('node:path')
const root = path.resolve(__dirname, '..')
const panel = fs.readFileSync(path.join(root, 'src/admin/components/PaymentRecipientNamePanel.tsx'), 'utf8')
const orders = fs.readFileSync(path.join(root, 'src/admin/pages/OrdersPage.tsx'), 'utf8')

// Shows the exact name and the computed address (with its source) before anything can be confirmed.
assert.ok(panel.includes('{data.name ||') && panel.includes('{data.address ||') && panel.includes('data.address_source'))
// Never preselected or carried over: the checkbox is bound to the name|address on screen and starts empty.
assert.match(panel, /useState\(''\)/)
assert.match(panel, /const ticked = !!data && checked === token/)
assert.match(panel, /disabled=\{!ticked \|\| confirm\.isPending\}/)
// The server gets exactly what was displayed, plus an explicit flag; a failed (stale) confirm clears the box.
assert.match(panel, /\{ name: shown\.name, address: shown\.address, version: shown\.version, confirm: true \}/)
// The box is bound to the recipient version too, so a reload that shows the same text for a different account clears it.
assert.ok(panel.includes('${data.name}|${data.address}|${data.version}'))
assert.match(panel, /onError: \(\) => \{ setChecked\(''\)/)
// Withdrawal and reconfirmation notice exist; only edit-capable staff on real orders see it.
assert.ok(panel.includes('撤銷確認') && panel.includes('先前的確認已失效'))
assert.match(orders, /\{canEdit && !order\.is_test && !editing && <PaymentRecipientNamePanel /)
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { renderToStaticMarkup } = require('react-dom/server')
const compiled = ts.transpileModule(panel, {
  compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS },
}).outputText
function renderPanel(data, status = {}) {
  const idle = { isPending: false, isError: false, mutate() {} }
  const module = { exports: {} }
  vm.runInNewContext(compiled, {
    exports: module.exports,
    localStorage: { getItem: () => null },
    require(name) {
      if (name === 'react') return { useState: initial => [initial, () => {}] }
      if (name === 'react/jsx-runtime') return require(name)
      if (name === '@tanstack/react-query') return {
        useQuery: () => ({ data, ...status }),
        useMutation: () => idle,
        useQueryClient: () => ({}),
      }
      if (name === '@/utils/tenant') return { currentClientCode: () => 'test', campusScopeKey: () => 'campus' }
      if (name === '../api/axios') return {}
      throw Error(name)
    },
  })
  return renderToStaticMarkup(React.createElement(module.exports.PaymentRecipientNamePanel, { orderId: 42 }))
}

const pending = { name: '示範學員', address: 'student@example.test', can_confirm: true, confirmed: false, version: 'v1' }
const unconfirmed = renderPanel(pending)
const collapsedSummary = /<details><summary[^>]*>付款完成信要寫收件人姓名嗎？不選也會寄<\/summary>/
assert.match(unconfirmed, collapsedSummary)
assert.ok(unconfirmed.includes('示範學員') && unconfirmed.includes('student@example.test'))
assert.ok(unconfirmed.includes('確認收件人姓名'), 'The original selection controls remain in the disclosure')
const needsReconfirmation = renderPanel({ ...pending, needs_reconfirm: true })
assert.match(needsReconfirmation, collapsedSummary)
assert.match(needsReconfirmation, /<\/summary>.*先前的確認已失效/)

const confirmed = renderPanel({ ...pending, confirmed: true })
assert.doesNotMatch(confirmed, /<summary/)
assert.ok(confirmed.includes('已確認') && confirmed.includes('撤銷確認'))
const unavailable = renderPanel({ ...pending, address: '', can_confirm: false })
assert.doesNotMatch(unavailable, /<summary/)
assert.ok(unavailable.includes('目前沒有可確認的姓名或有效收件地址'))
assert.doesNotMatch(renderPanel(undefined, { isLoading: true }), /<summary/)
const failed = renderPanel(pending, { isError: true })
assert.doesNotMatch(failed, /<summary/)
assert.ok(failed.includes('無法讀取本單的收件人資料'))
console.log('payment recipient name panel ok')
