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

const session = { id: 7, date: '2026-12-01', start_time: '09:00:00', end_time: '11:00:00', can_save_draft: true }
const member = {
  id: null, booking: session.id, member: 19, course_date: session.date, can_edit_assessment: true,
  member_name: 'QA 學員', coach_notes: '已練習煞車', self_assessment: {},
}
const ready = { reservation_id: 1, order_number: 'QA-ready', sessions: [session], evaluations: [member], completed: false, blocked_reason: '' }
const waitingForEnd = '還有課程尚未結束，不能標記完課'
const future = { ...ready, reservation_id: 2, order_number: 'QA-future', sessions: [{
  ...session, date: '2026-12-04', can_save_draft: false, draft_blocked_reason: '課程尚未開始，還不能填寫評量',
}], evaluations: [], blocked_reason: waitingForEnd }
const cancelled = { ...ready, reservation_id: 3, order_number: 'QA-cancelled', evaluations: [], blocked_reason: '此課程已取消，無法確認完課' }
const completed = { ...ready, reservation_id: 4, order_number: 'QA-completed', evaluations: [], completed: true }
const started = { ...ready, reservation_id: 5, order_number: 'QA-started', blocked_reason: waitingForEnd }

function harness(rows, pending = false) {
  const requests = []
  const state = []
  let hook = 0
  let queryOptions
  const context = vm.createContext({
    exports: {}, React, inputClass: '', PRIMARY: '#8b5cf6',
    require: () => ({ default: {
      get: async (...args) => { requests.push(['get', ...args]); return { data: { list: rows } } },
      patch: async (...args) => { requests.push(['patch', ...args]); return { msg: '課程已完成' } },
    } }),
    useQuery: options => { queryOptions = options; return { data: rows } },
    useState: initial => {
      const index = hook++
      if (!(index in state)) state[index] = initial
      return [state[index], next => { state[index] = next }]
    },
    useQueryClient: () => ({ invalidateQueries() {} }),
    useNotification: () => ({ success() {}, error() {} }),
    useMutation: options => ({
      isPending: pending,
      variables: ready.reservation_id,
      mutate: async input => {
        const result = await options.mutationFn(input)
        await options.onSuccess?.(result, input)
      },
    }),
    learningProgressFromText: () => ({}), learningProgressToText: () => '',
    Field: ({ children }) => children, Save: () => null, Loader2: () => null,
  })
  vm.runInContext(compile(src('api/operations.ts'), 'operations.ts'), context)
  Object.assign(context, context.exports)
  vm.runInContext(compile(controls, 'evaluation.tsx'), context)
  return {
    context, requests, queryOptions: () => queryOptions,
    renderCard: props => { hook = 0; return context.EvaluationCard(props) },
  }
}

function find(node, predicate) {
  if (!React.isValidElement(node)) return
  if (predicate(node)) return node
  return React.Children.toArray(node.props.children).map(child => find(child, predicate)).find(Boolean)
}

async function main() {
  const { context, requests, queryOptions } = harness([ready, future, cancelled, completed, started])
  const panel = context.CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '' })
  const html = renderToStaticMarkup(panel)
  assert.match(html, /課程完課確認/)
  assert.match(html, /還有課程尚未結束/)
  assert.match(html, /課程尚未開始，還不能填寫評量/)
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
  assert.equal(button(started).props.disabled, true)
  assert.equal(find(renderedRow(future), node => node.type === context.EvaluationCard), undefined)
  assert.equal(queryOptions().refetchOnMount, 'always')
  assert.equal(queryOptions().refetchOnWindowFocus, 'always')
  assert.equal(queryOptions().refetchInterval({ state: { data: [started] } }), 15_000)
  assert.equal(queryOptions().refetchInterval({ state: { data: [ready] } }), false)
  await button(ready).props.onClick()
  assert.equal(requests.length, 1)
  assert.equal(requests[0][1], '/coach/evaluations/course-completion/')
  assert.equal(requests[0][2].reservation_id, ready.reservation_id)

  const editor = harness([started])
  const byLabel = (tree, label) => find(tree, node => node.type === 'button'
    && React.Children.toArray(node.props.children).includes(label))
  const render = canSubmit => editor.renderCard({ row: member, coachView: true, pendingCourseCanSubmit: canSubmit })
  byLabel(render(false), '填寫評量').props.onClick()
  const early = render(false)
  assert.equal(byLabel(early, '送出評量'), undefined)
  assert.doesNotMatch(renderToStaticMarkup(early), /照片或影片網址/)
  const draftButton = byLabel(early, '儲存草稿')
  assert.equal(draftButton.props.disabled, false)
  await draftButton.props.onClick()
  assert.deepEqual(editor.requests.map(([method, url]) => [method, url]), [
    ['patch', '/coach/evaluations/lesson-assessment/7/19/'],
  ])
  const draft = editor.requests[0][2]
  assert.equal(draft.coach_notes, member.coach_notes)
  assert.equal(Object.hasOwn(draft, 'completed_at'), false)
  assert.equal(Object.hasOwn(draft, 'new_media'), false)
  assert.match(renderToStaticMarkup(render(false)), /草稿已儲存，整組課程結束後才能送出。/)
  const send = byLabel(render(true), '送出評量')
  assert.equal(send.props.disabled, false)
  await send.props.onClick()
  assert.equal(editor.requests[1][1], '/coach/evaluations/lesson-assessment/7/19/')
  assert.ok(editor.requests[1][2].completed_at)

  const saving = harness([ready], true).context.CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '' })
  const savingButton = find(saving, node => node.type === 'button')
  assert.equal(savingButton.props.disabled, true)
  assert.equal(savingButton.props.children, '處理中…')
  assert.match(src('pages/OrdersPage.tsx'), /canComplete &&[\s\S]*?completeCourse\.mutate\(r\.id\)[\s\S]*?標記課程完成/)
  assert.match(src('api/orders.ts'), /\/orders\/\$\{orderId\}\/complete-course\//)
}

main().catch(error => { console.error(error); process.exitCode = 1 })
