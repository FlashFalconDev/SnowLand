const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), Module = require('node:module'), vm = require('node:vm')
const test = require('node:test')
const root = path.resolve(__dirname, '..'), req = Module.createRequire(path.join(root, 'package.json'))
const React = req('react'), { renderToStaticMarkup } = req('react-dom/server'), ts = req('typescript')
function loadPageModule(name, imports = {}) {
  const source = fs.readFileSync(path.join(root, 'src/admin/pages', name), 'utf8')
  const context = vm.createContext({ React, exports: {}, require: id => imports[id] ?? req(id) })
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS },
  })
  vm.runInContext(outputText, context, { filename: name })
  return context.exports
}
const orderDays = loadPageModule('scheduleOrderDays.ts')
const disciplineBadge = loadPageModule('../components/DisciplineBadge.tsx')
const coachTable = loadPageModule('CoachScheduleTable.tsx', { './scheduleOrderDays': orderDays, '../components/DisciplineBadge': disciplineBadge })
const scheduleHolds = loadPageModule('scheduleHolds.tsx')
const coaches = [{ id: 1, name: '同名' }, { id: 2, name: '同名' }, { id: 3, name: '無課教練' }]
const booking = { id: 20, coach_id: 1, coach_name: '同名', date: '2026-10-21', start_time: '09:00', end_time: '11:00', course_name: '單板四小時', resort: 'QA雪場', number_of_people: 2, is_preferred_coach: true, ability_level: 'level3', group_id: 8 }
let opened = null, selected = null
const props = { coaches, bookings: [booking], leaves: [{ coach_id: 2, coach_name: '同名', start_date: '2026-10-20', end_date: '2026-10-22' }], days: [{ date: new Date(2026, 9, 21), dateStr: '2026-10-21' }], coachFilter: '', isOutsideWindow: () => false, onOpenOrder: value => opened = value, onSelectDate: value => selected = value }
const rows = coachTable.getCoachScheduleRows(coaches, [booking, { ...booking, id: 21, coach_id: null, coach_name: '' }], '')
assert.equal(rows.length, 4); assert.equal(rows.filter(row => row.name === '同名').length, 2)
assert.equal(coachTable.getCoachScheduleRows(coaches, [], '無課教練').length, 1)
const tree = coachTable.default(props), html = renderToStaticMarkup(tree)
for (const text of ['休假（已核准）', '指定', 'Lv3', '— 未排課', '不代表可接課', 'scope="row"', 'scope="col"', 'sticky left-0', 'sticky top-0', 'overflow-auto', 'min-h-11']) assert.ok(html.includes(text), text)
assert.equal((html.match(/單板四小時/g) || []).length, 1, 'Same-name coaches must not duplicate each other’s lessons')
const buttons = []
function collect(node) { if (!node || typeof node !== 'object') return; if (node.type === 'button') buttons.push(node); React.Children.forEach(node.props?.children, collect) }
collect(tree); buttons.find(button => button.props['aria-label']?.includes('查看訂單')).props.onClick(); assert.equal(opened, booking)
buttons.find(button => !button.props['aria-label']).props.onClick(); assert.equal(selected, '2026-10-21')
const hidden = renderToStaticMarkup(coachTable.default({ ...props, isOutsideWindow: () => true }))
assert.ok(hidden.includes('超出可查看期間')); assert.ok(!hidden.includes('單板四小時')); assert.ok(!hidden.includes('休假（已核准）')); assert.ok(hidden.includes('disabled=""'))
const filtered = renderToStaticMarkup(coachTable.default({ ...props, coachFilter: '無課教練' }))
assert.ok(!filtered.includes('單板四小時')); assert.ok(!filtered.includes('休假（已核准）'))
const empty = renderToStaticMarkup(coachTable.default({ ...props, bookings: [], coaches: [], leaves: [] }))
assert.ok(empty.includes('未排教練'))
const plain = renderToStaticMarkup(coachTable.default({ ...props, bookings: [{ ...booking, is_preferred_coach: false }] }))
assert.ok(plain.includes('一般課程')); assert.ok(plain.includes('bg-violet-100')); assert.ok(html.includes('bg-orange-100'))
console.log('PASS actual coach schedule table: stable IDs, duplicate names, empty roster rows, approved leave, designated color, scoped dates and real callbacks')

