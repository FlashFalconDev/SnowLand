const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const source = name => readFileSync(join(__dirname, '../src/admin', name), 'utf8')
const context = { React, exports: {} }
vm.runInNewContext(ts.transpileModule(source('components/CoachCourseCategory.tsx'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React },
}).outputText, context)

const label = name => renderToStaticMarkup(React.createElement(context.exports.default, { name }))
assert.match(label('單板'), />單板<\/span>/)
assert.match(label('雙板'), />雙板<\/span>/)
assert.equal(label(''), '')

for (const page of ['PendingConfirmationsPage', 'MyCoursesPage']) {
  assert.match(source(`pages/my/${page}.tsx`),
    /item\.bookings\.map\([\s\S]*?<CoachCourseCategory name=\{item\.course_category\} \/>/)
}
const calendar = source('pages/my/MyCalendarPage.tsx')
assert.match(calendar, /\[b\.course_category, b\.user_name\]/)
assert.match(calendar, /isEquipment \? \([\s\S]*?\) : <CoachCourseCategory name=\{b\.course_category\} \/>/)
