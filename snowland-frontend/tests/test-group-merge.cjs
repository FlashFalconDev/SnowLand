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

const logic = load('groupMerge.ts')
const targets = [
  { id: 2, label: '第 2 組課程', eligible: true, reason: '', coach: '' },
  { id: 3, label: '第 3 組課程', eligible: false, reason: '兩組課程的人數不同，不能併組', coach: 'A' },
]
assert.deepEqual(logic.eligibleGroupMergeTargets(targets).map(row => row.id), [2])
assert.equal(logic.groupMergeErrorMessage({ response: { data: { msg: '課程已開始' } } }), '課程已開始')
assert.match(logic.groupMergeErrorMessage(new Error('x')), /無法確認/)

const Dialog = load('components/GroupMergeDialog.tsx', {
  react: React,
  '../hooks/useAdminDialog': { useAdminDialog: () => ({ current: null }) },
  '../groupMerge': logic,
}).default
const html = renderToStaticMarkup(React.createElement(Dialog, {
  sourceLabel: '課程 #1', targets, busy: false, error: '', onConfirm() {}, onClose() {},
}))
assert.match(html, /併入同組：課程 #1/)
assert.match(html, /不能併入：兩組課程的人數不同/)
assert.match(html, /disabled=""[^>]*checked=""|checked=""[^>]*disabled=""|name="group-merge-target"[^>]*disabled/)
assert.match(html, /確認併入同組/)

// Source guard: user-triggered only, no auto fetch/retry for the merge flow.
const page = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
assert.match(page, /openGroupMerge = useMutation/)
assert.match(page, /confirmGroupMerge = useMutation/)
console.log('group merge tests passed')
