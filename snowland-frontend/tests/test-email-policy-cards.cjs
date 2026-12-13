const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const read = name => fs.readFileSync(path.join(__dirname, '../src/admin', name), 'utf8')
function load(source, req) {
  const exports = {}
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  })
  vm.runInNewContext(outputText, { React, exports, require: req })
  return exports
}

const labels = { subject: '信件標題', intro: '開頭說明', button: '按鈕文字', fallback_hint: '連結備用說明',
  validity_line: '有效期限說明', footer: '結尾提醒' }
const defaults = { subject: '{brand} 會員密碼重設', intro: '預設開頭', button: '重設密碼', fallback_hint: '預設備用',
  validity_line: '此連結 {validity}內有效', footer: '預設結尾' }
const policy = {
  texts: { subject: '', intro: '自訂開頭', button: '', fallback_hint: '', validity_line: '', footer: '' },
  defaults, labels, limits: { subject: 80, intro: 300, button: 20, fallback_hint: 300, validity_line: 300, footer: 300 },
  copy_emails: ['lily@example.com'], max_copy_emails: 3,
  copy_events: { order_created: true, payment_confirmed: false, amendment_notice: true },
  copy_event_labels: { order_created: '訂單成立', payment_confirmed: '付款完成', amendment_notice: '改單／補款／退款回執' },
  updated_at: null,
}

function setup() {
  const state = []
  let cursor = 0
  const calls = []
  const mocks = {
    react: { ...React, useState(initialValue) {
      const index = cursor++
      if (!(index in state)) state[index] = initialValue
      return [state[index], value => { state[index] = value }]
    } },
    '@tanstack/react-query': {},
    '@/utils/tenant': {},
    '../api/emailPolicy': {
      resetTextKeys: Object.keys(labels),
      emailPolicyError: error => error.message,
      saveEmailPolicy: async payload => { calls.push(['save', payload]); return { ...policy, ...payload } },
      previewEmailPolicy: async texts => { calls.push(['preview', texts]); return { subject: '預覽標題', html: '<p>hi</p>' } },
      restoreEmailPolicy: async key => { calls.push(['restore', key]); return policy },
    },
  }
  const mod = load(read('pages/EmailPolicyCards.tsx'), name => mocks[name])
  const render = Component => () => { cursor = 0; return Component({ policy, onSaved() {} }) }
  return { reset: render(mod.ResetTextCard), copy: render(mod.CopyRecipientsCard), calls }
}

function find(element, predicate) {
  if (!React.isValidElement(element)) return undefined
  if (predicate(element)) return element
  return React.Children.toArray(element.props.children).map(child => find(child, predicate)).find(Boolean)
}
const button = (tree, label) => find(tree, element => element.type === 'button' && element.props.children === label)
const tick = () => new Promise(resolve => setImmediate(resolve))

;(async () => {
  const { reset, calls } = setup()
  const { copy, calls: copyCalls } = setup()
  const markup = renderToStaticMarkup(reset())
  for (const key of Object.keys(defaults)) assert.ok(markup.includes(`placeholder="${defaults[key]}"`), key)
  assert.match(markup, /value="自訂開頭"/)
  assert.match(markup, /必須保留 \{validity\}/)
  assert.doesNotMatch(markup, /<iframe/)

  button(reset(), '預覽（不寄信）').props.onClick()
  await tick()
  const withPreview = renderToStaticMarkup(reset())
  assert.match(withPreview, /<iframe[^>]*sandbox=""/)
  assert.match(withPreview, /預覽標題/)
  assert.equal(JSON.stringify(calls.at(-1)), JSON.stringify(['preview', policy.texts]))

  const restore = find(reset(), element => element.type === 'button' && element.props.children === '還原預設')
  restore.props.onClick()
  await tick()
  assert.deepEqual(calls.at(-1), ['restore', 'subject'])
  button(reset(), '全部還原預設').props.onClick()
  await tick()
  assert.deepEqual(calls.at(-1), ['restore', undefined])

  const copyMarkup = renderToStaticMarkup(copy())
  assert.match(copyMarkup, /副本信箱 3/)
  assert.doesNotMatch(copyMarkup, /副本信箱 4/)
  assert.match(copyMarkup, /value="lily@example.com"/)
  assert.match(copyMarkup, /訂單成立/)
  assert.match(copyMarkup, /付款完成/)
  button(copy(), '儲存副本設定').props.onClick()
  await tick()
  assert.equal(JSON.stringify(copyCalls.at(-1)), JSON.stringify(['save', { copy_emails: ['lily@example.com'], copy_events: policy.copy_events }]))

  const source = read('pages/EmailPolicyCards.tsx')
  assert.doesNotMatch(source, /setInterval|setTimeout|location\.reload|refetchInterval/)
  assert.match(source, /retry: false/)
  assert.match(source, /refetchOnWindowFocus: false/)
  assert.match(read('pages/EmailSettingsPage.tsx'), /<EmailPolicyCards \/>/)
  console.log('email policy cards ok')
})().catch(error => { console.error(error); process.exit(1) })
