const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {join} = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const {renderToStaticMarkup} = require('react-dom/server')

const source = ts.createSourceFile('SchedulingPage.tsx',
  readFileSync(join(__dirname, '../src/admin/pages/SchedulingPage.tsx'), 'utf8'),
  ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
let groupCards
function walk(node) {
  if (ts.isJsxExpression(node) && node.expression?.getText(source).startsWith('selectedBookingGroups.map(')) {
    groupCards = node.expression.getText(source)
  }
  ts.forEachChild(node, walk)
}
walk(source)
assert.ok(groupCards)

const {outputText} = ts.transpileModule(`render = (selectedBookingGroups) => <>{${groupCards}}</>`, {
  compilerOptions: {jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020},
})
const context = {
  React, getOrderDaysSummary: () => '', getEventColor: () => '#000',
  getEventDetailCoachLabel: () => '教練：測試', STATUS_CLS: {}, STATUS_LABEL: {},
}
vm.runInNewContext(outputText, context)
const card = {start_time: '08:00', end_time: '08:30', coach_id: 1}
const assistance = {
  ...card, id: -1, event_type: 'equipment_assistance', course_name: '裝備協助（課程當日）',
  equipment_assistance_day_type: 'same_day', linked_course_date: '2026-12-14',
  linked_course: {booking_id: 1, course_name: '基礎滑行', start_time: '09:00:00', end_time: '15:00:00'},
}
function render(bookings) {
  return renderToStaticMarkup(context.render([{key: 'group', groupId: 1, bookings}]))
}
const photography = {...card, id: 2, event_type: 'photo', course_name: '測試旅拍', user_name: '測試學員'}
const photoOnly = render([photography])
assert.match(photoOnly, />測試學員<\/div>/)
assert.match(photoOnly, />攝影<\/span>.*測試旅拍/)
assert.doesNotMatch(photoOnly, /堂課|第\s*\d*\s*堂/)

const html = render([
  assistance,
  {...card, id: 1, event_type: 'course', course_name: '基礎滑行'},
  photography,
  {...card, id: 3, event_type: 'course', course_name: '第二堂', equipment: 'assistDuringCourse'},
])
assert.match(html, /共 2 堂課/)
assert.match(html, /加購裝備協助（課程當日）.*對應正課：2026-12-14 09:00–15:00 基礎滑行.*堂課 1.*基礎滑行.*攝影.*測試旅拍.*堂課 2.*第二堂.*含課內協助/)
assert.deepEqual([...html.matchAll(/>堂課 ([^<]*)<\/span>/g)].map(([, number]) => number), ['1', '2'])
assert.doesNotMatch(html, /小單/)
const previousDay = render([{...assistance, equipment_assistance_day_type: 'previous_day'}])
assert.match(previousDay, /加購裝備協助（課程前一日）.*對應正課：2026-12-14 09:00–15:00 基礎滑行/)
assert.doesNotMatch(previousDay, /堂課|第\s*\d*\s*堂/)
assert.doesNotMatch(previousDay, /<span[^>]*font-semibold[^>]*><\/span>/)
