const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const loadSiteLocale = require('./helpers/site-locale-harness.cjs')

const root = path.resolve(__dirname, '..')
const helper = fs.readFileSync(path.join(root, 'src/utils/staffLinkCourseName.ts'), 'utf8')
const context = vm.createContext({ exports: {} })
vm.runInContext(ts.transpileModule(helper, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
} }).outputText, context)
const { staffLinkCourseName } = context.exports

const lesson = Object.freeze({
  courseTypeId: 1, courseTemplateId: 9, date: '2027-01-05', timeSlotStart: '09:00',
  timeSlotEnd: '12:00', price: 10000, coachFee: 800,
})
const translate = (scope, key, source) => {
  assert.ok(source && typeof source === 'string', 'SiteLocale cannot look up an omitted source name')
  assert.equal(key, 'name')
  return scope === 'template:9' && source === '滑雪半日' ? 'Half-day skiing' : source
}
const expected = { templates: { 9: '滑雪半日' }, types: { 1: '滑雪' } }
assert.equal(staffLinkCourseName(lesson, translate, 'Lesson', expected), 'Half-day skiing')
assert.equal(staffLinkCourseName({ ...lesson, courseTypeName: '滑雪' }, translate, 'Lesson', expected), 'Half-day skiing')
assert.equal(staffLinkCourseName({ ...lesson, courseTemplateName: 'Stored template' }, translate, 'Lesson', expected), 'Stored template')
assert.equal(staffLinkCourseName({ ...lesson, courseTypeName: '滑雪' }, translate, 'Lesson'), '滑雪')
assert.equal(staffLinkCourseName({ ...lesson, courseTemplateName: '  ' }, translate, 'Lesson', { types: expected.types }), '滑雪')

const missingName = () => assert.fail('Unknown/removed course must use a local fallback without looking up an omitted name')
for (const [language, label] of [['zh-Hant', '課程'], ['en', 'Lesson'], ['ja', 'レッスン']]) {
  const { t } = loadSiteLocale(React, language).useSiteLocale()
  assert.equal(staffLinkCourseName(lesson, missingName, t('課程'), {}), label)
  assert.equal(staffLinkCourseName(undefined, missingName, t('課程')), label)
}
assert.equal(lesson.price + lesson.coachFee, 10800)
assert.equal(Object.hasOwn(lesson, 'courseTemplateName'), false)
assert.equal(Object.hasOwn(lesson, 'courseTypeName'), false)
console.log('PASS staff-link course names, translated fallback and unchanged checkout fields')
