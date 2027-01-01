const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { execFileSync } = require('node:child_process')
const { createRequire } = require('node:module')
const { test } = require('node:test')

// Verify business dates independently of the build machine's local time zone.
process.env.TZ = 'UTC'

const root = process.env.SNOWLAND_255_SOURCE_DIR || path.resolve(__dirname, '..')
const deps = process.env.SNOWLAND_255_NODE_ROOT || root
const req = createRequire(path.join(deps, 'package.json'))
const React = req('react')
const ts = req('typescript')
const exactNotice = '這個帳號沒有開『教練現金介紹費』權限，請到 設定 → 員工與權限 → 職位設定 開啟'
const base = '/payroll-statements/'
const batch = base + 'batch-calculate/'
const candidatesPath = base + 'batch-candidates/'
const legacyPreview = process.env.SNOWLAND_255_SOURCE_SHA?.startsWith('df471631')
const previewData = (list, unfinished = [], locked_coach_ids = [], paid_coach_ids = []) =>
  ({ list, unfinished, locked_coach_ids, paid_coach_ids })
const period = { period_start: '2032-04-01', period_end: '2032-04-30' }
const campus = { id: 21, name: '合成校區', is_active: true }
const coachA = { id: 101, name: '合成教練甲', campus_ids: [21] }
const coachB = { id: 102, name: '合成教練乙', campus_ids: [21] }
const outside = { id: 103, name: '合成其他校區教練', campus_ids: [22] }
const grant = { is_manager: true, role: 'hq_admin', permissions: ['order_view'], campuses: [campus] }
const none = () => null
const noOp = () => {}

function compile(file, appendix = '') {
  const revision = process.env.SNOWLAND_255_SOURCE_SHA
  const source = revision ? execFileSync('git', ['-C', root, 'show', revision + ':snowland-frontend/src/admin/' + file],
    { encoding: 'utf8' }) : fs.readFileSync(path.join(root, 'src', 'admin', file), 'utf8')
  return ts.transpileModule(source + appendix, {
    fileName: file, compilerOptions: {
      module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React,
      target: ts.ScriptTarget.ES2020,
    },
  }).outputText
}

function propsText(node) {
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (!React.isValidElement(node)) return ''
  return React.Children.toArray(node.props.children).map(propsText).join('')
}

function nodes(node, condition) {
  if (!React.isValidElement(node)) return []
  const children = React.Children.toArray(node.props.children).flatMap(child => nodes(child, condition))
  return condition(node) ? [node, ...children] : children
}

function button(tree, text) {
  const found = nodes(tree, element => element.type === 'button' &&
    (element.props['aria-label'] || propsText(element)).trim() === text)[0]
  assert.ok(found, '找不到使用者操作按鈕「' + text + '」')
  return found
}

const statement = (id, coach, status = 'draft', more = {}) => ({
  id, coach: coach.id, coach_name: coach.name, campus: campus.id, campus_name: campus.name, status,
  ...period, total_amount: 2197, course_pay: 2000, specified_fees: 197, referral_commission: 0,
  assistance_pay: 0, supervisor_allowance: 0, lines: [], ...more,
})

