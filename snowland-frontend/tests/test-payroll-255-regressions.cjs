const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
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
const period = { period_start: '2032-04-01', period_end: '2032-04-30' }
const campus = { id: 21, name: '合成校區', is_active: true }
const coachA = { id: 101, name: '合成教練甲', campus_ids: [21] }
const coachB = { id: 102, name: '合成教練乙', campus_ids: [21] }
const outside = { id: 103, name: '合成其他校區教練', campus_ids: [22] }
const grant = { is_manager: true, role: 'hq_admin', permissions: ['order_view'], campuses: [campus] }
const none = () => null
const noOp = () => {}

function compile(file, appendix = '') {
  const source = fs.readFileSync(path.join(root, 'src', 'admin', file), 'utf8')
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

function harness({ actor = grant, statements = [], failBatch = false } = {}) {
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
      if (key[1] === 'payroll-coaches') data = [coachA, coachB, outside]
      return { data, isPending: false, isError: false, isLoading: false,
        refetch: () => calls.push({ method: 'GET', path: 'query-refetch', key: copy(key) }) }
    },
    keepPreviousData: noOp,
  }
  const api = {
    get: async url => {
      calls.push({ method: 'GET', path: url })
      return { data: { list: statements } }
    },
    post: async (url, payload) => {
      calls.push({ method: 'POST', path: url, payload: copy(payload) })
      if (url === base + 'calculate/') return { data: statement(301, coachA), msg: '合成單人計算成功' }
      assert.equal(url, batch)
      await new Promise(resolve => { release = resolve })
      if (failBatch) throw Object.assign(new Error('合成傳輸中斷'), { response: { data: { msg: '合成傳輸中斷' } } })
      return { data: { results: [
        { coach_id: coachA.id, coach_name: coachA.name, statement_id: 301, status: 'calculated' },
        { coach_id: coachB.id, coach_name: coachB.name, statement_id: 302, status: 'skipped_locked', reason: '合成鎖薪略過' },
      ] } }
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
    localStorage: { getItem: () => String(campus.id) },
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
    calls, invalidates, errors, clocks, queryOptions, mutationOptions, ReferrerPanel,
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
  assert.equal(h.calls.filter(call => call.method === 'GET').length, 0)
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

test('同一份 fixture 的既有單人按鍵能送一次舊 API', async () => {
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
  const request = run.props.onClick()
  assert.equal(h.calls.length, 1)
  if (h.calls[0].path === batch) {
    assert.deepEqual(h.calls[0], { method: 'POST', path: batch,
      payload: { mode: 'coaches', coach_ids: [coachA.id], campus: campus.id, ...period } })
    h.release()
  } else {
    assert.deepEqual(h.calls[0], { method: 'POST', path: base + 'calculate/',
      payload: { coach: coachA.id, campus: campus.id, ...period } })
  }
  await request
  assert.equal(h.calls.length, 1)
})

test('多選只在點開始送出一次，並呈現逐人結果', async () => {
  const h = harness()
  useCoachSelect(h.payroll(), [coachA.id, coachB.id])
  const run = button(h.payroll(), '開始計算')
  assert.equal(h.calls.length, 0)
  const action = run.props.onClick()
  assert.deepEqual(h.calls, [{ method: 'POST', path: batch,
    payload: { mode: 'coaches', campus: campus.id, coach_ids: [coachA.id, coachB.id], ...period } }])
  const pending = nodes(h.payroll(), n => n.type === 'button' && propsText(n).includes('計算中'))[0]
  assert.ok(pending?.props.disabled, '請求未結束時須防止重點')
  h.release()
  await action
  const result = nodes(h.payroll(), n => n.props['aria-label'] === '批次計薪結果')[0]
  assert.ok(result, '逐人結果須有可辨識的區域')
  assert.match(propsText(result), /合成教練甲/)
  assert.match(propsText(result), /合成教練乙/)
  assert.match(propsText(result), /合成鎖薪略過/)
  assert.equal(h.calls.length, 1)
  assertNoBackground(h)
})

test('本校區全部只是選取，錯誤後不背景重送或重抓', async () => {
  const h = harness({ failBatch: true })
  const all = labelControl(h.payroll(), '本校區全部', ['button', 'input'])
  assert.ok(all, '應提供「本校區全部」的選取控制')
  if (all.type === 'button') all.props.onClick()
  else all.props.onChange({ target: { checked: true }, currentTarget: { checked: true } })
  assert.equal(h.calls.length, 0)
  const action = button(h.payroll(), '開始計算').props.onClick()
  assert.deepEqual(h.calls, [{ method: 'POST', path: batch,
    payload: { mode: 'campus', campus: campus.id, ...period } }])
  h.release()
  await action
  assert.match(h.errors.join(' ') + propsText(h.payroll()), /合成傳輸中斷/)
  assert.equal(h.calls.length, 1)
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
  const action = button(h.payroll(), '更新選取的草稿').props.onClick()
  assert.deepEqual(h.calls, [{ method: 'POST', path: batch,
    payload: { mode: 'drafts', campus: campus.id, statement_ids: [301] } }])
  h.release()
  await action
  assert.equal(h.calls.length, 1)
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
