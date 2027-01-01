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

const session = { id: 7, date: '2026-12-01', start_time: '09:00:00', end_time: '11:00:00', can_save_draft: true, teaching_content: '', has_private_photo: false }
const member = {
  id: null, booking: session.id, member: 19, course_date: session.date, can_edit_assessment: true,
  member_name: 'QA 學員', coach_notes: '已練習煞車', self_assessment: {},
}
const ready = { reservation_id: 1, order_number: 'QA-ready', sessions: [session], evaluations: [member], completed: false, blocked_reason: '',
  completion_evidence_mode: 'evidence' }
const waitingForEnd = '還有課程尚未結束，不能標記完課'
const future = { ...ready, reservation_id: 2, order_number: 'QA-future', sessions: [{
  ...session, date: '2026-12-04', can_save_draft: false, draft_blocked_reason: '課程尚未開始，還不能填寫評量',
}], evaluations: [], blocked_reason: waitingForEnd }
const cancelled = { ...ready, reservation_id: 3, order_number: 'QA-cancelled', sessions: [{
  ...session, can_save_draft: false, draft_blocked_reason: '此課程已取消，無法填寫評量',
}], evaluations: [], blocked_reason: '此課程已取消，無法確認完課' }
const completed = { ...ready, reservation_id: 4, order_number: 'QA-completed', evaluations: [], completed: true, completion_evidence_mode: null }
const started = { ...ready, reservation_id: 5, order_number: 'QA-started', blocked_reason: waitingForEnd }
const incomplete = { ...ready, reservation_id: 6, order_number: 'QA-incomplete', sessions: [{
  ...session, completion_missing: ['當次教學內容', '本堂私有照片'],
}] }

function harness(rows, pending = false, patchError) {
  const requests = []
  const invalidations = []
  const errors = []
  const timers = new Map()
  const state = []
  let refetches = 0
  let now = Date.parse('2026-12-01T09:00:00+08:00')
  let hook = 0
  let queryOptions
  let cleanup
  const context = vm.createContext({
    exports: {}, React, inputClass: '', PRIMARY: '#8b5cf6',
    Date: class extends Date { static now() { return now } },
    window: {
      setTimeout: (callback, delay) => {
        const id = Symbol()
        timers.set(id, { callback, delay })
        return id
      },
      clearTimeout: id => timers.delete(id),
    },
    require: () => ({ default: {
      get: async (...args) => { requests.push(['get', ...args]); return { data: { list: rows } } },
      patch: async (...args) => {
        requests.push(['patch', ...args])
        if (patchError) throw patchError
        return { msg: '課程已完成' }
      },
    } }),
    useQuery: options => { queryOptions = options; return { data: rows, refetch: () => { refetches++ } } },
    useEffect: effect => { cleanup = effect() },
    useState: initial => {
      const index = hook++
      if (!(index in state)) state[index] = initial
      return [state[index], next => { state[index] = next }]
    },
    useQueryClient: () => ({ invalidateQueries: ({ queryKey }) => { invalidations.push(queryKey.join('/')) } }),
    useNotification: () => ({ success() {}, error: message => { errors.push(message) } }),
    useMutation: options => ({
      isPending: pending,
      variables: ready.reservation_id,
      mutate: async input => {
        try {
          const result = await options.mutationFn(input)
          await options.onSuccess?.(result, input)
        } catch (error) {
          if (!options.onError) throw error
          await options.onError(error)
        }
      },
    }),
    learningProgressFromText: content => content ? { 練習: content } : {},
    learningProgressToText: progress => progress.練習 || '',
    Field: ({ children }) => children, Save: () => null, Loader2: () => null,
    completionEvidenceLabels: { legacy: '沿用原完課方式', evidence: '完課需各堂教學內容、至少一張照片及適用評量' },
    LessonTeachingContent: () => React.createElement('div', { 'aria-label': '本堂教學內容' }),
    ScopedLessonTeachingContent: () => null,
    Link: ({ children, to }) => React.createElement('a', { href: to }, children),
  })
  vm.runInContext(compile(src('api/operations.ts'), 'operations.ts'), context)
  Object.assign(context, context.exports)
  vm.runInContext(compile(controls, 'evaluation.tsx'), context)
  return {
    context, requests, invalidations, errors, timers, queryOptions: () => queryOptions,
    clearEffect: () => cleanup?.(), refetches: () => refetches,
    advance: delay => { now += delay },
    renderCard: props => { hook = 0; return context.EvaluationCard(props) },
  }
}

