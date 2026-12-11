const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const file = 'CoachWorkloadPanel.tsx'
const source = fs.readFileSync(path.join(__dirname, '../src/admin/components', file), 'utf8')
const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
const wanted = new Set(['formatHours', 'disciplineLabel', 'csvCell', 'DisciplineLine', 'lessonsCsv', 'CoachLessonTable'])
const picked = ast.statements.filter(node => {
  if (ts.isFunctionDeclaration(node)) return wanted.has(node.name?.text)
  if (ts.isVariableStatement(node)) return node.declarationList.declarations.some(item => wanted.has(item.name.getText(ast)))
  return false
}).map(node => node.getText(ast).replace(/^export /, ''))
assert.equal(picked.length, wanted.size)
const { outputText } = ts.transpileModule(
  `${picked.join('\n')}\nexports.DisciplineLine = DisciplineLine; exports.lessonsCsv = lessonsCsv; exports.CoachLessonTable = CoachLessonTable`,
  { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 } },
)
const context = { React, exports: {} }
vm.runInNewContext(outputText, context)
const { DisciplineLine, lessonsCsv, CoachLessonTable } = context.exports
const line = seconds => renderToStaticMarkup(React.createElement(DisciplineLine, { seconds }))

const withoutUnknown = line({ snowboard: 3 * 3600, ski: 5400, unknown: 0 })
assert.match(withoutUnknown, /單板 3 小時 · 雙板 1.5 小時/)
assert.doesNotMatch(withoutUnknown, /未分類/)
assert.match(line({ snowboard: 0, ski: 0, unknown: 7200 }), /單板 0 小時 · 雙板 0 小時 · 未分類 2 小時/)

const lesson = {
  booking_id: 7, date: '2026-12-02', start_time: '09:00', end_time: '12:00', seconds: 10800, order_sn: '20261201-0042',
  campus: 'QA 校區', resort: 'QA 雪場', course_name: '=QA, "團體" 課', discipline: 'unknown',
  status: 'completed', status_label: '已完成', specified: true, payment_status: 'unpaid', payment_status_label: '未付款',
  shared_class: true, merged_rows: 3,
}
const csv = lessonsCsv([lesson])
assert.ok(csv.startsWith('﻿日期,開始,結束,時數,訂單編號'))
assert.match(csv, /\r\n2026-12-02,09:00,12:00,3,20261201-0042,QA 校區,QA 雪場,"'=QA, ""團體"" 課",未分類,已完成,是,未付款,是（3 筆預約合計 1 堂）\r\n$/)

const table = renderToStaticMarkup(React.createElement(CoachLessonTable, { lessons: [lesson] }))
assert.match(table, /20261201-0042/)
assert.match(table, /09:00–12:00/)
assert.match(table, /未分類/)
assert.match(renderToStaticMarkup(React.createElement(CoachLessonTable, { lessons: [] })), /沒有計入統計的堂次/)

const panel = source.slice(source.indexOf('function CoachLessons('))
assert.match(panel, /enabled: open/)
assert.match(panel, /retry: false/)
assert.match(panel, /refetchOnWindowFocus: false/)
assert.match(panel, />重試</)
assert.doesNotMatch(source, /setInterval|refetchInterval/)
assert.match(source, /總時數＝已排課（含未來、含未付款）；已完課＝已按完課；勾「只算到今天」就只算到今天。/)
console.log('PASS coach workload discipline line, lesson table and CSV')
