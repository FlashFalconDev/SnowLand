const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')
const loadSiteLocale = require('./helpers/site-locale-harness.cjs')

const source = fs.readFileSync(path.join(__dirname, '../src/admin/components/OrderRevisionReason.tsx'), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText

const prefix = '依目前堂次拆組／代班'
const audit = {
  restored_original_group: false,
  source_reservation_id: 9101,
  new_reservation_id: 9102,
  retained_booking_ids: [8101, 8102],
  moved_booking_ids: [8103],
  old_coach_id: 7101,
  new_coach_id: 7102,
}
const reason = (fields = {}) => prefix + ' ' + JSON.stringify({ ...audit, ...fields })

function renderReason(locale, value) {
  const exports = {}
  const siteLocale = loadSiteLocale(React, locale)
  vm.runInNewContext(compiled, {
    exports,
    require: name => name === '../../contexts/SiteLocale' ? siteLocale : require(name),
  })
  return renderToStaticMarkup(React.createElement(exports.default, { reason: value }))
}

const chinese = renderReason('zh-Hant', reason())
assert.match(chinese, /原組保留 2 堂，1 堂移到新組/)
assert.match(chinese, /已調整移出堂次的教練/)
assert.doesNotMatch(chinese, /[{}]|_id|8103|7102/)

const english = renderReason('en', reason({ restored_original_group: true, new_coach_id: 7101 }))
assert.match(english, /kept 2 in the current group and moved 1 back to their previous group/)
assert.doesNotMatch(english, /Changed the instructor|[{}]|_id/)

const japanese = renderReason('ja', reason())
assert.match(japanese, /現グループに 2 コマを残し、新しいグループに 1 コマを移動/)
assert.match(japanese, /担当講師を変更/)
assert.doesNotMatch(japanese, /[{}]|_id/)

assert.equal(renderReason('zh-Hant', prefix + ' {"old_coach_id":'), '按堂拆組／代班')
assert.equal(renderReason('en', prefix + ' null'), 'Split lessons or changed instructor')
assert.equal(renderReason('zh-Hant', '客人要求改日期'), '客人要求改日期')

const ordersPage = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
assert.match(ordersPage, /<OrderRevisionReason reason={revision\.change_type/)
