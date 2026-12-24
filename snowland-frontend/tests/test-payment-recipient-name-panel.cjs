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
console.log('payment recipient name panel ok')