function harness({ actor = grant, statements = [], failBatch = false, coaches = [coachA, coachB, outside], candidates = [coachA, coachB], deferredBatch = false, candidateAdapter, useRealCandidates, unfinished = [], lockedCoachIds = [], paidCoachIds = [], campusScope = String(campus.id) } = {}) {
  const calls = []
  const invalidates = []
  const errors = []
  const clocks = []
  const queryOptions = []
  const mutationOptions = []
  const state = []
  const effects = []
  let index = 0
  let pending = false
  let release
  const pendingBatches = []
  const copy = value => JSON.parse(JSON.stringify(value))
  const mutation = options => {
    mutationOptions.push(options)
    const invoke = async data => {
      if (options.mutationFn == null) return
      pending = true
      try {
        const result = await options.mutationFn(data)
        await options.onSuccess?.(result, data)
        return result
      } catch (error) {
        await options.onError?.(error, data)
      } finally {
        pending = false
      }
    }
    return { isPending: pending, mutate: invoke, mutateAsync: invoke, reset: noOp }
  }
  const fakeQuery = {
    useMutation: mutation,
    useQueryClient: () => ({
      invalidateQueries: params => invalidates.push(params),
      setQueryData: noOp, setQueriesData: noOp,
      getQueryData: () => statements,
    }),
    useQuery: options => {
      queryOptions.push(options)
      const key = options.queryKey
      let data
      if (key[1] === 'me') data = { user: actor }
      if (key[1] === 'payroll') data = statements
      if (key[1] === 'payroll-coaches') data = coaches
      if (key[1] === 'payroll-batch-candidates') {
        if (useRealCandidates) return useRealCandidates(options)
        data = legacyPreview ? candidates : previewData(candidates, unfinished, lockedCoachIds, paidCoachIds)
      }
      return { data, isPending: false, isError: false, isLoading: false,
        refetch: () => calls.push({ method: 'GET', path: 'query-refetch', key: copy(key) }) }
    },
    keepPreviousData: noOp,
  }
  const api = {
    get: async (url, options) => {
      calls.push({ method: 'GET', path: url, ...(options ? { options: copy(options) } : {}) })
      if (url === candidatesPath) return { data: candidateAdapter
        ? await candidateAdapter(options.params) : previewData(candidates, unfinished, lockedCoachIds, paidCoachIds) }
      return { data: { list: statements } }
    },
    post: async (url, payload, options) => {
      calls.push({ method: 'POST', path: url, payload: copy(payload), ...(options ? { options: copy(options) } : {}) })
      if (url === base + 'calculate/') return { data: statement(301, coaches.find(coach => coach.id === payload.coach)), msg: '合成單人計算成功' }
      assert.equal(url, batch)
      if (deferredBatch) return new Promise((resolve, reject) => pendingBatches.push({ payload, resolve, reject }))
      await new Promise(resolve => { release = resolve })
      if (failBatch) throw Object.assign(new Error('合成傳輸中斷'), { response: { status: 403, data: { msg: '合成傳輸中斷' } } })
      const rows = [
        { coach_id: coachA.id, coach_name: coachA.name, statement_id: 301, status: 'calculated' },
        { coach_id: coachB.id, coach_name: coachB.name, statement_id: 302, status: 'skipped_locked', statement_status: 'paid', reason: '合成鎖薪略過' },
      ]
      const selected = payload.mode === 'drafts' ? rows.filter(row => payload.statement_ids.includes(row.statement_id))
        : payload.mode === 'coaches' ? rows.filter(row => payload.coach_ids.includes(row.coach_id)) : rows
      return { data: { results: selected, statements: [] } }
    },
  }
  const hooks = {
    ...React,
    useState: initial => {
      const i = index++
      if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial
      return [state[i], updater => { state[i] = typeof updater === 'function' ? updater(state[i]) : updater }]
    },
    useMemo: compute => compute(),
    useRef: initial => {
      const i = index++
      if (!(i in state)) state[i] = { current: initial }
      return state[i]
    },
    useEffect: (callback, deps) => {
      const i = index++
      if (state[i] && deps?.length === state[i].length && deps.every((item, n) => Object.is(item, state[i][n]))) return
      state[i] = deps || []
      effects.push(callback)
    },
  }
  const imports = {
    react: hooks,
    '@tanstack/react-query': fakeQuery,
    './axios': { default: api },
    '../context': { useNotification: () => ({ success: noOp, error: message => errors.push(message) }) },
    '@/utils/tenant': { currentClientCode: () => 'snowland', campusScopeKey: () => 'fixture-campus' },
    '@/utils/payrollDates': { payrollMonthRange: () => ({ first: period.period_start, last: period.period_end }) },
    '../hooks/useAdminDialog': { useAdminDialog: () => ({ current: null }) },
    '../../components/booking/SettlementSummary': { settlementAmount: (_settlement, amount) => 'NT$ ' + amount },
    '../../utils/settlementPreview': { formatPaymentValue: amount => String(amount) },
  }
  const ReferrerPanel = function ReferrerFixture() { return null }
  imports['../components/OrderReferrerPanel'] = { default: ReferrerPanel }
  const componentFallback = new Proxy({ default: none }, {
    get: (target, key) => Object.hasOwn(target, key) ? target[key] : none,
  })
  const win = {
    localStorage: { getItem: () => campusScope },
    setTimeout: (fn, delay) => { clocks.push(['timeout', fn, delay]); return clocks.length },
    setInterval: (fn, delay) => { clocks.push(['interval', fn, delay]); return clocks.length },
    clearTimeout: noOp, clearInterval: noOp,
  }
  function evaluate(file, appendix = '') {
    const sandbox = {
      React, exports: {}, require: name => imports[name] || componentFallback,
      crypto: { randomUUID: require('node:crypto').randomUUID }, window: win, document: { activeElement: null, body: { style: {} } },
      setTimeout: win.setTimeout, setInterval: win.setInterval,
      clearTimeout: noOp, clearInterval: noOp,
    }
    vm.runInNewContext(compile(file, appendix), sandbox, { filename: file })
    return sandbox.exports
  }
  imports['../permissions'] = evaluate('permissions.ts')
  imports['../api/operations'] = evaluate('api/operations.ts')
  const payroll = evaluate('pages/OperationsHubPage.tsx', '\nexports.PayrollPanelForTest = PayrollPanel\n')
  const order = evaluate('pages/OrdersPage.tsx')
  function render(build) {
    index = 0
    const tree = build()
    effects.splice(0).forEach(run => run())
    return tree
  }
  return {
    calls, invalidates, errors, clocks, queryOptions, mutationOptions, ReferrerPanel, pendingBatches,
    completeBatch: (index, providedRows) => {
      const next = pendingBatches[index]
      assert.ok(next, 'missing queued batch ' + index)
      const ids = next.payload.coach_ids || next.payload.statement_ids || coaches.map(coach => coach.id)
      const rows = providedRows || ids.map(id => {
        const item = statements.find(row => row.id === id || row.coach === id)
        const coach = coaches.find(candidate => candidate.id === (item?.coach ?? id))
        return { coach_id: coach.id, coach_name: coach.name, statement_id: item?.id, status: 'calculated' }
      })
      next.resolve({ data: { results: rows, statements: [] } })
    },
    timeoutBatch: index => {
      const next = pendingBatches[index]
      assert.ok(next, 'missing timed-out batch ' + index)
      next.reject(Object.assign(new Error('simulated timeout'), { code: 'ECONNABORTED' }))
    },
    release: () => {
      assert.equal(typeof release, 'function', '送出應發出一筆受控請求')
      const resume = release
      release = undefined
      resume()
    },
    payroll: () => render(() => payroll.PayrollPanelForTest()),
    drawer: (props) => render(() => order.OrderDetailDrawer(props)),
  }
}

function labelControl(tree, label, types) {
  const labelled = nodes(tree, n => types.includes(n.type) && n.props['aria-label'] === label)[0]
  if (labelled) return labelled
  const field = nodes(tree, n => n.props.label === label ||
    (n.type === 'label' && propsText(n).trim() === label))[0]
  return field ? nodes(field, n => types.includes(n.type))[0] : null
}

function useCoachSelect(tree, ids) {
  const select = labelControl(tree, '教練', ['select'])
  assert.ok(select, '教練選單應存在')
  assert.equal(select.props.multiple, true, '教練選單必須可多選')
  assert.ok(!propsText(select).includes(outside.name), '不可列出另一個校區的教練')
  const selectedOptions = ids.map(value => ({ value: String(value) }))
  const field = { selectedOptions, value: selectedOptions[0].value }
  select.props.onChange({ target: field, currentTarget: field })
}