function renderScopedTeachingContent(query) {
  const context = {
    exports: {}, React, require: key => key === '@tanstack/react-query' ? { useQuery: () => query } : {},
  }
  vm.runInNewContext(compile(src('components/LessonTeachingContent.tsx'), 'lesson-content.tsx'), context)
  return context.exports.ScopedLessonTeachingContent({ client: 'snowland', booking: session.id, coachView: false })
}

assert.equal(renderScopedTeachingContent({ isPending: true }), null)
assert.equal(renderScopedTeachingContent({ isError: true }), null)
const archivedContent = { teaching_content: 'QA 尚未啟用', can_edit: false, evidence_required: false }
assert.equal(renderScopedTeachingContent({ data: archivedContent }), null)
assert.equal(renderScopedTeachingContent({ data: { ...archivedContent, completion_enabled: true } }).props.initial,
  archivedContent.teaching_content)

function find(node, predicate) {
  if (!React.isValidElement(node)) return
  if (predicate(node)) return node
  return React.Children.toArray(node.props.children).map(child => find(child, predicate)).find(Boolean)
}

async function main() {
  const clock = harness([ready, future, cancelled, completed, started, incomplete])
  const { context, requests, queryOptions } = clock
  const panel = context.CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '',
    evaluationsUrl: '/snowland/console/my/evaluations' })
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
  assert.equal(button(incomplete).props.disabled, true)
  assert.match(renderToStaticMarkup(renderedRow(incomplete)), /2026-12-01 09:00 缺少當次教學內容、本堂私有照片/)
  assert.equal(find(renderedRow(future), node => node.type === context.EvaluationCard), undefined)
  const lessonEntrances = course => find(renderedRow(course), node => node.type === 'details')
  const startEntrance = lessonEntrances(started)
  assert.match(renderToStaticMarkup(startEntrance), /開始課程/)
  assert.match(renderToStaticMarkup(startEntrance), /本堂教學內容，評語可以留白。課後請準備本堂的私有照片，影片選填/)
  assert.match(renderToStaticMarkup(startEntrance), /本堂尚缺至少一張私有照片/)
  assert.match(renderToStaticMarkup(startEntrance), /href="\/snowland\/console\/my\/evaluations\?booking=7"/)
  assert.equal(find(startEntrance, node => node.type === context.EvaluationCard).props.initiallyEditing, true)
  assert.equal(lessonEntrances(future), undefined)
  assert.equal(lessonEntrances(cancelled), undefined)
  assert.equal(lessonEntrances(completed), undefined)
  assert.equal(queryOptions().refetchOnMount, undefined)
  assert.equal(queryOptions().refetchOnWindowFocus, undefined)
  assert.equal(queryOptions().refetchInterval, undefined)
  assert.equal(clock.timers.size, 0)
  const refresh = find(panel, node => node.type === 'button'
    && React.Children.toArray(node.props.children).includes('重新整理'))
  assert.ok(refresh)
  assert.equal(clock.refetches(), 0)
  refresh.props.onClick()
  assert.equal(clock.refetches(), 1)
  const beforeStart = harness([future])
  beforeStart.context.CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '' })
  assert.equal(beforeStart.timers.size, 0)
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
  const notes = find(render(false), node => node.type === 'textarea' && node.props.value === member.coach_notes)
  notes.props.onChange({ target: { value: '草稿改字' } })
  const edited = renderToStaticMarkup(render(false))
  assert.match(edited, /有未儲存的變更/)
  assert.doesNotMatch(edited, /草稿已儲存/)
  byLabel(render(false), '收起').props.onClick()
  assert.match(renderToStaticMarkup(render(false)), /已有草稿/)
  const reloaded = harness([started]).renderCard({
    row: { ...member, is_coach_draft: true }, coachView: true, pendingCourseCanSubmit: false,
  })
  assert.match(renderToStaticMarkup(reloaded), /已有草稿/)
  assert.doesNotMatch(renderToStaticMarkup(reloaded), /待填寫/)
  byLabel(render(false), '填寫評量').props.onClick()
  const send = byLabel(render(true), '送出評量')
  assert.equal(send.props.disabled, false)
  await send.props.onClick()
  assert.equal(editor.requests[1][1], '/coach/evaluations/lesson-assessment/7/19/')
  assert.ok(editor.requests[1][2].completed_at)

  const secondSession = { ...session, id: 8, start_time: '13:00:00', end_time: '15:00:00', has_private_photo: true }
  const secondDraft = { ...member, booking: 8, member: 20, member_name: 'QA 第二堂', coach_notes: '',
    learning_progress: { 練習: '煞車' }, is_coach_draft: true }
  const multi = harness([{ ...started, sessions: [session, secondSession], evaluations: [member, secondDraft] }])
  const multiPanel = multi.context.CoachCourseCompletionPanel({ client: 'snowland', booking: '8', date: '' })
  const multiHtml = renderToStaticMarkup(multiPanel)
  assert.match(multiHtml, /13:00–15:00/)
  assert.match(multiHtml, /繼續填寫評量/)
  assert.match(multiHtml, /本堂已有私有照片/)
  assert.doesNotMatch(multiHtml, /本堂尚缺至少一張私有照片/)
  assert.doesNotMatch(multiHtml, /09:00–11:00/)
  const { teaching_content: _content, has_private_photo: _photo, ...legacySession } = session
  const legacy = harness([{ ...ready, completion_evidence_mode: 'legacy', sessions: [legacySession] }])
  const legacyHtml = renderToStaticMarkup(legacy.context.CoachCourseCompletionPanel({ client: 'snowland', booking: '7', date: '' }))
  assert.match(legacyHtml, /沿用原完課方式/)
  assert.doesNotMatch(legacyHtml, /本堂教學內容|尚缺至少一張私有照片/)
  const { completion_evidence_mode: _mode, ...original } = { ...ready, sessions: [legacySession] }
  const originalHtml = renderToStaticMarkup(harness([original]).context
    .CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '' }))
  assert.match(originalHtml, /2026-12-01 09:00–11:00/)
  assert.doesNotMatch(originalHtml, /<details|開始課程|沿用原完課方式/)
  const optionalComment = harness([ready])
  const optionalCard = optionalComment.renderCard({ row: secondDraft, coachView: true,
    pendingCourseCanSubmit: true, initiallyEditing: true })
  assert.equal(byLabel(optionalCard, '送出評量').props.disabled, false)
  await byLabel(optionalCard, '送出評量').props.onClick()
  assert.equal(optionalComment.requests[0][2].coach_notes, '')

  const conflict = '這份評量已送出，不能再儲存為草稿'
  const stale = harness([started], false, { response: { data: { code: 'evaluation_already_submitted', msg: conflict } } })
  const staleCard = () => stale.renderCard({ row: member, coachView: true, pendingCourseCanSubmit: true })
  byLabel(staleCard(), '填寫評量').props.onClick()
  await byLabel(staleCard(), '儲存草稿').props.onClick()
  assert.deepEqual(stale.invalidations, ['coach/course-completion', 'coach/evaluations'])
  assert.deepEqual(stale.errors, [conflict])
  assert.equal(byLabel(staleCard(), '儲存草稿'), undefined)

  const saving = harness([ready], true).context.CoachCourseCompletionPanel({ client: 'snowland', booking: null, date: '' })
  const savingButton = find(saving, node => node.type === 'button' && node.props.children !== '重新整理')
  assert.equal(savingButton.props.disabled, true)
  assert.equal(savingButton.props.children, '處理中…')
  assert.match(src('pages/OrdersPage.tsx'), /canComplete &&[\s\S]*?completeCourse\.mutate\(r\.id\)[\s\S]*?標記課程完成/)
  assert.match(src('api/orders.ts'), /\/orders\/\$\{orderId\}\/complete-course\//)
}

main().catch(error => { console.error(error); process.exitCode = 1 })
