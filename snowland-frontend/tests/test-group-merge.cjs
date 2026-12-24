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
assert.equal(logic.groupMemberEvidenceLabel('current_place'), '同一原始名額（逐堂來源）')
assert.equal(logic.groupMemberEvidenceLabel('learner_profile'), '學員檔案')
assert.equal(logic.groupMemberEvidenceLabel('unknown'), '未辨識的來源證據')
const targets = [
  { id: 2, label: '第 2 組課程', eligible: true, reason: '', coach: '', same_coach_eligible: false, same_coach_reason: '兩組都還沒排定教練' },
  { id: 3, label: '第 3 組課程', eligible: false, reason: '兩組課程的人數不同，不能併組', coach: 'A', same_coach_eligible: true, same_coach_reason: '' },
]
const reservations = [
  { id: 1, course_category_name: 'QA單板', course_category_id: 5, course_type: 'QA私人課', course_type_id: 11,
    bookings: [{ id: 1, date: '2027-01-01', start_time: '09:00:00', end_time: '17:00:00', course_template_id: 21, course_template_name: 'QA全天' }] },
  { id: 2, course_category_name: 'QA單板', course_category_id: 5, course_type: 'QA私人課', course_type_id: 11,
    bookings: [{ id: 2, date: '2027-01-02', start_time: '09:00:00', end_time: '12:00:00', course_template_id: 22, course_template_name: 'QA半天' }] },
  { id: 3, course_category_name: 'QA單板', course_category_id: 5, course_type: 'QA私人課', course_type_id: 12,
    bookings: [{ id: 3, date: '2027-01-03', start_time: '09:00:00', end_time: '12:00:00', course_template_id: null }] },
]
assert.deepEqual(logic.eligibleGroupMergeTargets(targets).map(row => row.id), [2])
assert.deepEqual(logic.eligibleGroupMergeTargets(targets, 'same_coach').map(row => row.id), [3])
assert.equal(logic.groupMergeTargetReason(targets[1], 'merge'), '兩組課程的人數不同，不能併組')
assert.equal(logic.groupMergeTargetReason(targets[0], 'same_coach'), '兩組都還沒排定教練')
assert.equal(logic.groupMergeErrorMessage({ response: { data: { msg: '課程已開始' } } }), '課程已開始')
assert.match(logic.groupMergeErrorMessage(new Error('x')), /無法確認/)