function assertNoBackground(h) {
  assert.equal(h.clocks.length, 0, '操作不可排程背景重試或輪詢')
  assert.equal(h.invalidates.length, 0, '新批次必須用結果更新，不可自動重抓清單')
  assert.ok(h.queryOptions.every(options => options.refetchInterval == null || options.refetchInterval === false))
  const reads = h.calls.filter(call => call.method === 'GET')
  assert.ok(reads.length <= 1 && reads.every(call => call.path === candidatesPath), '只允許這次手動名單請求')
  assert.ok(h.mutationOptions.every(options => options.retry == null || options.retry === false || options.retry === 0),
    '新批次不可啟用 mutation 自動重試')
  const defaults = fs.readFileSync(path.join(root, 'src', 'main.tsx'), 'utf8')
  assert.match(defaults, /mutations:\s*\{\s*retry:\s*false/)
  assert.match(defaults, /refetchOnWindowFocus:\s*false/)
  assert.match(defaults, /refetchOnReconnect:\s*false/)
}

const orderFixture = {
  id: 701, sn: 'QA-SYNTHETIC', order_number: 'QA-SYNTHETIC', user_name: '合成訂購人',
  is_test: false, payment_status: 'unpaid', reservations: [], payments: [], revisions: [],
  booking_contact: {}, marketing_source: '', total_fee: 0,
}

const writes = h => h.calls.filter(call => call.method === 'POST')
const payloadCalls = h => writes(h).map(({ method, path, payload }) => ({ method, path, payload }))

test('同一份 fixture 的單人入口只送一次計算', async () => {
  const h = harness()
  const first = h.payroll()
  const select = labelControl(first, '教練', ['select'])
  assert.ok(select, '現有單人教練選單應可用')
  assert.ok(!propsText(select).includes(outside.name))
  const field = { value: String(coachA.id), selectedOptions: [{ value: String(coachA.id) }] }
  select.props.onChange({ target: field, currentTarget: field })
  assert.equal(h.calls.length, 0)
  const run = button(h.payroll(), '開始計算')
  assert.equal(run.props.disabled, false)
  await run.props.onClick()
  const request = approveIfShown(h)
  assert.equal(writes(h).length, 1)
  if (writes(h)[0].path === batch) {
    assert.deepEqual(payloadCalls(h)[0], { method: 'POST', path: batch,
      payload: { mode: 'coaches', coach_ids: [coachA.id], campus: campus.id, ...period } })
    h.release()
  } else {
    assert.deepEqual(h.calls[0], { method: 'POST', path: base + 'calculate/',
      payload: { coach: coachA.id, campus: campus.id, ...period } })
  }
  await request
  assert.equal(writes(h).length, 1)
})

test('多選只在點開始送出一次，並呈現逐人結果', async () => {
  const h = harness()
  useCoachSelect(h.payroll(), [coachA.id, coachB.id])
  const run = button(h.payroll(), '開始計算')
  assert.equal(h.calls.length, 0)
  await run.props.onClick()
  const action = approveIfShown(h)
  assert.deepEqual(payloadCalls(h), [{ method: 'POST', path: batch,
    payload: { mode: 'coaches', campus: campus.id, coach_ids: [coachA.id, coachB.id], ...period } }])
  const pending = nodes(h.payroll(), n => n.type === 'button' && propsText(n).includes('計算中'))[0]
  assert.ok(pending?.props.disabled, '請求未結束時須防止重點')
  h.release()
  await action
  const result = nodes(h.payroll(), n => n.props['aria-label'] === '批次計薪結果')[0]
  assert.ok(result, '逐人結果須有可辨識的區域')
  assert.match(propsText(result), /合成教練甲/)
  assert.match(propsText(result), /合成教練乙/)
  assert.match(propsText(result), /薪資已鎖定，略過|已發放，略過/)
  assert.equal(writes(h).length, 1)
  assertNoBackground(h)
})

test('本校區全部只是選取，錯誤後不背景重送或重抓', async () => {
  const h = harness({ failBatch: true })
  const all = labelControl(h.payroll(), '本校區全部', ['button', 'input'])
  assert.ok(all, '應提供「本校區全部」的選取控制')
  if (all.type === 'button') all.props.onClick()
  else all.props.onChange({ target: { checked: true }, currentTarget: { checked: true } })
  assert.equal(h.calls.length, 0)
  await button(h.payroll(), '開始計算').props.onClick()
  const action = approveIfShown(h)
  const [sent] = writes(h)
  assert.equal(sent.path, batch)
  assert.equal(sent.payload.campus, campus.id)
  assert.equal(sent.payload.period_start, period.period_start)
  assert.equal(sent.payload.period_end, period.period_end)
  if (sent.payload.mode === 'coaches') assert.deepEqual(sent.payload.coach_ids, [coachA.id, coachB.id])
  else assert.equal(sent.payload.mode, 'campus')
  h.release()
  await action
  assert.match(h.errors.join(' ') + propsText(h.payroll()), /合成傳輸中斷/)
  assert.equal(writes(h).length, 1)
  assertNoBackground(h)
})

test('只勾選可編輯草稿，按一次更新，已鎖列維持畫面且不進請求', async () => {
  const locked = [statement(302, coachB, 'review'), statement(303, coachB, 'confirmed'),
    statement(304, coachB, 'paid')]
  const h = harness({ statements: [statement(301, coachA), ...locked] })
  const select = labelControl(h.payroll(), '選取草稿 301', ['input'])
  assert.ok(select, '薪資單列表應可選取要更新的草稿')
  for (const item of locked) {
    const box = labelControl(h.payroll(), '選取草稿 ' + item.id, ['input'])
    assert.ok(!box || box.props.disabled, '鎖定單不可在頁面選作重算目標')
  }
  select.props.onChange({ target: { checked: true }, currentTarget: { checked: true } })
  assert.equal(h.calls.length, 0)
  const action = approveIfShown(h, button(h.payroll(), '更新選取的草稿').props.onClick())
  assert.deepEqual(payloadCalls(h), [{ method: 'POST', path: batch,
    payload: { mode: 'drafts', campus: campus.id, statement_ids: [301] } }])
  h.release()
  await action
  assert.equal(writes(h).length, 1)
  assertNoBackground(h)
})

const contextLine = (id, type, fields = {}) => ({
  id, line_type: type, description: '合成薪資項 ' + id, quantity: '1', unit_amount: '101',
  total_amount: 101, metadata: {}, display_context: {
    resort_name: null, order_number: null, ordered_at: null, ordered_date: null,
    lesson_date: null, service_date: null, ...fields,
  },
})

function lineText(detail, id) {
  const marker = '合成薪資項 ' + id
  const rows = propsText(detail).split(/(?=合成薪資項 \d+)/)
    .filter(row => row.startsWith(marker))
  assert.equal(rows.length, 2, '手機卡片及桌機表格各要有同一筆薪資項')
  return rows
}

test('列表雪場去重摘要、明細每堂雪場及缺來源可見', () => {
  const lines = [
    contextLine(11, 'course', { resort_name: '合成雪場北', lesson_date: '2032-04-03' }),
    contextLine(12, 'course', { resort_name: '合成雪場南', lesson_date: '2032-04-05' }),
    contextLine(13, 'course'),
  ]
  const h = harness({ statements: [statement(301, coachA, 'draft', {
    lines, resort_summary: ['合成雪場北', '合成雪場南'],
  })] })
  const list = h.payroll()
  for (const name of ['合成雪場北', '合成雪場南']) {
    assert.equal(propsText(list).split(name).length - 1, 2, '桌機表格及手機卡片各顯示一次雪場摘要')
  }
  button(list, '查看明細').props.onClick()
  const detail = nodes(h.payroll(), n => n.props['aria-label'] === '薪資明細')[0]
  for (const [id, expected] of [[11, '合成雪場北'], [12, '合成雪場南'], [13, '未留存']]) {
    for (const row of lineText(detail, id)) assert.ok(row.includes(expected), '逐堂需顯示該堂雪場或缺值')
  }
})

test('介紹抽成分別顯示訂購時間、上課日期，日期-only不補時分', () => {
  const lines = [
    contextLine(21, 'referral', { order_number: 'QA-DATETIME', ordered_date: '2032-03-31',
      ordered_at: '2032-03-31T23:54:05+08:00', lesson_date: '2032-04-02' }),
    contextLine(22, 'referral', { order_number: 'QA-DATE', ordered_date: '2032-03-01', lesson_date: '2032-04-03' }),
    contextLine(23, 'referral'),
  ]
  const h = harness({ statements: [statement(301, coachA, 'draft', { lines })] })
  button(h.payroll(), '查看明細').props.onClick()
  const detail = nodes(h.payroll(), n => n.props['aria-label'] === '薪資明細')[0]
  for (const row of lineText(detail, 21)) {
    assert.match(row, /QA-DATETIME/, '應在同一薪資行顯示系統訂單編號')
    assert.match(row, /2032[-/]0?3[-/]31.{0,12}23:54/, '下單時分採台北時間')
    assert.match(row, /2032[-/]0?4[-/]0?2/, '上課日期與下單日期要分開')
  }
  for (const row of lineText(detail, 22)) {
    assert.match(row, /QA-DATE/)
    assert.match(row, /2032[-/]0?3[-/]0?1/)
    assert.match(row, /2032[-/]0?4[-/]0?3/)
    assert.doesNotMatch(row, /00:00/, '日期-only來源不可顯示虛構時分')
  }
  for (const row of lineText(detail, 23)) assert.match(row, /未留存/)
})

test('指定費與裝備協助呈現各自來源日期，缺歷史也有文字', () => {
  const lines = [
    contextLine(31, 'specified', { service_date: '2032-04-29' }),
    contextLine(32, 'assistance', { service_date: '2032-04-30', lesson_date: '2032-05-01' }),
    contextLine(33, 'assistance'),
  ]
  const h = harness({ statements: [statement(301, coachA, 'draft', { lines })] })
  button(h.payroll(), '查看明細').props.onClick()
  const detail = nodes(h.payroll(), n => n.props['aria-label'] === '薪資明細')[0]
  for (const row of lineText(detail, 31)) assert.match(row, /2032[-/]0?4[-/]29/, '指定費應顯示來源日期')
  for (const row of lineText(detail, 32)) assert.match(row, /2032[-/]0?4[-/]30/, '裝備前一日應跨月顯示')
  for (const row of lineText(detail, 33)) assert.match(row, /未留存/, '裝備來源缺失應明說')
})

test('同租戶有查看權且缺介紹費的詳情顯示原文，不回傳時不推定', () => {
  const h = harness()
  const create = data => h.drawer({ order: { ...orderFixture, ...data }, onClose: noOp })
  assert.match(propsText(create({})), /訂單歸屬與歷程/)
  assert.ok(!propsText(create({})).includes(exactNotice))
  const tree = create({ referral_access_notice: exactNotice })
  assert.ok(propsText(tree).includes(exactNotice), '缺明確介紹費授權應顯示原文')
  assert.equal(nodes(tree, n => n.type === h.ReferrerPanel).length, 0)
})

test('既有已授介紹人含鎖定仍走原面板，其他角色不會顯示提示', () => {
  const referral = { referral_user_id: 101, referral_name: coachA.name, blocked_reason: '合成鎖定' }
  const h = harness({ actor: { ...grant, permissions: ['order_view', 'referral_fees'] } })
  const granted = h.drawer({ order: { ...orderFixture, referral, referral_access_notice: exactNotice }, onClose: noOp })
  const panel = nodes(granted, n => n.type === h.ReferrerPanel)[0]
  assert.ok(panel)
  assert.equal(panel.props.referral.blocked_reason, '合成鎖定')
  assert.ok(!propsText(granted).includes(exactNotice))
  for (const actor of [{ ...grant, role: 'campus_manager' }, { role: 'coach', is_coach: true },
    { ...grant, permissions: [] }]) {
    const app = harness({ actor })
    const tree = app.drawer({ order: { ...orderFixture, referral_access_notice: exactNotice }, onClose: noOp })
    assert.ok(!propsText(tree).includes(exactNotice))
    assert.equal(nodes(tree, n => n.type === app.ReferrerPanel).length, 0)
  }
})


const reviewCoaches = Array.from({ length: 11 }, (_, index) => ({
  id: 801 + index, name: '合成查核教練 ' + (index + 1), campus_ids: [campus.id],
}))
const rosterOnly = { id: 909, name: '在冊但本期無項目', campus_ids: [campus.id] }

function reviewFixture() {
  const statements = reviewCoaches.map((coach, index) => statement(701 + index, coach))
  return harness({ statements, coaches: [...reviewCoaches, rosterOnly, outside],
    candidates: reviewCoaches, deferredBatch: true })
}

function toggle(tree, name) {
  const option = labelControl(tree, name, ['input'])
  assert.ok(option, '應能操作 ' + name)
  option.props.onChange({ target: { checked: true }, currentTarget: { checked: true } })
}

function beginReview(h, mode) {
  if (mode === 'campus') toggle(h.payroll(), '本校區全部')
  else reviewCoaches.forEach((_, index) => toggle(h.payroll(), '選取草稿 ' + (701 + index)))
  return button(h.payroll(), mode === 'campus' ? '開始計算' : '更新選取的草稿').props.onClick()
}

function confirmation(tree) {
  return nodes(tree, n => ['dialog', 'alertdialog'].includes(n.props.role) || n.type === 'dialog')[0]
}

function approveIfShown(h, original) {
  const dialog = confirmation(h.payroll())
  return dialog ? button(dialog, '確認計算').props.onClick() : original
}

function postSizes(h, mode) {
  return h.calls.filter(call => call.method === 'POST').map(call =>
    (mode === 'campus' ? call.payload.coach_ids : call.payload.statement_ids)?.length)
}

function progress(h, count) {
  assert.match(propsText(h.payroll()), new RegExp('已完成\\s*' + count + '\\s*[／/]\\s*11'))
}

function refreshCount(h) {
  return h.invalidates.filter(row => row.queryKey?.[1] === 'payroll').length
    + h.calls.filter(call => call.method === 'GET' &&
      (call.path === base || call.key?.[1] === 'payroll')).length
}

function noRetryOrPoll(h) {
  assert.equal(h.clocks.length, 0)
  assert.ok(h.queryOptions.every(options => !options.refetchInterval))
  assert.ok(h.mutationOptions.every(options => !options.retry))
}

const nextTurn = () => new Promise(resolve => setImmediate(resolve))

test('複查 2｜全校區確認在首筆寫入之前，顯示有來源 11 位而非在冊 12 位，取消不寫入', async () => {
  const h = reviewFixture()
  await beginReview(h, 'campus')
  assert.deepEqual(writes(h), [], '開確認前即送了計算請求')
  const dialog = confirmation(h.payroll())
  assert.ok(dialog, '應先顯示校區、期間及當期實際人數的確認框')
  const content = propsText(dialog)
  for (const text of [campus.name, period.period_start, period.period_end, '11']) assert.ok(content.includes(text), text)
  assert.doesNotMatch(content, /12\s*位|在冊但本期無項目/)
  button(dialog, '取消').props.onClick()
  assert.deepEqual(writes(h), [])
  assert.equal(h.calls.filter(call => call.path === candidatesPath).length, 1)
  assert.equal(refreshCount(h), 0)
})

for (const mode of ['campus', 'drafts']) {
  test('複查 4｜' + mode + ' 依序 5/5/1、60 秒、逐批進度', async () => {
    const h = reviewFixture()
    await beginReview(h, mode)
    const action = approveIfShown(h)
    await nextTurn()
    assert.deepEqual(postSizes(h, mode), [5], '第一批只有五位，第一批未回前不得送第二批')
    assert.equal(h.calls.find(call => call.method === 'POST').options?.timeout, 60_000)
    progress(h, 0)
    h.completeBatch(0)
    await nextTurn()
    assert.deepEqual(postSizes(h, mode), [5, 5])
    progress(h, 5)
    h.completeBatch(1)
    await nextTurn()
    assert.deepEqual(postSizes(h, mode), [5, 5, 1])
    progress(h, 10)
    h.completeBatch(2)
    await action
    progress(h, 11)
    const posts = h.calls.filter(call => call.method === 'POST')
    assert.deepEqual(posts.flatMap(call => call.payload.coach_ids || call.payload.statement_ids),
      mode === 'campus' ? reviewCoaches.map(coach => coach.id) : reviewCoaches.map((_, i) => 701 + i))
    assert.ok(posts.every(call => call.options?.timeout === 60_000))
    assert.equal(refreshCount(h), 0)
    noRetryOrPoll(h)
  })

  test('複查 4｜' + mode + ' 第二批無回應，只標該段未確定並重抓一次，第三批永不送', async () => {
    const h = reviewFixture()
    await beginReview(h, mode)
    const action = approveIfShown(h)
    await nextTurn()
    h.completeBatch(0)
    await nextTurn()
    // On the pinned baseline there is only one unchunked POST. Use a second
    // independent run to prove the actual timeout/refresh defect as well.
    if (h.pendingBatches.length === 1) {
      await action
      const timed = reviewFixture()
      await beginReview(timed, mode)
      const attempt = approveIfShown(timed)
      await nextTurn()
      timed.timeoutBatch(0)
      await attempt
      assert.match(propsText(timed.payroll()) + timed.errors.join(' '), /未確定|未收到回應/,
        '固定版把逾時說成計算失敗，未告知交易結果不明')
      assert.equal(refreshCount(timed), 1)
      return
    }
    progress(h, 5)
    h.timeoutBatch(1)
    await action
    await nextTurn()
    assert.deepEqual(postSizes(h, mode), [5, 5])
    assert.equal(refreshCount(h), 1)
    progress(h, 5)
    const text = propsText(h.payroll()) + h.errors.join(' ')
    assert.match(text, /第\s*6\s*[～至–-]\s*10|第\s*2\s*批/)
    assert.match(text, /未確定|未收到回應/)
    assert.ok(text.includes(reviewCoaches[0].name + ' ·') || text.includes('薪資單 #701'))
    noRetryOrPoll(h)
  })
}

test('複查 4｜批次請求獨立設定 60 秒，不沿用 axios 通用時間', async () => {
  const h = reviewFixture()
  const action = approveIfShown(h, beginReview(h, 'drafts'))
  await nextTurn()
  assert.equal(h.calls.find(call => call.method === 'POST').options?.timeout, 60_000)
  h.timeoutBatch(0)
  await action
})

test('複查 5｜無總部職位的平台超管可看後端提示、校區與教練角色無提示', () => {
  const data = { ...orderFixture, referral_access_notice: exactNotice }
  const props = { order: data, onClose: noOp }
  const platform = harness({ actor: { is_superuser: true, is_manager: false, role: '',
    permissions: ['order_view'], campuses: [campus] } })
  assert.match(propsText(platform.drawer(props)), new RegExp(exactNotice))
  assert.equal(nodes(platform.drawer(props), n => n.type === platform.ReferrerPanel).length, 0)
  for (const role of ['coach', 'campus_manager', 'campus_principal']) {
    const restricted = harness({ actor: { ...grant, role } })
    assert.ok(!propsText(restricted.drawer(props)).includes(exactNotice))
  }
})

async function reviewOutcomeRows() {
  const h = harness({ coaches: reviewCoaches, deferredBatch: true })
  useCoachSelect(h.payroll(), reviewCoaches.slice(0, 4).map(coach => coach.id))
  await button(h.payroll(), '開始計算').props.onClick()
  const action = approveIfShown(h)
  await nextTurn()
  h.completeBatch(0, [
    { coach_id: 801, coach_name: reviewCoaches[0].name, status: 'calculated', unfinished_lesson_count: 2 },
    ...['review', 'confirmed', 'paid'].map((status, index) => ({
      coach_id: 802 + index, coach_name: reviewCoaches[index + 1].name, status: 'skipped_locked',
      statement_status: status, reason: '已送交確認、已確認或已發放的薪資單不能重新計算',
    })),
  ])
  await action
  const result = nodes(h.payroll(), n => n.props['aria-label'] === '批次計薪結果')[0]
  return nodes(result, n => n.type === 'li').map(propsText)
}

test('複查 6｜結果逐位列出未完課堂數', async () => {
  const rows = await reviewOutcomeRows()
  assert.match(rows[0], /未(?:標記)?完(?:成|課).*2|2\s*堂.*未/)
})

test('複查 7｜已送出、已確認、已發放逐筆區別', async () => {
  const rows = await reviewOutcomeRows()
  for (const [index, description] of ['已送出|待教練確認|已送交確認', '已確認', '已發放'].entries()) {
    const stripped = rows[index + 1].replace('已送交確認、已確認或已發放的薪資單不能重新計算', '')
    assert.match(stripped, new RegExp(description), '鎖定原因需指出此筆真實狀態')
  }
})

test('複查 8｜介紹明細分別列下單、上課與跨月完課，沒有來源顯示未留存', () => {
  const lines = ['2032-04-02', null].map((completion, index) => ({
    id: 107 + index, line_type: 'referral', description: '合成介紹費', total_amount: 100, quantity: 10,
    unit_amount: 1000, metadata: {}, display_context: {
      order_number: 'QA-SYNTHETIC', ordered_date: '2032-02-26', lesson_date: '2032-03-31',
      referral_completion_date: completion,
    },
  }))
  const h = harness({ statements: [statement(301, coachA, 'paid', { lines })] })
  button(h.payroll(), '查看明細').props.onClick()
  const panel = nodes(h.payroll(), n => n.props['aria-label'] === '薪資明細')[0]
  const content = propsText(panel)
  assert.match(content, /下單[^0-9]*2032-02-26/)
  assert.match(content, /上課[^0-9]*2032-03-31/)
  assert.match(content, /完課日期[^0-9]*2032-04-02/)
  assert.match(content, /完課日期[^未]*未留存/)
})


test('再複查 1｜真的 React Query 快取仍新時也等待手動名單，失敗和換期間不會確認或 POST', async () => {
  const { QueryClient, QueryObserver } = req('@tanstack/query-core')
  const client = new QueryClient({ defaultOptions: { queries: {
    staleTime: 30000, retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
  } } })
  const observer = new QueryObserver(client, { queryKey: ['initial-disabled'], enabled: false })
  const unsubscribe = observer.subscribe(() => {})
  let count = 0
  let nextResponse
  const secondary = { id: 22, name: '合成乙校區', is_active: true }
  const h = harness({ coaches: reviewCoaches, deferredBatch: true, campusScope: 'all',
    actor: { ...grant, campuses: [campus, secondary] },
    useRealCandidates: options => {
      observer.setOptions(options)
      return observer.getCurrentResult()
    },
    candidateAdapter: () => {
      count++
      if (count === 1) return previewData(reviewCoaches.slice(0, 10))
      return new Promise((resolve, reject) => { nextResponse = { resolve, reject } })
    },
  })
  try {
    labelControl(h.payroll(), '校區', ['select']).props.onChange({ target: { value: String(campus.id) } })
    h.payroll()
    await nextTurn()
    h.payroll()
    assert.equal(count, 1)
    assert.equal(observer.getCurrentResult().isStale, false)
    toggle(h.payroll(), '本校區全部')
    const started = button(h.payroll(), '開始計算').props.onClick()
    assert.equal(count, 2, '快取未過期仍要手動查一次')
    assert.equal(confirmation(h.payroll()), undefined, '新名單回來以前不開確認')
    assert.deepEqual(writes(h), [])
    nextResponse.resolve(previewData(reviewCoaches))
    await started
    const dialog = confirmation(h.payroll())
    assert.match(propsText(dialog), /本期符合\s*11\s*位/)
    const calculation = button(dialog, '確認計算').props.onClick()
    for (let index = 0; index < 3; index++) {
      await nextTurn()
      h.completeBatch(index)
    }
    await calculation
    assert.deepEqual(postSizes(h, 'campus'), [5, 5, 1])
    assert.deepEqual(writes(h).flatMap(call => call.payload.coach_ids), reviewCoaches.map(coach => coach.id))

    const rejected = button(h.payroll(), '開始計算').props.onClick()
    nextResponse.reject({ response: { status: 403, data: { msg: '不可查該校區' } } })
    await rejected
    assert.match(propsText(h.payroll()), /不可查該校區/)
    assert.equal(confirmation(h.payroll()), undefined)
    const outdated = button(h.payroll(), '開始計算').props.onClick()
    const oldReply = nextResponse
    labelControl(h.payroll(), '結算開始日', ['input']).props.onChange({ target: { value: '2032-04-03' } })
    oldReply.resolve(previewData(reviewCoaches))
    await outdated
    assert.equal(confirmation(h.payroll()), undefined)

    const previousCampus = button(h.payroll(), '開始計算').props.onClick()
    const previousReply = nextResponse
    labelControl(h.payroll(), '校區', ['select']).props.onChange({ target: { value: String(secondary.id) } })
    previousReply.resolve(previewData(reviewCoaches))
    await previousCampus
    assert.equal(confirmation(h.payroll()), undefined)
    assert.equal(writes(h).length, 3)
    assert.equal(refreshCount(h), 0)
    noRetryOrPoll(h)
  } finally {
    unsubscribe()
    client.clear()
  }
})

test('再複查 2｜只有明確選一位才詢問空白草稿，取消沒有寫入', async () => {
  const h = harness({ candidates: [] })
  useCoachSelect(h.payroll(), [coachA.id])
  await button(h.payroll(), '開始計算').props.onClick()
  const prompt = '這位本期沒有可結算項目，仍要開空白草稿嗎？'
  assert.ok(propsText(confirmation(h.payroll())).includes(prompt))
  button(confirmation(h.payroll()), '取消').props.onClick()
  assert.deepEqual(writes(h), [])
  await button(h.payroll(), '開始計算').props.onClick()
  await button(confirmation(h.payroll()), '確認開空白草稿').props.onClick()
  assert.deepEqual(payloadCalls(h), [{ method: 'POST', path: base + 'calculate/',
    payload: { coach: coachA.id, campus: campus.id, ...period, allow_empty_draft: true } }])

  const all = harness({ candidates: [coachA], deferredBatch: true })
  await beginReview(all, 'campus')
  assert.ok(!propsText(confirmation(all.payroll())).includes(prompt))
  const calculated = approveIfShown(all)
  await nextTurn()
  all.completeBatch(0)
  await calculated
  assert.deepEqual(payloadCalls(all), [{ method: 'POST', path: batch,
    payload: { mode: 'coaches', coach_ids: [coachA.id], campus: campus.id, ...period } }])

  const locked = harness({ candidates: [], lockedCoachIds: [coachA.id] })
  useCoachSelect(locked.payroll(), [coachA.id])
  await button(locked.payroll(), '開始計算').props.onClick()
  assert.ok(!propsText(confirmation(locked.payroll())).includes(prompt))
  button(confirmation(locked.payroll()), '取消').props.onClick()
  assert.deepEqual(writes(locked), [])
})

test('再複查 3｜全校區結果只在另區列未完課教練，不把名單送去建單', async () => {
  const pending = { id: coachB.id, name: coachB.name, count: 2 }
  for (const candidates of [[coachA], []]) {
    const h = harness({ candidates, unfinished: [pending], deferredBatch: true })
    await beginReview(h, 'campus')
    if (candidates.length) {
      const run = approveIfShown(h)
      await nextTurn()
      h.completeBatch(0)
      await run
    }
    const result = nodes(h.payroll(), n => n.props['aria-labelledby'] === 'payroll-unfinished-title')[0]
    assert.ok(result, '名單另區呈現，即使沒有可以計算的薪資')
    assert.match(propsText(result), /僅有未標記完課，所以沒算進來/)
    const rows = nodes(result, n => n.type === 'li').map(propsText)
    assert.deepEqual(rows, [coachB.name + ' · 未標記完課 2 堂'])
    assert.deepEqual(writes(h).flatMap(call => call.payload.coach_ids), candidates.map(coach => coach.id))
  }
})

test('main 255｜單人所選校區與期間已發放時，確認框明確提示並送原鎖定流程', async () => {
  const paid = harness({ candidates: [], lockedCoachIds: [coachB.id], paidCoachIds: [coachB.id],
    statements: [statement(302, coachB, 'paid')], deferredBatch: true })
  useCoachSelect(paid.payroll(), [coachB.id])
  await button(paid.payroll(), '開始計算').props.onClick()
  const prompt = confirmation(paid.payroll())
  assert.match(propsText(prompt), /所選校區與期間的薪資單已發放，將略過/)
  assert.doesNotMatch(propsText(prompt), /本期符合\s*0\s*位|開空白草稿/)
  assert.ok(!propsText(prompt).includes(coachB.name))
  assert.deepEqual(writes(paid), [])
  const action = approveIfShown(paid)
  await nextTurn()
  paid.completeBatch(0, [{ coach_id: coachB.id, coach_name: coachB.name, statement_id: 302,
    status: 'skipped_locked', statement_status: 'paid' }])
  await action
  assert.deepEqual(payloadCalls(paid), [{ method: 'POST', path: batch,
    payload: { mode: 'coaches', coach_ids: [coachB.id], campus: campus.id, ...period } }])
  assert.match(propsText(paid.payroll()), /已發放，略過/)

  for (const [caseName, lockedCoachIds, otherPeriod] of [
    ['未發放的鎖單', [coachB.id], false], ['別期的已發放單', [], true],
  ]) {
    const h = harness({ candidates: [], lockedCoachIds,
      statements: otherPeriod ? [statement(302, coachB, 'paid', { period_start: '2032-03-01', period_end: '2032-03-31' })] : [] })
    useCoachSelect(h.payroll(), [coachB.id])
    await button(h.payroll(), '開始計算').props.onClick()
    const text = propsText(confirmation(h.payroll()))
    assert.doesNotMatch(text, /已發放/, caseName)
    assert.equal(text.includes('仍要開空白草稿嗎'), otherPeriod, caseName)
    assert.deepEqual(writes(h), [])
  }
})

test('259｜還原確認只列當次所選教練，取消與重複按確認不會再寫', async () => {
  const archive = { coach_id: coachA.id, name: coachA.name, token: '00000000-0000-0000-0000-000000000259' }
  for (const selected of [[coachA.id], [coachA.id, coachB.id], null]) {
    const h = harness({ deferredBatch: true, candidateAdapter: () => ({
      list: [coachA, coachB], locked_coach_ids: [], unfinished: [], restore_candidates: [archive],
    }) })
    if (selected) useCoachSelect(h.payroll(), selected)
    else await beginReview(h, 'campus')
    if (selected) await button(h.payroll(), '開始計算').props.onClick()
    let dialog = confirmation(h.payroll())
    assert.match(propsText(dialog), /1 位的草稿之前刪除過，確認後會還原並重新計算，原本的手動項目會一起回來/)
    assert.ok(propsText(dialog).includes(coachA.name))
    assert.ok(!propsText(dialog).includes(coachB.name))
    button(dialog, '取消').props.onClick()
    assert.deepEqual(writes(h), [])
    await button(h.payroll(), '開始計算').props.onClick()
    dialog = confirmation(h.payroll())
    const confirm = button(dialog, '確認計算').props.onClick
    const action = confirm()
    await confirm()
    await nextTurn()
    assert.equal(writes(h).length, 1)
    assert.deepEqual(writes(h)[0].payload.restore_confirmations, [{
      coach_id: archive.coach_id, token: archive.token,
    }])
    const rows = (selected || [coachA.id, coachB.id]).map(coach_id => ({
      coach_id, status: 'calculated', restored: coach_id === coachA.id,
    }))
    h.completeBatch(0, rows)
    await action
    assert.match(propsText(h.payroll()), /草稿已還原並重新計算/)
  }
})

test('259｜分批只送該批確認，過期回應保留已完成結果並要求重開確認', async () => {
  const coaches = reviewCoaches.slice(0, 11)
  const archives = [coaches[0], coaches[6], coaches[10]].map(coach => ({
    coach_id: coach.id, name: coach.name, token: String(coach.id),
  }))
  const h = harness({ coaches, deferredBatch: true, candidateAdapter: () => ({
    list: coaches, locked_coach_ids: [], unfinished: [], restore_candidates: archives,
  }) })
  await beginReview(h, 'campus')
  const action = approveIfShown(h)
  await nextTurn()
  assert.deepEqual(writes(h)[0].payload.restore_confirmations?.map(row => row.coach_id), [coaches[0].id])
  h.completeBatch(0, coaches.slice(0, 5).map(coach => ({ coach_id: coach.id, status: 'calculated' })))
  await nextTurn()
  assert.deepEqual(writes(h)[1].payload.restore_confirmations?.map(row => row.coach_id), [coaches[6].id])
  h.completeBatch(1, coaches.slice(5, 10).map(coach => ({
    coach_id: coach.id, status: coach.id === coaches[6].id ? 'restore_confirmation_required' : 'calculated',
  })))
  await action
  assert.equal(writes(h).length, 2)
  assert.match(propsText(h.payroll()), /請重新確認還原名單/)
  assert.match(propsText(h.payroll()), /已完成 10／11/)
})

test('259｜刪除草稿部分重疊時先提醒，再由行政確認開新單', async () => {
  const h = harness({ deferredBatch: true, candidateAdapter: () => ({
    list: [coachA, coachB], locked_coach_ids: [], unfinished: [],
    overlapping_archived_draft_coach_ids: [coachA.id],
  }) })
  useCoachSelect(h.payroll(), [coachA.id])
  await button(h.payroll(), '開始計算').props.onClick()
  const dialog = confirmation(h.payroll())
  assert.match(propsText(dialog), /這位教練有刪過的草稿/)
  assert.match(propsText(dialog), /確認後會另外開新單/)
  assert.deepEqual(writes(h), [])
  const action = button(dialog, '確認計算').props.onClick()
  await nextTurn()
  assert.deepEqual(payloadCalls(h), [{ method: 'POST', path: batch,
    payload: { mode: 'coaches', coach_ids: [coachA.id], campus: campus.id, ...period } }])
  h.completeBatch(0, [{ coach_id: coachA.id, status: 'calculated' }])
  await action
})
