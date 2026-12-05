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
const replacements = []
const originalHref = 'https://www.example.test/school/membership/orders?return_to=booking#details'
const browserWindow = {
  get google() { return window.google },
  location: { pathname: '/school/membership/orders', href: originalHref, replace: url => replacements.push(url) },
}
const translations = require('./helpers/site-locale-harness.cjs')(React)

const timers = new Map()
let timerId = 0
const globals = {
  document, window: browserWindow, navigator: window.navigator, localStorage: window.localStorage, URL, AbortController,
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
const browser = load('components/auth/inAppBrowser.ts')
const tenant = require('./helpers/tenant-harness.cjs')(browserWindow, window.localStorage)
const Login = load('components/auth/GoogleLoginButton.tsx', {
  './googleIdentity': sdk,
  './inAppBrowser': browser,
  '@/utils/requestDeadline': deadline,
  '@/utils/tenant': { ...tenant, currentClientCode: () => school },
  '../../hooks/useClient': { useClientInfo: () => ({ clientCode: school, clientInfo: { google_client_id: school + '.apps.googleusercontent.com' } }) },
  '../../contexts/SiteLocale': { useSiteLocale: () => ({ locale, t: key => translations.translateSiteText(locale, key) }) },
}).default
window.HTMLElement.prototype.getBoundingClientRect = () => ({ width: 350 })
const setUserAgent = value => Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value })

async function run() {
  setUserAgent('Mobile Safari/604.1 Line/15.10.0')
  await act(async () => root.render(React.createElement(React.StrictMode, null, React.createElement(Login))))
  const externalHref = originalHref.replace('#details', '&openExternalBrowser=1#details')
  assert.deepEqual(replacements, [])
  assert.equal(container.querySelector('a').href, externalHref)
  assert.equal(container.querySelector('a').textContent, '外部ブラウザで開く')
  assert.equal(document.querySelector('script'), null)

  browserWindow.location.href = externalHref
  await act(async () => root.render(React.createElement(Login)))
  assert.deepEqual(replacements, [])
  assert.equal(container.querySelector('a'), null)
  assert.equal(document.querySelector('script'), null)

  locale = 'en'
  browserWindow.location.href = originalHref
  for (const userAgent of ['Mobile Safari/604.1 [FBAN/FBIOS]', 'Instagram 390.0', 'Mozilla/5.0 (Linux; Android 15; wv)']) {
    setUserAgent(userAgent)
    await act(async () => root.render(React.createElement(Login)))
    assert.match(container.textContent, /Open this page in Safari or Chrome/)
    assert.equal(container.querySelector('a'), null)
    assert.equal(document.querySelector('script'), null)
  }
  assert.deepEqual(replacements, [])
  const copied = []
  Object.defineProperty(window.navigator, 'clipboard', { configurable: true, value: {
    writeText: async url => { copied.push(url) },
  } })
  await act(async () => container.querySelector('button').click())
  assert.deepEqual(copied, [originalHref])
  assert.equal(container.querySelector('[role=status]').textContent, 'Link copied')

  Object.defineProperty(window.navigator, 'clipboard', { configurable: true, value: {
    writeText: async () => { throw new Error('Clipboard denied') },
  } })
  await act(async () => container.querySelector('button').click())
  assert.equal(container.querySelector('[role=status]').textContent, 'Select and copy the URL below.')
  assert.equal(container.querySelector('input').readOnly, true)
  assert.equal(container.querySelector('input').value, originalHref)

  Object.defineProperty(window.navigator, 'clipboard', { configurable: true, value: undefined })
  await act(async () => container.querySelector('button').click())
  assert.equal(container.querySelector('input').value, originalHref)

  locale = 'zh-Hant'
  setUserAgent('Mozilla/5.0 Safari/605.1.15')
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
  locale = 'ja'
  await act(async () => root.render(React.createElement(Login)))
  assert.equal(renders.at(-1).locale, 'ja')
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

  const returnTo = '/another/membership/orders?return_to=booking#details'
  let signedIn = false
  await act(async () => root.render(React.createElement(Login, { returnTo, onLogin: () => { signedIn = true } })))
  fetchRequest = async () => ({ ok: true, json: async () => ({ code: 100, data: { name: 'Test member' } }) })
  await act(async () => initializations[1].callback({ credential: 'synthetic', state: 'another' }))
  assert.equal(signedIn, true)
  assert.equal(browserWindow.location.href, returnTo)

  await act(async () => root.unmount())
  assert.equal(timers.size, 0)
  console.log('PASS WebView handoff and copy, Google SDK retry and locale, school changes, deadlines, errors and return path')
}
let finished = false
run().then(() => { finished = true }, error => { console.error(error); process.exitCode = 1 })
process.on('beforeExit', () => {
  if (!finished && !process.exitCode) {
    console.error('Google sign-in test did not finish')
    process.exitCode = 1
  }
})
