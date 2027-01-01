const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const {JSDOM} = require('jsdom')
const React = require('react')
const {renderToStaticMarkup} = require('react-dom/server')
const ts = require('typescript')

function loadUtility(name) {
  const exports = {}
  const source = readFileSync(path.join(__dirname, `../src/utils/${name}.ts`), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } })
  vm.runInNewContext(outputText, { exports })
  return exports
}

const source = readFileSync(path.join(__dirname, '../src/pages/site/MembershipPage.jsx'), 'utf8')
const components = source.slice(source.indexOf('function PreCourseForm('), source.indexOf('function MissingStudents('))
const context = vm.createContext({
  React, useSiteLocale: require('./helpers/site-locale-harness.cjs')(React).useSiteLocale,
  ageOptions: ['25-35y'], ageLabel: value => value,
  ...loadUtility('participantAge'), ...loadUtility('insuranceIdentity'),
  WaiverSignaturePad: () => React.createElement('button', {type: 'button'}, 'QA 手寫簽名板'),
})
vm.runInContext(ts.transpileModule(components, {
  fileName: 'MembershipPage.jsx', compilerOptions: {jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020},
}).outputText, context)

const submission = {
  id: 42, student_number: 1, age_range: '25-35y', insurance_data: {full_name: 'QA 學員'},
  snowboard_skills: [], ski_skills: [], waiver_completed: false,
}
const waiver = {
  title: 'QA 聲明書', body: 'QA 公開聲明書正文', version: 'QA-W1', questions: [
    {key: 'insurance-question', title: 'QA 投保自訂題目', section: 'insurance', kind: 'text'},
  ],
}
const notice = {title: 'QA 保險說明', body: 'QA 公開保險正文\n第二段', version: 'QA-I1', status: 'active', is_draft: false}

function descendants(node) {
  if (!React.isValidElement(node)) return []
  return [node, ...React.Children.toArray(node.props.children).flatMap(descendants)]
}

function render(insuranceNotice, waiverDocument = waiver, processingStatus, editing = true, form = {}, interact) {
  // Open the form through the same click handler used on the member page.
  const states = []
  let cursor = 0
  context.useState = initial => {
    const index = cursor++
    if (!(index in states)) states[index] = typeof initial === 'function' ? initial() : initial
    return [states[index], next => { states[index] = typeof next === 'function' ? next(states[index]) : next }]
  }
  const props = {form: {...submission, insurance_processing_status: processingStatus, ...form}, insuranceNotice, waiverDocument, skillOptions: {},
    orderPlaces: [{id: 43, automatic: true, label: 'QA 同單課程'}]}
  const closed = context.PreCourseForm(props)
  if (!editing) return renderToStaticMarkup(closed)
  const edit = React.Children.toArray(closed.props.children).flatMap(child =>
    child.type === React.Fragment ? React.Children.toArray(child.props.children) : [child],
  ).find(child => child.type === 'button')
  edit.props.onClick()
  const rerender = () => {
    cursor = 0
    return context.PreCourseForm(props)
  }
  if (interact) interact(rerender)
  return renderToStaticMarkup(rerender())
}

const both = render(notice)
assert.ok(both.includes(notice.title))
assert.ok(both.includes(notice.body))
const {document} = new JSDOM(both).window
const noticeHeading = [...document.querySelectorAll('h6')].find(heading => heading.textContent === notice.title)
const noticeBody = noticeHeading?.nextElementSibling
assert.ok(noticeBody?.matches('.max-h-72.overflow-y-auto.whitespace-pre-wrap'), 'insurance notice body scrolls below its heading')
assert.equal(noticeBody.textContent, notice.body)
assert.match(both, /QA 公開聲明書正文/)
assert.ok(both.indexOf('QA 公開保險正文') < both.indexOf('QA 公開聲明書正文'))
assert.match(both, /被保險人中文姓名（與證件一致）/)
assert.match(both, /QA 投保自訂題目/)
assert.match(both, /QA 手寫簽名板/)

for (const unpublished of [undefined, {...notice, status: 'draft'}, {...notice, is_draft: true}]) {
  const html = render(unpublished)
  assert.doesNotMatch(html, /QA 保險說明|QA 公開保險正文/)
  assert.match(html, /QA 公開聲明書正文/)
  assert.match(html, /QA 投保自訂題目/)
}

const onlyNotice = render(notice, {title: '', body: '', version: '', questions: []})
assert.match(onlyNotice, /QA 公開保險正文/)
assert.doesNotMatch(onlyNotice, /QA 公開聲明書正文|QA 手寫簽名板/)
for (const status of ['pending_review', 'ineligible', 'unknown']) {
  const html = render(notice, waiver, status, false)
  assert.match(html, /投保作業：待行政確認/)
  assert.doesNotMatch(html, /不符投保資格|ineligible/)
}

