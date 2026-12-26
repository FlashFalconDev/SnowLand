const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')

const source = fs.readFileSync(path.join(__dirname, '../src/pages/site/MembershipPage.jsx'), 'utf8')
const component = source.slice(source.indexOf('function PreCourseForm('), source.indexOf('function MissingStudents('))
const compiled = ts.transpileModule(component, {
  fileName: 'member.jsx', compilerOptions: { jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
}).outputText
function find(node, predicate) {
  if (!node || typeof node !== 'object') return null
  if (predicate(node)) return node
  for (const child of React.Children.toArray(node.props?.children)) {
    const match = find(child, predicate)
    if (match) return match
  }
  return null
}
async function verify(language, excluded = false) {
  const locale = require('./helpers/site-locale-harness.cjs')(React, language)
  const t = locale.useSiteLocale().t
  const form = {
    id: 101, age_range: '25-35y', insurance_data: { full_name: 'Alex Example' },
    snowboard_skills: [], ski_skills: [], waiver_completed: false,
    ...(excluded ? { insurance_eligibility: { reason: 'manual' } } : {}),
  }
  const states = [], calls = []
  let cursor = 0
  const context = vm.createContext({
    React, ageOptions: ['25-35y'], ageLabel: value => value, birthDateStatus: () => ({ age: null, error: '' }),
    useSiteLocale: locale.useSiteLocale,
    useState: initial => {
      const index = cursor++
      if (!(index in states)) states[index] = typeof initial === 'function' ? initial() : initial
      return [states[index], value => { states[index] = typeof value === 'function' ? value(states[index]) : value }]
    },
    requestJson: async (url, options) => {
      calls.push({ url, body: JSON.parse(options.body) })
      return { message: '已儲存' }
    },
  })
  vm.runInContext(compiled, context)
  const render = () => {
    cursor = 0
    return context.PreCourseForm({ form, waiverDocument: {}, skillOptions: {}, onSaved: async () => {} })
  }
  const button = label => find(render(), node => node.type === 'button' && node.props.children === t(label))
  button('填寫／修改資料').props.onClick()
  const expected = excluded ? t('學員姓名') : {
    'zh-Hant': '被保險人中文姓名（與證件一致）',
    en: 'Insured person’s full name (as shown on ID)',
    ja: '被保険者氏名（身分証明書と一致）',
  }[language]
  const label = find(render(), node => node.type === 'label' && React.Children.toArray(node.props.children).includes(expected))
  assert.ok(label, expected)
  const input = find(label, node => node.type === 'input')
  assert.equal(input.props.value, 'Alex Example')
  assert.equal(input.props.type, 'text')
  input.props.onChange({ target: { value: '' } })
  assert.equal(button('儲存課前資料').props.disabled, true)
  find(render(), node => node.type === 'label' && React.Children.toArray(node.props.children).includes(expected))
    .props.children[1].props.onChange({ target: { value: 'Jamie Example' } })
  assert.equal(button('儲存課前資料').props.disabled, false)
  await button('儲存課前資料').props.onClick()
  assert.equal(calls.length, 1)
  assert.equal(calls[0].url, '/member-center/')
  assert.equal(calls[0].body.action, 'update_pre_course_form')
  assert.equal(calls[0].body.insurance_data.full_name, 'Jamie Example')
  assert.equal(locale.translateSiteText(language, '被保險人姓名（與證件一致）'),
    language === 'zh-Hant' ? '被保險人姓名（與證件一致）' : locale.translateSiteText(language, '被保險人中文姓名（與證件一致）'))
}
async function main() {
  for (const language of ['zh-Hant', 'en', 'ja']) await verify(language)
  await verify('zh-Hant', true)
  console.log('PASS insured name input label, original translations, excluded form and English-name save payload')
}
main().catch(error => { console.error(error); process.exitCode = 1 })