for (const [eventType, label] of [['photo', '攝影'], ['equipment_assistance', '裝備協助']]) {
  test(`僅有${label}的隱藏教練，仍算一位這段期間有課`, () => {
    const view = coachTable.default({ ...props, bookings: [{ ...booking, event_type: eventType }],
      hiddenCoachIds: [1], onHiddenCoachIdsChange: () => {} })
    assert.ok(renderToStaticMarkup(view).includes('已隱藏 1 位，其中 1 位這段期間有課'))
  })
}

test('篩選到隱藏的教練可以只取消該教練的隱藏設定', () => {
  let saved
  const view = coachTable.default({ ...props, coachFilter: '無課教練', hiddenCoachIds: [1, 3],
    onHiddenCoachIdsChange: ids => { saved = Array.from(ids) } })
  assert.ok(renderToStaticMarkup(view).includes('這位教練目前隱藏'))
  const findShowButton = node => node && typeof node === 'object' &&
    (node.type === 'button' && node.props.children === '顯示篩選的教練' ? node
      : React.Children.toArray(node.props?.children).map(findShowButton).find(Boolean))
  findShowButton(view).props.onClick()
  assert.deepEqual(saved, [1])
})

{
  let saved
  const actual = { ...booking, coach_id: 9, coach_name: '已離職有課', event_type: 'course' }
  const unassigned = { ...actual, id: 22, coach_id: null, coach_name: '', course_name: '待排的課' }
  const controls = { ...props, bookings: [actual, unassigned], periodBookings: [actual, unassigned],
    hiddenCoachIds: [2, 9, 999], onHiddenCoachIdsChange: ids => { saved = ids } }
  const view = coachTable.default(controls)
  const markup = renderToStaticMarkup(view)
  assert.match(markup, /已隱藏 2 位，其中 1 位這段期間有課/)
  assert.doesNotMatch(markup, /已離職有課[^<]*<\/th>|單板四小時/)
  assert.match(markup, /待排的課/)
  const allButtons = []
  function findButtons(node) {
    if (!node || typeof node !== 'object') return
    if (node.type === 'button') allButtons.push(node)
    React.Children.forEach(node.props?.children, findButtons)
  }
  findButtons(view)
  allButtons.find(button => button.props.children === '全部顯示').props.onClick()
  assert.deepEqual(Array.from(saved), [])
  const reset = renderToStaticMarkup(coachTable.default({ ...controls, hiddenCoachIds: saved }))
  assert.match(reset, /已隱藏 0 位，其中 0 位這段期間有課/)
  assert.match(reset, /單板四小時/)
}

const dates = ['2026-12-14', '2026-12-15', '2026-12-16', '2026-12-17', '2026-12-18']
const baseCourse = {
  ...booking, date: dates[2], event_type: 'course', user_name: '測試學員A', orderer_name: '測試訂購人', resort: '測試雪場甲',
  sn: '20261214-0008', order_day_index: 3, order_day_count: 5, order_dates: dates,
  order_dates_consecutive: true, order_same_resort: true, order_resort_name: '測試雪場甲',
}
const noop = () => {}
let scheduleState
let stateIndex
let calendarBookings
const schedulePage = loadPageModule('SchedulingPage.tsx', {
  '@/hooks/useSiteBasePath': { useSiteLink: value => value },
  '@/utils/tenant': { currentClientCode: () => 'synthetic' },
  react: {
    useState: initial => [scheduleState[stateIndex++] ?? initial, noop],
    useMemo: factory => factory(),
    useRef: () => ({ current: null }),
  },
  'react-router-dom': { useNavigate: () => noop },
  '@tanstack/react-query': {
    useQueryClient: () => ({}),
    useMutation: () => ({}),
    useQuery: ({ queryKey }) => queryKey[1] === 'bookings'
      ? { data: { bookings: calendarBookings, coaches } }
      : {},
  },
  '../api/schedule': {}, '../api/auth': {}, '../api/orders': {}, './OrdersPage': {},
  '../permissions': { hasAdminPermission: () => false },
  '../orderListFilters': {},
  './CoachScheduleTable': coachTable,
  './scheduleOrderDays': orderDays, './scheduleHolds': scheduleHolds,
  '../components/ScheduleCountLegend': loadPageModule('../components/ScheduleCountLegend.tsx'),
  '../components/DisciplineBadge': loadPageModule('../components/DisciplineBadge.tsx'),
})

function renderSchedule(viewMode, layout, ...bookings) {
  return renderScheduleWithFilters(viewMode, layout, [], bookings)
}

function renderScheduleWithFilters(viewMode, layout, filters, bookings) {
  scheduleState = [viewMode, layout, new Date(2026, 11, 16), dates[2], ...filters]
  stateIndex = 0
  calendarBookings = bookings
  return renderToStaticMarkup(schedulePage.default())
}

