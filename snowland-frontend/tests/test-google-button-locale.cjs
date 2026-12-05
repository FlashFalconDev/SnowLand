const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { createRoot } = require('react-dom/client')
const { JSDOM } = require('jsdom')

const dom = new JSDOM('<main></main>', { url: 'http://localhost/school/login' })
global.window = dom.window
global.document = dom.window.document
global.IS_REACT_ACT_ENVIRONMENT = true
const container = document.querySelector('main')
const root = createRoot(container)
const { act } = React

const timers = new Map()
let timerId = 0
const globals = {
  document, window, navigator: window.navigator, AbortController,
  setTimeout: (fn, ms) => { timers.set(++timerId, { fn, ms }); return timerId },
  clearTimeout: id => timers.delete(id),
  ResizeObserver: class { observe() {} disconnect() {} },
}
function expire(ms) {
  const matches = [...timers.entries()].filter(([, timer]) => timer.ms === ms)
  assert.equal(matches.length, 1, 'Exactly one timer with this deadline should remain')
  timers.delete(matches[0][0])
  matches[0][1].fn()
}
function load(file, dependencies = {}) {
  const source = fs.readFileSync(path.resolve(__dirname, '..', 'src', file), 'utf8')
  const scope = { ...globals, React, fetch: (...args) => fetchRequest(...args), exports: {},
    require: name => name === 'react' ? React : dependencies[name] }
  vm.runInNewContext(ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
  }).outputText, scope)
  return scope.exports
}

let fetchRequest
let school = 'school'
let locale = 'ja'
const sdk = load('components/auth/googleIdentity.ts')
const deadline = load('utils/requestDeadline.ts')
const Login = load('components/auth/GoogleLoginButton.tsx', {
  './googleIdentity': sdk,
  '@/utils/requestDeadline': deadline,
  '@/utils/tenant': { currentClientCode: () => school },
  '../../hooks/useClient': { useClientInfo: () => ({ clientCode: school, clientInfo: { google_client_id: school + '.apps.googleusercontent.com' } }) },
  '../../contexts/SiteLocale': { useSiteLocale: () => ({ locale, t: key => key }) },
}).default
window.HTMLElement.prototype.getBoundingClientRect = () => ({ width: 350 })

async function run() {
  await act(async () => root.render(React.createElement(Login)))
  const initialScript = document.querySelector('script')
  assert.ok(initialScript?.src.includes('/gsi/client'))
  await act(async () => expire(10000))
  assert.match(container.querySelector('[role=alert]').textContent, /載入逾時/)
  assert.equal(initialScript.isConnected, false)
  await act(async () => container.querySelector('button').click())
  await act(async () => document.querySelector('script').dispatchEvent(new window.Event('error')))
  assert.match(container.querySelector('[role=alert]').textContent, /無法載入/)

  const initializations = [], renders = []
  await act(async () => container.querySelector('button').click())
  await act(async () => {
    window.google = { accounts: { id: {
      initialize: settings => initializations.push(settings),
      renderButton: (_element, settings) => renders.push(settings),
    } } }
    document.querySelector('script').dispatchEvent(new window.Event('load'))
  })
  assert.equal(renders[0].locale, 'ja')
  for (const language of ['en', 'zh-Hant']) {
    locale = language
    await act(async () => root.render(React.createElement(Login)))
    assert.equal(renders.at(-1).locale, language === 'zh-Hant' ? 'zh_TW' : language)
  }
  assert.equal(initializations.length, 1)

  school = 'another'
  await act(async () => root.render(React.createElement(Login)))
  assert.equal(initializations[1].client_id, 'another.apps.googleusercontent.com')
  await act(async () => renders.at(-1).click_listener())
  assert.match(container.querySelector('[role=status]').textContent, /等待 Google/)
  await act(async () => expire(30000))
  assert.match(container.querySelector('[role=alert]').textContent, /Safari 或 Chrome/)
  assert.equal(container.querySelector('[role=status]'), null)

  let requests = 0
  fetchRequest = (url, options) => {
    requests++
    assert.equal(url, '/booking/another/api/google-login/')
    return new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
  }
  await act(async () => initializations[1].callback({ credential: 'synthetic', state: 'school' }))
  assert.equal(requests, 0)
  await act(async () => { initializations[1].callback({ credential: 'synthetic', state: 'another' }) })
  assert.match(container.querySelector('[role=status]').textContent, /登入中/)
  await act(async () => expire(15000))
  assert.match(container.querySelector('[role=alert]').textContent, /送出逾時/)
  assert.equal(container.querySelector('[role=status]'), null)
  assert.equal(requests, 1)

  fetchRequest = async () => ({ ok: false, json: async () => ({ error_code: 'audience_mismatch' }) })
  await act(async () => initializations[1].callback({ credential: 'synthetic', state: 'another' }))
  assert.match(container.querySelector('[role=alert]').textContent, /設定與此學校不符/)
  await act(async () => root.unmount())
  assert.equal(timers.size, 0)
  console.log('PASS Google SDK loading and retry, locale, school changes, popup and request deadlines, error classification')
}
let finished = false
run().then(() => { finished = true }, error => { console.error(error); process.exitCode = 1 })
process.on('beforeExit', () => {
  if (!finished && !process.exitCode) {
    console.error('Google sign-in test did not finish')
    process.exitCode = 1
  }
})