const Dialog = load('components/GroupMergeDialog.tsx', {
  react: React,
  '../hooks/useAdminDialog': { useAdminDialog: () => ({ current: null }) },
  '../groupMerge': logic,
}).default
const html = renderToStaticMarkup(React.createElement(Dialog, {
  sourceLabel: '課程 #1', sourceId: 1, reservations, targets, busy: false, error: '', onConfirm() {}, onClose() {},
}))
assert.match(html, /併入同組：課程 #1/)
assert.match(html, /不能併入：兩組課程的人數不同/)
assert.match(html, /disabled=""[^>]*checked=""|checked=""[^>]*disabled=""|name="group-merge-target"[^>]*disabled/)
assert.match(html, /確認併入同組/)
assert.match(html, /只統一教練（不併組）/)
assert.match(html, /來源：課程 #1/)
assert.match(html, /QA私人課（類型 ID 11）/)
assert.match(html, /QA私人課（類型 ID 12）/)
assert.match(html, /QA全天（模板 ID 21）/)
assert.match(html, /QA半天（模板 ID 22）/)
assert.match(html, /每堂模板未記錄/)

// 切換模式：用依序回傳的 useState stub（可操作 setter）真的驗證切換、清錯誤、onConfirm(targetId, mode)。
function renderDialog({ targetId = null, mode = 'merge', error = '', testTargets = targets, onPreviewReconcile } = {}) {
  const states = [{ value: targetId, calls: [] }, { value: mode, calls: [] }]
  let index = 0
  const reactStub = { ...React, useState: () => {
    const state = states[index++ % states.length]
    return [state.value, next => { state.calls.push(next) }]
  } }
  const calls = { confirm: [], clearError: 0 }
  const Component = load('components/GroupMergeDialog.tsx', {
    react: reactStub,
    '../hooks/useAdminDialog': { useAdminDialog: () => ({ current: null }) },
    '../groupMerge': logic,
  }).default
  const element = Component({
    sourceLabel: '課程 #1', sourceId: 1, reservations, targets: testTargets, busy: false, error, onPreviewReconcile,
    onConfirm: (id, picked) => calls.confirm.push([id, picked]), onClearError: () => { calls.clearError += 1 }, onClose() {},
  })
  return { element, states, calls, html: renderToStaticMarkup(element) }
}
function findAll(node, predicate, found = []) {
  if (!node || typeof node !== 'object') return found
  if (Array.isArray(node)) { node.forEach(child => findAll(child, predicate, found)); return found }
  if (node.props) {
    if (predicate(node)) found.push(node)
    findAll(node.props.children, predicate, found)
  }
  return found
}
const textOf = node => [].concat(node.props.children).flat(Infinity).filter(x => typeof x === 'string').join('')

const sameCoach = renderDialog({ mode: 'same_coach', targetId: 3, error: '上一個模式的錯誤' })
assert.match(sameCoach.html, /只統一教練：課程 #1/)
assert.doesNotMatch(sameCoach.html, /併入同組：課程 #1/)
assert.match(sameCoach.html, /確認統一教練/)
assert.match(sameCoach.html, /不能統一教練：兩組都還沒排定教練/)
assert.doesNotMatch(sameCoach.html, /不能統一教練：兩組課程的人數不同/)
assert.doesNotMatch(sameCoach.html, /類型 ID|各堂模板/)
assert.match(logic.SAME_COACH_CONFIRM_LINES.join(''), /人數、金額、學員與堂次完全不變/)
assert.match(renderDialog({ mode: 'merge' }).html, /併入同組：課程 #1/)

// 點「只統一教練」：mode 設為 same_coach、已選目標清空、外層錯誤被清掉。
const merge = renderDialog({ mode: 'merge', targetId: 2 })
const switchButton = findAll(merge.element, node => node.type === 'button' && textOf(node) === '只統一教練（不併組）')[0]
assert.ok(switchButton, 'mode switch button exists')
switchButton.props.onClick()
assert.deepEqual(merge.states[1].calls, ['same_coach'])
assert.deepEqual(merge.states[0].calls, [null])
assert.equal(merge.calls.clearError, 1)

// 確認：把選中的目標與目前模式一起交給 onConfirm。
const confirmOf = (view, label) => findAll(view.element, node => node.type === 'button' && textOf(node) === label)[0]
confirmOf(sameCoach, '確認統一教練').props.onClick()
assert.deepEqual(sameCoach.calls.confirm, [[3, 'same_coach']])
confirmOf(merge, '確認併入同組').props.onClick()
assert.deepEqual(merge.calls.confirm, [[2, 'merge']])
assert.equal(confirmOf(renderDialog(), '確認併入同組').props.disabled, true)

// Source guard: user-triggered only, no auto fetch/retry for the merge flow.
const page = fs.readFileSync(path.join(__dirname, '../src/admin/pages/OrdersPage.tsx'), 'utf8')
assert.match(page, /openGroupMerge = useMutation/)
assert.match(page, /confirmGroupMerge = useMutation/)
assert.match(page, /mergeOrderGroups\(order\.id, sourceId, targetId, mode\)/)
assert.match(page, /onClearError=\{\(\) => setGroupMerge\(current => current && \{ \.\.\.current, preview: undefined, error: '' \}\)\}/)
const reconcileTarget = { id: 4, label: '第 4 組課程', eligible: false, reason: '兩組課程都有學員資料', coach: '', reconcile_required: true }
let opened = null
const reconcileDialog = renderDialog({ testTargets: [reconcileTarget], onPreviewReconcile: id => { opened = id } })
const openReconcile = findAll(reconcileDialog.element, node => node.type === 'button' && textOf(node) === '核對學員')[0]
assert.ok(openReconcile)
openReconcile.props.onClick()
assert.equal(opened, 4)
assert.match(reconcileDialog.html, /核對學員/)

const review = { id: 1, name: 'QA', insurance_status: 'insured', insurance_completed: true, waiver_completed: true }
const preview = { token: 'test', groups: [
  { reservation_id: 1, dates: ['2027-01-01'], members: [review] },
  { reservation_id: 4, dates: ['2027-01-02'], members: [{ ...review, id: 2, insurance_status: 'pending', insurance_completed: false, waiver_completed: false }] },
], pairs: [{ source_member_id: 1, target_member_id: 2, evidence_kind: 'learner_profile' }] }
let checked = []
let confirmedPairs
function renderPanel() {
  const Panel = load('components/GroupMemberReconcilePanel.tsx', {
    react: { ...React, useState: () => [checked, update => { checked = update(checked) }] }, '../groupMerge': logic,
  }).default
  return Panel({ preview, busy: false, onConfirm: pairs => { confirmedPairs = pairs }, onPreview() {} })
}
const unconfirmed = renderPanel()
assert.match(renderToStaticMarkup(unconfirmed), /2027-01-01/)
assert.match(renderToStaticMarkup(unconfirmed), /2027-01-02/)
assert.equal(findAll(unconfirmed, node => node.type === 'button' && textOf(node) === '確認配對並併組')[0].props.disabled, true)
findAll(unconfirmed, node => node.type === 'input' && node.props.type === 'checkbox')[0].props.onChange({ target: { checked: true } })
const confirmReconcile = findAll(renderPanel(), node => node.type === 'button' && textOf(node) === '確認配對並併組')[0]
assert.equal(confirmReconcile.props.disabled, false)
confirmReconcile.props.onClick()
assert.deepEqual(JSON.parse(JSON.stringify(confirmedPairs)), [{ source_member_id: 1, target_member_id: 2 }])
console.log('group merge tests passed')
