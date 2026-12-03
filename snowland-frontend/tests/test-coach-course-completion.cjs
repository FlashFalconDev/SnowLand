const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const src = file => fs.readFileSync(path.join(__dirname, '../src/admin', file), 'utf8')
const operations = src('pages/OperationsHubPage.tsx')
const controls = operations.slice(operations.indexOf('function CoachCourseCompletionPanel('), operations.indexOf('function CourseFileUploader('))
const compile = (code, fileName) => ts.transpileModule(code, { fileName, compilerOptions: {
  jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
} }).outputText

const session = { id: 7, date: '2026-12-01', start_time: '09:00:00', end_time: '11:00:00' }
const member = {
  id: null, booking: session.id, member: 19, course_date: session.date, can_edit_assessment: true,
  member_name: 'QA 學員', coach_notes: '已練習煞車', self_assessment: {},
}
const ready = { reservation_id: 1, order_number: 'QA-ready', sessions: [session], evaluations: [member], completed: false, blocked_reason: '' }
const future = { ...ready, reservation_id: 2, order_number: 'QA-future', sessions: [{ ...session, date: '2026-12-04' }], evaluations: [], blocked_reason: '還有課程尚未結束，不能標記完課' }
const cancelled = { ...ready, reservation_id: 3, order_number: 'QA-cancelled', evaluations: [], blocked_reason: '此課程已取消，無法確認完課' }
const completed = { ...ready, reservation_id: 4, order_number: 'QA-completed', evaluations: [], completed: true }

function harness(rows, pending = false) {
  const requests = []
  const mutations = []
  const context = vm.createContext({
    exports: {}, React, inputClass: '', PRIMARY: '#8b5cf6',
    require: () => ({ default: {
      get: async (...args) => { requests.push(['get', ...args]); return { data: { list: rows } } },
      patch: async (...args) => { requests.push(['patch', ...args]); return { msg: '課程已完成' } },
    } }),
    useQuery: () => ({ data: rows }),
    useState: initial => [typeof initial === 'boolean' ? true : initial, () => {}],
    useQueryClient: () => ({ invalidateQueries() {} }),
    useNotification: () => ({ success() {}, error() {} }),
    useMutation: options => {
      const result = { isPending: pending, variables: ready.reservation_id, mutate: options.mutationFn }
      mutations.push(options)
      return result
    },
    learningProgressFromText: () => ({}), learningProgressToText: () => '',
    Field: ({ children }) => children, Save: () => null, Loader2: () => null,
  })
  vm.runInContext(compile(src('api/operations.ts'), 'operations.ts'), context)
  Object.assign(context, context.exports)
  vm.runInContext(compile(controls, 'evaluation.tsx'), context)
  return { context, requests, mutations }
}

function find(node, predicate) {
  if (!React.isValidElement(node)) return
  if (predicate(node)) return node
  return React.Children.toArray(node.props.children).map(child => find(child, predicate)).find(Boolean)
}

async function main() {
  const { context, requests, mutations } = harness([ready, future, cancelled, completed])
  const panel = context.CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '' })
  const html = renderToStaticMarkup(panel)
  assert.match(html, /課程完課確認/)
  assert.match(html, /還有課程尚未結束/)
  assert.match(html, /此課程已取消/)
  assert.match(html, /已確認完課/)
  const renderedRow = course => find(panel, node => node.type === 'section' && find(
    node.props.children[0],
    child => child.type === 'h4' && React.Children.toArray(child.props.children).includes(course.order_number),
  ))
  const button = course => find(renderedRow(course), node => node.type === 'button')
  assert.equal(button(ready).props.disabled, false)
  assert.equal(button(future).props.disabled, true)
  assert.equal(button(cancelled).props.disabled, true)
  assert.equal(button(completed), undefined)
  assert.match(html, /送出評量/)
  await mutations.at(-1).mutationFn()
  assert.equal(requests.length, 1)
  assert.equal(requests[0][1], '/coach/evaluations/lesson-assessment/7/19/')
  assert.ok(requests[0][2].completed_at)
  assert.equal(requests[0][2].reservation_id, undefined)
  await button(ready).props.onClick()
  assert.equal(requests[1][1], '/coach/evaluations/course-completion/')
  assert.equal(requests[1][2].reservation_id, ready.reservation_id)

  const saving = harness([ready], true).context.CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '' })
  const savingButton = find(saving, node => node.type === 'button')
  assert.equal(savingButton.props.disabled, true)
  assert.equal(savingButton.props.children, '處理中…')
  assert.match(src('pages/OrdersPage.tsx'), /canComplete &&[\s\S]*?completeCourse\.mutate\(r\.id\)[\s\S]*?標記課程完成/)
  assert.match(src('api/orders.ts'), /\/orders\/\$\{orderId\}\/complete-course\//)
}

main().catch(error => { console.error(error); process.exitCode = 1 })