test('教練排班表篩選教練後，未排教練列仍顯示符合雪場及開始時間的堂次', () => {
  const unassigned = { ...baseCourse, id: 30, coach_id: null, coach_name: '', course_name: '符合篩選的未排課程' }
  const html = renderScheduleWithFilters('week', 'coaches', [baseCourse.resort, '同名', '09:00', '11:00'], [
    baseCourse, unassigned,
    { ...unassigned, id: 31, resort: '另一個雪場', course_name: '其他雪場的未排課程' },
    { ...unassigned, id: 32, start_time: '13:00', course_name: '其他時段的未排課程' },
    { ...baseCourse, id: 33, coach_id: 3, coach_name: '無課教練', course_name: '其他教練的課程' },
  ])
  assert.ok(html.includes('符合篩選的未排課程'))
  assert.doesNotMatch(html, /其他雪場的未排課程|其他時段的未排課程|其他教練的課程/)
})

const cases = [
  [baseCourse, '3/5 · 連天同雪場', '3/5 連', '連續 5 天（12/14–12/18） · 同雪場 測試雪場甲'],
  [{ ...baseCourse, order_day_index: 2, order_day_count: 3, order_dates: [dates[0], dates[2], dates[4]],
    order_dates_consecutive: false, order_same_resort: false, order_resort_name: '' },
  '2/3 · 非連天', '2/3 非', '非連天（12/14、12/16、12/18） · 換雪場'],
  [{ ...baseCourse, order_same_resort: false, order_resort_name: '' },
  '3/5 · 連天 · 換雪場', '3/5 換', '連續 5 天（12/14–12/18） · 換雪場'],
]
for (const [course, label, compactLabel, summary] of cases) {
  let weekHtml
  for (const mode of ['day', 'week', '2weeks']) {
    const dateHtml = renderSchedule(mode, 'calendar', course)
    assert.ok(dateHtml.includes(`>${label}</span>`), `${mode}: ${label}`)
    assert.ok(dateHtml.includes(`>${summary}</div>`), `${mode} order details: ${summary}`)
    if (mode === 'week') weekHtml = dateHtml
  }
  const coachHtml = renderSchedule('week', 'coaches', course)
  assert.ok(coachHtml.includes(`>${label}</span>`), `Coach table: ${label}`)
  assert.ok(coachHtml.includes(`>${course.orderer_name}</span>`))
  assert.ok(coachHtml.includes(`title="${course.sn}"`))
  assert.ok(!coachHtml.includes(`>${course.sn}<`))
  const monthHtml = renderSchedule('month', 'calendar', course)
  assert.ok(monthHtml.includes(`>${compactLabel}</span>`), `Month: ${compactLabel}`)
  const orderBorder = weekHtml.match(/border-left:3px solid #[a-f0-9]{6}/)?.[0]
  assert.ok(orderBorder)
  assert.ok(monthHtml.includes(orderBorder))
  assert.ok(coachHtml.includes(orderBorder))
  const multipleDays = renderSchedule('week', 'calendar', course, {
    ...course, id: 21, date: dates[4], order_day_index: course.order_day_count,
  })
  assert.equal(multipleDays.split(orderBorder).length - 1, 2, 'Same order must keep its color across dates')
}

const twoOrders = renderSchedule('week', 'calendar', baseCourse, { ...baseCourse, id: 21, group_id: 9 })
assert.equal(new Set(twoOrders.match(/border-left:3px solid #[a-f0-9]{6}/g)).size, 2)

const oneDay = { ...baseCourse, order_day_index: 1, order_day_count: 1, order_dates: [dates[2]] }
const pendingPreference = {
  ...oneDay, coach_id: null, coach_name: '', preferred_coach_unassigned: true,
  is_unpaid: true, status: 'auto_assignment_failed',
}
const pendingTable = renderSchedule('week', 'coaches', pendingPreference)
assert.match(pendingTable, /scope="row"[^>]*>未排教練[\s\S]*指定教練未排定[\s\S]*未付款/)
assert.equal((pendingTable.match(/aria-label="2026-12-16 未排教練 09:00 指定教練未排定 未付款 測試訂購人 查看訂單"/g) || []).length, 1)
const pendingCalendar = renderSchedule('week', 'calendar', pendingPreference)
assert.match(pendingCalendar, /指定教練未排定/)
assert.match(pendingCalendar, />未付款</)
const singleDayCoachHtml = renderSchedule('week', 'coaches', oneDay)
assert.ok(singleDayCoachHtml.includes(`>${oneDay.orderer_name}</span>`))
assert.ok(singleDayCoachHtml.includes(`title="${oneDay.sn}"`))
for (const type of ['equipment_assistance', 'photo']) {
  const serviceCoachHtml = renderSchedule('week', 'coaches', { ...oneDay, event_type: type })
  assert.ok(!serviceCoachHtml.includes(`>${oneDay.orderer_name}</span>`))
  assert.ok(!serviceCoachHtml.includes(`title="${oneDay.sn}"`))
}

for (const [mode, layout] of [['week', 'calendar'], ['month', 'calendar'], ['week', 'coaches']]) {
  const oneDayHtml = renderSchedule(mode, layout, oneDay)
  assert.doesNotMatch(oneDayHtml, /1\/1|連續 1 天|border-left:3px solid/)
  for (const eventType of ['photo', 'equipment_assistance']) {
    const serviceHtml = renderSchedule(mode, layout, { ...baseCourse, event_type: eventType, order_day_index: null })
    assert.doesNotMatch(serviceHtml, /3\/5|border-left:3px solid/)
    assert.match(serviceHtml, /連續 5 天（12\/14–12\/18）/)
  }
}
console.log('PASS actual day, week, two-week, month, coach and sidebar views: order-day badges, summary, stable color and single-day exclusions')

// 單板／雙板標籤：月曆格用一字（單/雙/?），週、日視圖用完整文字；照相等非課程不顯示。
for (const [discipline, short, label] of [['snowboard', '單', '單板'], ['ski', '雙', '雙板'], ['unknown', '?', '未分類']]) {
  const course = { ...oneDay, discipline }
  const month = renderSchedule('month', 'calendar', course)
  assert.ok(month.includes(`title="${label}" aria-label="${label}"`), `month badge ${label}`)
  assert.ok(month.includes(`>${short}</span>`), `month short ${short}`)
  for (const mode of ['week', 'day']) {
    assert.ok(renderSchedule(mode, 'calendar', course).includes(`>${label}</span>`), `${mode} badge ${label}`)
  }
}
assert.doesNotMatch(renderSchedule('week', 'calendar', oneDay), /title="(單板|雙板|未分類)"/)
assert.doesNotMatch(renderSchedule('week', 'calendar', { ...oneDay, event_type: 'photo', discipline: 'unknown' }), /title="未分類"/)
console.log('PASS calendar discipline badge: compact in month, full label in week/day, hidden without data or for photo')

// 教練排班表也顯示單板／雙板（與日期檢視同一個 DisciplineBadge）；非課程與無資料不顯示。
for (const [discipline, label] of [['snowboard', '單板'], ['ski', '雙板'], ['unknown', '未分類']]) {
  const coachDiscipline = renderToStaticMarkup(coachTable.default({ ...props, bookings: [{ ...booking, event_type: 'course', discipline }] }))
  assert.ok(coachDiscipline.includes(`title="${label}"`), `coach table badge ${label}`)
  assert.ok(coachDiscipline.includes(`>${label}</span>`), `coach table label ${label}`)
  assert.ok(coachDiscipline.includes(`${label} 查看訂單`), `coach table aria-label ${label}`)
}
const noDiscipline = renderToStaticMarkup(coachTable.default({ ...props, bookings: [{ ...booking, event_type: 'course' }] }))
assert.doesNotMatch(noDiscipline, /title="(單板|雙板|未分類)"/)
for (const eventType of ['photo', 'equipment_assistance']) {
  assert.doesNotMatch(renderToStaticMarkup(coachTable.default({ ...props, bookings: [{ ...booking, event_type: eventType, discipline: 'snowboard' }] })), /title="單板"/)
}
console.log('PASS coach schedule table discipline badge: shown for courses, hidden for photo/equipment assistance and missing data')

// 透過 SchedulingPage 教練檢視整合渲染：課程顯示板型，且按鈕 aria-label 帶板型。
{
  const viaPage = renderSchedule('week', 'coaches', { ...oneDay, event_type: 'course', discipline: 'ski' })
  assert.ok(viaPage.includes('title="雙板"') && viaPage.includes(`雙板 ${oneDay.orderer_name} 查看訂單`), 'SchedulingPage coach view shows discipline')
  assert.doesNotMatch(renderSchedule('week', 'coaches', { ...oneDay, event_type: 'course', discipline: undefined }), /title="(單板|雙板|未分類)"/)
}
console.log('PASS SchedulingPage coach view discipline badge')