const snowlandForm = {
  insurance_document: {version: 0, id_type: 'national_id'}, snowland_waiver_rules: true,
  minor_insurance_rollout_enabled: true,
  insurance_data: {...submission.insurance_data, birth_date: '1998-01-01'},
  insurance_eligibility: {status: 'eligible', reason: 'eligible'}, insurance_eligibility_reference_date: '2026-12-08',
}
const snowlandWaiver = {...waiver, reference_date: '2026-12-07'}
const snowland = render(notice, snowlandWaiver, 'pending', true, snowlandForm, rerender => {
  const select = () => descendants(rerender()).find(node => node.type === 'select' && node.props.value === 'national_id')
  assert.ok(descendants(select()).some(node => node.type === 'option' && node.props.value === 'non_resident'))
  const number = descendants(rerender()).find(node => node.type === 'input' && node.props.type === 'password')
  number.props.onChange({target: {value: 'QA INVALID'}})
  select().props.onChange({target: {value: 'non_resident'}})
  assert.ok(!descendants(rerender()).some(node => node.type === 'input' && node.props.type === 'password'))
  const residency = descendants(rerender()).find(node => node.type === 'select' && node.props.value === 'non_resident')
  residency.props.onChange({target: {value: 'national_id'}})
  const restored = descendants(rerender()).find(node => node.type === 'input' && node.props.type === 'password')
  assert.equal(restored.props.value, '')
  select().props.onChange({target: {value: 'non_resident'}})
})
const minorCoverage = '依本次保險方案的保障內容，未滿 15 歲的兒童不包含死亡及失能保險金給付，其餘保障項目及理賠範圍則依保險公司正式保單條款為準。'
const legacyMinor = {
  ...snowlandForm,
  insurance_data: {...snowlandForm.insurance_data, birth_date: '2016-01-01'},
  insurance_eligibility: {status: 'ineligible', reason: 'under_15'},
  minor_insurance_rollout_enabled: false,
}
for (const editing of [false, true]) {
  const html = render(notice, snowlandWaiver, 'pending', editing, legacyMinor)
  assert.match(html, /本次不提供保險（未滿 15 歲）/)
  assert.doesNotMatch(html, /加保截止|已截止|通訊地址|type="password"/)
  assert.ok(!html.includes(minorCoverage))
  if (editing) {
    assert.match(html, /SnowLand 未滿 15 歲學員及非台灣居民不提供保險/)
    assert.match(html, /同一學員檔案會自動帶入：QA 同單課程/)
  }
}
const beforeRollout = render(notice, snowlandWaiver, 'pending', true, {
  ...legacyMinor, minor_insurance_rollout_enabled: true,
})
assert.match(beforeRollout, /本次不提供保險（未滿 15 歲）/)
assert.doesNotMatch(beforeRollout, /加保截止|已截止|QA 同單課程/)
assert.ok(beforeRollout.includes(minorCoverage))
const afterRollout = render(notice, snowlandWaiver, 'pending', true, {
  ...legacyMinor, minor_insurance_rollout_enabled: true,
  insurance_eligibility: {status: 'eligible', reason: 'eligible'},
})
assert.match(afterRollout, /QA 投保自訂題目/)
assert.match(afterRollout, /同一學員檔案會自動帶入：QA 同單課程/)
assert.ok(afterRollout.includes(minorCoverage))
assert.ok(snowland.includes(minorCoverage))
assert.match(snowland, /非台灣居民不提供保險，仍須完成課前資料及聲明書。/)
assert.match(snowland, /本次不提供保險（非台灣居民）/)
assert.doesNotMatch(snowland, /type="password"|通訊地址|QA 投保自訂題目/)
assert.match(snowland, /QA 公開聲明書正文/)
assert.match(snowland, /QA 手寫簽名板/)
assert.match(snowland, /緊急聯絡人/)

const savedNonResident = render(notice, snowlandWaiver, 'pending', true, {
  ...snowlandForm,
  insurance_data: {...snowlandForm.insurance_data, insurance_residency: 'non_resident'},
  insurance_eligibility: {status: 'ineligible', reason: 'non_resident'},
})
assert.match(savedNonResident, /<option value="" disabled="">請選擇證件類型/)
assert.match(savedNonResident, /本次不提供保險（非台灣居民）/)

const birthday = render(notice, snowlandWaiver, 'pending', true, snowlandForm, rerender => {
  const birth = () => descendants(rerender()).find(node => node.type === 'input' && node.props.type === 'date')
  birth().props.onChange({target: {value: '2011-12-09'}})
  const under15 = renderToStaticMarkup(rerender())
  assert.match(under15, /QA 投保自訂題目/)
  assert.match(under15, /通訊地址/)
  assert.equal(under15.split(minorCoverage).length - 1, 2, 'common and individual notices')
  birth().props.onChange({target: {value: '2011-12-08'}})
})
assert.equal(birthday.split(minorCoverage).length - 1, 1, 'only common notice on the 15th birthday')
assert.match(birthday, /QA 投保自訂題目/)
assert.match(birthday, /QA 手寫簽名板/)
for (const label of ['被保險人中文姓名（與證件一致）', '出生年月日（西元）', '身分證統一編號', '緊急聯絡人姓名', '緊急聯絡人電話', '聯絡電話']) assert.match(birthday, new RegExp(label))
for (const hint of ['台灣籍學員：請填寫國民身分證統一編號。', '持有台灣居留證之外籍學員：請填寫居留證上的統一證號。', '請確保填寫資料與本人有效身分證件一致，以利保險投保作業。']) assert.match(birthday, new RegExp(hint))
assert.doesNotMatch(savedNonResident, /被保險人中文姓名（與證件一致）|請確保填寫資料與本人有效身分證件一致/)
assert.match(savedNonResident, /學員姓名/)
assert.match(savedNonResident, /非台灣居民（無台灣居留證，不提供保險）/)
console.log('PASS public documents, eligibility, residency changes and the lesson-day birthday boundary')
