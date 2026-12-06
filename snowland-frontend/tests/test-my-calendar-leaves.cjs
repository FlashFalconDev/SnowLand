const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const { JSDOM } = require('jsdom')
const React = require('react')
const { createRoot } = require('react-dom/client')
const ts = require('typescript')

const source = readFileSync(join(__dirname, '../src/admin/pages/my/MyCalendarPage.tsx'), 'utf8')
const code = ts.transpileModule(source, { compilerOptions: {
  jsx: ts.JsxEmit.ReactJSX,
  module: ts.ModuleKind.CommonJS,
} }).outputText

const booking = {
  id: 1, date: '2026-12-30', start_time: '09:00', end_time: '12:00', course_name: '測試課程',
  user_name: '測試學員', event_type: 'course', course_category: '單板', number_of_people: 1,
}
const leaveLabel = '休假（已核准）'

async function mount(t, months) {
  const { window } = new JSDOM('<main></main>')
  global.window = window
  global.document = window.document
  global.IS_REACT_ACT_ENVIRONMENT = true
  window.matchMedia = () => ({ matches: false })
  const container = document.querySelector('main')
  const root = createRoot(container)
  t.after(async () => {
    await React.act(async () => root.unmount())
    window.close()
    delete global.window
    delete global.document
    delete global.IS_REACT_ACT_ENVIRONMENT
  })

  class CalendarDate extends Date {
    constructor(...args) {
      super(...(args.length ? args : [2026, 11, 6]))
    }
  }
  const exports = {}
  const modules = {
    '@tanstack/react-query': {
      useQuery: ({ queryKey }) => ({ data: months[queryKey.at(-2)] }),
    },
    'react-router-dom': { useNavigate: () => () => {} },
    '../../api/extras': { coachScheduleVisibilityLabel: () => '可查看過往課程及未來 14 天的課程。' },
    '../../components/CoachCourseCategory': { default: () => null },
    '@/hooks/useSiteBasePath': { useSiteLink: path => path },
    '@/utils/learningProgress': { formatAbilityLevel: () => '-' },
  }
  vm.runInNewContext(code, { Date: CalendarDate, window, exports, require: id => modules[id] ?? require(id) })
  await React.act(async () => root.render(React.createElement(exports.default)))
  return {
    container,
    day: date => container.querySelector(`[role="button"][aria-label^="${date}"]`),
    detail: () => container.querySelectorAll('h3')[1].parentElement.parentElement,
    click: element => React.act(async () => element.click()),
  }
}

test('approved leave is visible on every covered day, separately from a scheduled course', async t => {
  const app = await mount(t, {
    '2026-12-01': {
      list: [booking], leaves: [{ start_date: '2026-12-29', end_date: '2026-12-31' }],
    },
  })
  for (const date of ['2026-12-29', '2026-12-30', '2026-12-31']) {
    assert.ok(app.day(date).textContent.includes(leaveLabel))
    assert.ok(app.day(date).getAttribute('aria-label').includes(leaveLabel))
  }
  assert.ok(!app.day('2026-12-28').textContent.includes(leaveLabel))
  assert.match(app.day('2026-12-30').querySelector('button').textContent, /09:00 單板/)

  await app.click(app.day('2026-12-29'))
  assert.ok(app.detail().textContent.includes(leaveLabel))
  assert.match(app.detail().textContent, /全天/)
  assert.doesNotMatch(app.detail().textContent, /當天沒有排課/)
  await app.click(app.day('2026-12-30'))
  assert.ok(app.detail().textContent.includes(leaveLabel))
  assert.match(app.detail().querySelector('button').textContent, /測試課程/)
})

test('moving to the next month shows its approved leave dates and fresh day details', async t => {
  const app = await mount(t, {
    '2026-12-01': { list: [], leaves: [{ start_date: '2026-12-31', end_date: '2026-12-31' }] },
    '2027-01-01': { list: [], leaves: [{ start_date: '2027-01-01', end_date: '2027-01-02' }] },
  })
  await app.click(app.day('2026-12-31'))
  await app.click(app.container.querySelector('[aria-label="月曆下一個月"]'))
  assert.match(app.detail().textContent, /選擇一天查看/)
  assert.ok(app.day('2027-01-01').textContent.includes(leaveLabel))
  assert.ok(app.day('2027-01-02').textContent.includes(leaveLabel))
  assert.ok(!app.day('2027-01-03').textContent.includes(leaveLabel))
})

for (const [label, calendar] of [
  ['empty leave list', { list: [booking], leaves: [] }],
  ['legacy response', { list: [booking] }],
]) {
  test(`the calendar keeps its course and empty-day presentation with the ${label}`, async t => {
    const app = await mount(t, { '2026-12-01': calendar })
    assert.ok(!app.container.textContent.includes(leaveLabel))
    assert.match(app.container.textContent, /僅列已回報付款或已付款課程。可查看過往課程及未來 14 天的課程。/)
    await app.click(app.day('2026-12-30'))
    assert.match(app.detail().textContent, /測試課程/)
    await app.click(app.day('2026-12-31'))
    assert.match(app.detail().textContent, /當天沒有排課/)
  })
}
