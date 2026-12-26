// Real React effects and DOM events, with a strict synthetic transport.
// jsdom does not certify browser sandbox isolation or a vendor container.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const vm = require('node:vm')
const { JSDOM, ResourceLoader, VirtualConsole } = require('jsdom')
const React = require('react')
const { act } = React
const { createRoot } = require('react-dom/client')
const router = require('react-router-dom')
const { BrowserRouter, Routes, Route, useParams, useNavigate } = router
const src = path.resolve(__dirname, '../src')
const landing = 'https://snowland.tw/snowland/'
const key = 'snowland:tracking-preview:/snowland'
const liveKey = 'snowland:tracking-gtm:/snowland'
const frameSelector = 'iframe[title="SnowLand GTM isolated test"]'
const disabledSetting = { id: 42, status: 'active', location_key: 'site.tracking', content_type: 'setting', updated_at: '2026-12-22T00:00:00Z', start_at: null, end_at: null, metadata: { enabled: false, auto_events_disabled: true, ga4_id: '', meta_pixel_id: '' } }
const legacy = { ...disabledSetting, metadata: { enabled: true, auto_events_disabled: true, ga4_id: 'G-QA12345678', meta_pixel_id: '1234567890' } }
const syntheticGrant = () => ({ analytics: true, marketing: false, fingerprint: '1:preview:GTM-53Z559DD', settingIdentity: JSON.stringify([disabledSetting.id, disabledSetting.updated_at, null, null, true, '', '']), expires: Date.now() + 100000 })
const liveGrant = () => ({ ...syntheticGrant(), marketing: true, fingerprint: '1:gtm:GTM-53Z559DD' })

class NoNetwork extends ResourceLoader {
  fetch(url) {
    assert.match(url, /^data:text\/html,/, `Blocked unexpected resource: ${url}`)
    return null // No iframe code execution or external transport in jsdom.
  }
}

async function fixture({ url = landing, mode = true, initial = null, strict = false, gpc = false, skew = 0 } = {}) {
  // The visitor's clock; the synthetic server keeps the real one.
  class ClientDate extends Date { static now() { return Date.now() + skew } }
  const navigations = [], loads = []
  const virtualConsole = new VirtualConsole()
  // jsdom cannot navigate; its report is the evidence of a requested full load.
  virtualConsole.on('jsdomError', error => { if (/navigation/.test(error.message)) navigations.push(error.message); else console.error(error) })
  const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', { url, resources: new NoNetwork(), virtualConsole })
  const win = dom.window, document = win.document
  // React DOM needs the actual jsdom global window. The compiled application
  // modules receive only the synthetic browser and the explicitly fake API.
  global.window = win
  global.document = document
  global.IS_REACT_ACT_ENVIRONMENT = true
  Object.defineProperty(win.navigator, 'languages', { value: ['zh-TW'], configurable: true })
  if (gpc) Object.defineProperty(win.navigator, 'globalPrivacyControl', { value: true, configurable: true })
  if (initial) win.localStorage.setItem(mode === 'live' ? liveKey : key, JSON.stringify({ ...initial, expires: initial.expires + skew }))
  const requests = [], unexpectedFetches = [], resourceAttempts = [], frames = [], modules = new Map()
  win.fetch = (...args) => { unexpectedFetches.push(args); return Promise.resolve({ ok: true }) }
  let failFrame = false
  const append = document.body.appendChild.bind(document.body)
  document.body.appendChild = node => {
    if (node.matches?.(frameSelector)) {
      frames.push(node)
      if (failFrame) { failFrame = false; throw Error('Synthetic insertion failure') }
    }
    if (node.tagName === 'SCRIPT') { resourceAttempts.push(node.src); throw Error('External script forbidden') }
    return append(node)
  }
  const headAppend = document.head.appendChild.bind(document.head)
  document.head.appendChild = node => {
    // Live mode records the script without ever attaching it to the document.
    if (node.tagName === 'SCRIPT' && mode === 'live') { loads.push(node.src); return node }
    if (node.tagName === 'SCRIPT') { resourceAttempts.push(node.src); throw Error('External script forbidden') }
    return headAppend(node)
  }
  const fakeApi = {
    fetchSiteContent(params) {
      assert.equal(params.location_key, 'site.tracking')
      return new Promise((resolve, reject) => requests.push({ params, resolve, reject }))
    },
  }
  const fetch = async url => {
    assert.match(url, /^\/booking\/[^/]+\/api\/site-translations\/$/)
    return { ok: true, json: async () => ({ scopes: {} }) }
  }
  let refetch, setLanguage, navigate, hideTracking
  function load(file) {
    const filename = [file, file + '.js', file + '.jsx', file + '.ts', file + '.tsx'].find(candidate => fs.existsSync(candidate) && fs.statSync(candidate).isFile())
    assert.ok(filename, file)
    if (modules.has(filename)) return modules.get(filename)
    const mod = { exports: {} }; modules.set(filename, mod.exports)
    vm.runInNewContext(ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true, target: ts.ScriptTarget.ES2020 } }).outputText, {
      module: mod, exports: mod.exports, window: win, document, navigator: win.navigator, localStorage: win.localStorage, URL, Date: ClientDate, performance: win.performance, encodeURIComponent, AbortController, fetch, console, __SNOWLAND_GTM_PREVIEW__: mode === true, __SNOWLAND_GTM_LIVE__: mode === 'live',
      require(name) {
        if (name === 'react' || name === 'react/jsx-runtime') return require(name)
        if (name === 'react-router-dom') return router
        if (name.endsWith('/api/booking')) return fakeApi
        const resolved = name.startsWith('@/') ? path.join(src, name.slice(2)) : path.resolve(path.dirname(filename), name)
        const imported = load(resolved)
        if (name.endsWith('/hooks/useSiteContent')) return { ...imported, useSiteContent(...args) { const result = imported.useSiteContent(...args); refetch = result.refetch; return result } }
        return imported
      },
    }, { filename })
    modules.set(filename, mod.exports); return mod.exports
  }
  const { SiteLocaleProvider, useSiteLocale } = load(path.join(src, 'contexts/SiteLocale'))
  const { SiteBasePathContext } = load(path.join(src, 'components/site/SiteLink'))
  const SiteTracking = load(path.join(src, 'components/site/SiteTracking')).default
  const ClientSelectionPage = load(path.join(src, 'pages/ClientSelectionPage')).default
  const runtime = load(path.join(src, 'utils/siteTracking'))
  function Tenant() {
    const { clientCode } = useParams()
    const [show, setShow] = React.useState(true)
    hideTracking = setShow
    navigate = useNavigate()
    setLanguage = useSiteLocale().setPreference
    return React.createElement(SiteBasePathContext.Provider, { value: '/' + clientCode }, show && React.createElement(SiteTracking, { key: clientCode }), React.createElement('button', { onClick: () => navigate('/' + clientCode + '/booking') }, 'QA booking entry'))
  }
  const root = createRoot(document.getElementById('root'))
  const tree = React.createElement(BrowserRouter, null, React.createElement(SiteLocaleProvider, null, React.createElement(Routes, null,
    React.createElement(Route, { path: '/', element: React.createElement(ClientSelectionPage) }),
    React.createElement(Route, { path: '/:clientCode/*', element: React.createElement(Tenant) }),
  )))
  await act(async () => root.render(strict ? React.createElement(React.StrictMode, null, tree) : tree))
  async function resolve(index = requests.length - 1, items = undefined) {
    const request = requests[index]
    if (items === undefined) items = request.params.gtm_preview ? [disabledSetting] : []
    if (request.params.gtm_preview && Array.isArray(items)) items = items.map(row => ({
      ...row, gtm_preview_proof: {
        source: 'snowland-site-tracking-unique-v1', tenant: 'snowland', cardinality: 1,
        locale: request.params.locale, checked_at: new Date().toISOString(), nonce: request.params.gtm_nonce,
        id: row.id, updated_at: row.updated_at, start_at: row.start_at, end_at: row.end_at,
      },
    }))
    await act(async () => request.resolve(items))
  }
  async function reject(index = requests.length - 1) { await act(async () => requests[index].reject(Error('Synthetic settings failure'))) }
  async function click(text) {
    const button = [...document.querySelectorAll('button')].find(item => item.textContent === text)
    assert.ok(button, `Missing button ${text}`); await act(async () => button.click())
  }
  async function open() { if (!document.querySelector('aside input')) await click('隱私設定') }
  async function approve() {
    await open(); const inputs = document.querySelectorAll('aside input'); assert.equal(inputs.length, 1)
    if (!inputs[0].checked) await act(async () => inputs[0].click())
    await click('儲存選擇')
  }
  async function deny() { await open(); await click('全部拒絕') }
  async function storage(value, eventValue = value) {
    if (value === null) win.localStorage.removeItem(key); else win.localStorage.setItem(key, value)
    await act(async () => win.dispatchEvent(new win.StorageEvent('storage', { key, newValue: eventValue, storageArea: win.localStorage })))
  }
  return {
    win, document, requests, unexpectedFetches, frames, resourceAttempts, runtime, loads, navigations,
    frame: () => document.querySelector(frameSelector), resolve, reject, click, open, approve, deny, storage,
    failNextFrame: () => { failFrame = true },
    transition: (type, persisted = true) => act(async () => win.dispatchEvent(new win.PageTransitionEvent(type, { persisted }))),
    refetch: () => act(async () => refetch()), language: value => act(async () => setLanguage(value)),
    navigate: value => act(async () => navigate(value)), mount: value => act(async () => hideTracking(value)),
    async close() { await act(async () => root.unmount()); dom.window.close(); delete global.window; delete global.document; delete global.IS_REACT_ACT_ENVIRONMENT },
  }
}

function html(frame) { return decodeURIComponent(frame.src.slice(frame.src.indexOf(',') + 1)) }
function introCount(app) { return app.frames.filter(frame => html(frame).includes('snowland_intro_view')).length }
function receipt(app) { return JSON.parse(app.win.localStorage.getItem(key)) }

let passed = 0
async function check(name, fn, options) {
  if (process.argv[2] && !name.includes(process.argv[2])) return
  const app = await fixture(options)
  try { await fn(app); assert.deepEqual(app.resourceAttempts, []); passed++; console.log('PASS ' + name) }
  finally { await app.close() }
}

async function main() {
  await check('persisted pagehide/pageshow preserves operational withdrawal on the restored React page', async app => {
    await app.resolve(); await app.approve(); assert.ok(app.frame()); await app.open()
    const requests = app.requests.length
    await app.transition('pagehide'); assert.equal(app.frame(), null)
    await app.transition('pageshow'); assert.equal(app.frame(), null)
    assert.equal(app.document.querySelector('aside input').checked, true)
    await app.deny(); assert.equal(receipt(app).analytics, false, 'Restored page must write the withdrawal')
    assert.equal(app.frame(), null); assert.equal(app.requests.length, requests)
    await app.approve(); assert.ok(app.frame()); assert.equal(app.frames.length, 2)
  })
  await check('BFCache return reconciles cross-tab withdrawal, expired receipts and stale grant events without fetching', async app => {
    await app.resolve(); await app.approve(); await app.open(); const grant = receipt(app)
    await app.transition('pagehide'); assert.equal(app.frame(), null)
    const denied = JSON.stringify({ ...grant, analytics: false })
    // The frozen page need not receive storage events until restoration.
    app.win.localStorage.setItem(key, denied)
    const requests = app.requests.length
    await app.transition('pageshow'); assert.equal(app.document.querySelector('aside input').checked, false)
    await app.storage(denied, JSON.stringify(grant)); assert.equal(app.frame(), null)
    await app.deny(); assert.equal(receipt(app).analytics, false); assert.equal(app.requests.length, requests)
    await app.approve(); assert.ok(app.frame()); await app.open(); await app.transition('pagehide')
    app.win.localStorage.setItem(key, JSON.stringify({ ...receipt(app), expires: Date.now() - 1000 }))
    await app.transition('pageshow'); assert.equal(app.document.querySelector('aside input').checked, false)
    assert.equal(app.frame(), null); await app.deny(); assert.equal(receipt(app).analytics, false)
  })
  await check('initial in-flight decision cannot mount after persisted hide, even with an existing stored grant', async app => {
    const requests = app.requests.length
    await app.transition('pagehide'); await app.resolve(); assert.equal(app.frame(), null)
    await app.transition('pageshow'); assert.equal(app.frame(), null); assert.equal(app.requests.length, requests)
    await app.open(); assert.equal(app.document.querySelector('aside input').checked, true)
    await app.deny(); assert.equal(receipt(app).analytics, false)
  }, {initial: syntheticGrant()})
  await check('first settings response arriving after persisted restore does not reinstate the cached grant', async app => {
    const requests = app.requests.length
    await app.transition('pagehide'); await app.transition('pageshow'); await app.resolve()
    assert.equal(app.frame(), null); assert.equal(app.requests.length, requests)
    await app.open(); assert.equal(app.document.querySelector('aside input').checked, true)
    await app.deny(); assert.equal(receipt(app).analytics, false)
  }, {initial: syntheticGrant()})
  await check('pending result after BFCache return and stale result from before language change cannot reinitialize', async app => {
    await app.resolve(); await app.approve(); await app.refetch(); const stale = app.requests.length - 1
    await app.language('en'); const current = app.requests.length - 1
    await app.transition('pagehide'); assert.equal(app.frame(), null)
    await app.resolve(stale); assert.equal(app.frame(), null)
    const requests = app.requests.length
    await app.transition('pageshow'); assert.equal(app.frame(), null); assert.equal(app.requests.length, requests)
    await app.resolve(current); assert.equal(app.frame(), null); assert.equal(app.frames.length, 1)
    await app.language('zh-Hant'); await app.resolve(); await app.deny(); assert.equal(receipt(app).analytics, false)
  })
  await check('BFCache restore at a different address remains off, including return to the landing page', async app => {
    await app.resolve(); await app.approve(); await app.transition('pagehide')
    await app.navigate('/snowland/payment?order=QA_ORDER'); await app.transition('pageshow')
    assert.equal(app.frame(), null); assert.equal(app.document.querySelector('aside'), null)
    await app.navigate('/snowland/'); assert.equal(app.frame(), null); assert.equal(app.frames.length, 1)
  })
  await check('real locale effect and transient refetch preserve the same initialized synthetic container', async app => {
    await app.resolve(); await app.approve(); const first = app.frame(); assert.ok(first)
    await app.language('en'); assert.equal(app.frame(), first, 'Same-context locale refetch must not destroy the initialized frame')
    assert.equal(app.requests.at(-1).params.locale, 'en')
    assert.ok(app.document.querySelector('aside'), 'Privacy preference remains available during locale fetch')
    await app.resolve(); assert.equal(app.frame(), first)
    await app.language('zh-Hant'); await app.resolve(); assert.equal(app.frame(), first)
    await app.refetch(); assert.equal(app.frame(), first); await app.open(); await app.resolve(); assert.equal(app.frame(), first)
    assert.equal(introCount(app), 1); assert.equal(app.frames.length, 1)
  })
  await check('withdrawal controls remain operational during pending settings; no late result can recreate the frame', async app => {
    await app.resolve(); await app.approve(); const first = app.frame(); await app.open(); await app.refetch()
    assert.equal(app.frame(), first); assert.equal(app.document.querySelector('aside input').checked, true)
    const raw = app.win.localStorage.getItem(key)
    await app.click('儲存選擇'); assert.equal(app.win.localStorage.getItem(key), raw); assert.equal(app.frame(), first)
    await app.open(); await act(async () => app.document.querySelector('aside input').click())
    await app.click('儲存選擇'); assert.equal(receipt(app).analytics, false); assert.equal(app.frame(), null)
    await app.open(); assert.equal(app.document.querySelector('aside input').disabled, true)
    await app.resolve(); assert.equal(app.frame(), null); assert.equal(app.frames.length, 1)
    await app.approve(); assert.ok(app.frame()); assert.equal(app.frames.length, 2)
  })
  await check('stable setting identity survives translated presentation, changed setting identity retires the frame', async app => {
    await app.resolve(undefined, [disabledSetting]); await app.approve(); const first = app.frame(); assert.ok(first)
    await app.language('en'); assert.equal(app.frame(), first)
    await app.resolve(undefined, [{ ...disabledSetting, title: 'Synthetic translated title' }]); assert.equal(app.frame(), first)
    await app.language('zh-Hant'); await app.resolve(undefined, [disabledSetting]); assert.equal(app.frame(), first)
    await app.refetch(); assert.equal(app.frame(), first)
    await app.resolve(undefined, [{ ...disabledSetting, updated_at: '2026-12-22T00:01:00Z' }]); assert.equal(app.frame(), null)
    assert.equal(app.document.querySelector('aside input').checked, false, 'Changed setting cannot inherit old setting consent')
    await app.refetch(); await app.resolve(undefined, [disabledSetting]); assert.equal(app.frame(), null); assert.equal(app.frames.length, 1)
    await app.deny(); await app.approve(); assert.ok(app.frame()); assert.equal(app.frames.length, 2)
  })
  await check('a stored consent for an earlier setting cannot carry over to a different setting on a fresh document', async app => {
    await app.resolve(undefined, [disabledSetting]); assert.equal(app.frame(), null)
    assert.equal(app.document.querySelector('aside input').checked, false)
  }, {initial: {...syntheticGrant(), settingIdentity: 'absent'}})
  await check('malformed response and expired/ambiguous setting cannot become confirmed absence or revive a frame', async app => {
    await app.resolve(); await app.approve(); assert.ok(app.frame())
    await app.refetch(); await app.resolve(undefined, { unexpected: true }); assert.equal(app.frame(), null)
    await app.refetch(); await app.resolve(undefined, [{ ...disabledSetting, end_at: '2000-01-01T00:00:00Z' }]); assert.equal(app.frame(), null)
    await app.refetch(); await app.resolve(undefined, [{ metadata: { enabled: false } }]); assert.equal(app.frame(), null)
    await app.refetch(); await app.resolve(undefined, [disabledSetting, disabledSetting]); assert.equal(app.frame(), null)
    await app.refetch(); await app.resolve(); assert.equal(app.frame(), null); assert.equal(app.frames.length, 1)
  })
  await check('actual root redirect, rejection, Google-only consent, withdrawal and a fresh explicit grant', async app => {
    assert.equal(app.win.location.href, landing); assert.equal(app.frame(), null)
    await app.resolve(); assert.equal(app.frame(), null); assert.equal(app.document.querySelectorAll('aside input').length, 1)
    app.win.localStorage.setItem('snowland:tracking:/snowland', 'legacy-receipt-sentinel')
    app.win.localStorage.setItem('snowland:tracking-preview:/other', 'other-tenant-sentinel')
    app.win.localStorage.setItem('qaIdentity', 'QA_PERSON_QA_ORDER'); app.win.document.cookie = 'qaOrder=QA_ORDER; Secure'
    await app.deny(); assert.equal(app.frame(), null); assert.equal(receipt(app).analytics, false)
    await app.approve(); assert.ok(app.frame()); assert.equal(receipt(app).analytics, true); assert.equal(receipt(app).marketing, false)
    const documentSource = html(app.frame())
    for (const value of ['QA_PERSON', 'QA_ORDER', 'https://snowland.tw', 'facebook.com', 'google-analytics.com', 'googletagmanager.com']) assert.equal(documentSource.includes(value), false, value)
    assert.equal(app.win.gtag, undefined); assert.equal(app.win.dataLayer, undefined); assert.equal(app.win.fbq, undefined)
    await app.open(); assert.equal(app.document.querySelector('aside input').checked, true)
    await app.deny(); assert.equal(app.frame(), null); assert.equal(receipt(app).analytics, false)
    await app.approve(); assert.equal(introCount(app), 2)
    assert.equal(app.win.localStorage.getItem('snowland:tracking:/snowland'), 'legacy-receipt-sentinel')
    assert.equal(app.win.localStorage.getItem('snowland:tracking-preview:/other'), 'other-tenant-sentinel')
  }, { url: 'https://snowland.tw/' })

  await check('cross-tab withdrawal updates open preference UI; stale grant events do not reactivate', async app => {
    await app.resolve(); await app.approve(); await app.open(); assert.equal(app.document.querySelector('aside input').checked, true)
    const grant = receipt(app), denied = JSON.stringify({ ...grant, analytics: false })
    await app.storage(denied); assert.equal(app.frame(), null); assert.equal(app.document.querySelector('aside input').checked, false)
    await app.storage(denied, JSON.stringify(grant)); assert.equal(app.frame(), null); assert.equal(app.document.querySelector('aside input').checked, false)
    await app.storage(JSON.stringify(grant)); assert.ok(app.frame()); assert.equal(app.document.querySelector('aside input').checked, true)
    await app.storage(null); assert.equal(app.frame(), null); assert.equal(app.document.querySelector('aside input').checked, false)
    assert.equal(introCount(app), 2)
  })

  await check('cross-tab revoke during pending settings and stale async results remain stopped', async app => {
    await app.resolve(); await app.approve(); const grant = receipt(app)
    await app.refetch(); const stale = app.requests.length - 1; assert.ok(app.frame())
    await app.language('en'); const current = app.requests.length - 1; assert.notEqual(stale, current)
    const denied = JSON.stringify({ ...grant, analytics: false }); await app.storage(denied)
    await app.resolve(stale); assert.equal(app.frame(), null)
    await app.resolve(current); assert.equal(app.frame(), null)
    await app.storage(denied, JSON.stringify(grant)); assert.equal(app.frame(), null); assert.equal(introCount(app), 1)
    await app.language('zh-Hant'); await app.resolve(); await app.open(); assert.equal(app.document.querySelector('aside input').checked, false)
    await app.approve(); assert.ok(app.frame()); assert.equal(introCount(app), 2)
  })

  for (const [signal, enabled, disabled] of [['globalPrivacyControl', true, false], ['doNotTrack', '1', '0']]) {
    await check(`${signal} suspends active frame and requires a new explicit grant after the signal clears`, async app => {
      await app.resolve(); await app.approve(); assert.ok(app.frame())
      Object.defineProperty(app.win.navigator, signal, { value: enabled, configurable: true })
      await app.refetch(); assert.equal(app.frame(), null); await app.resolve(); await app.open()
      assert.equal(app.document.querySelector('aside input').checked, false); assert.equal(app.document.querySelector('aside input').disabled, true)
      Object.defineProperty(app.win.navigator, signal, { value: disabled, configurable: true })
      await app.storage(JSON.stringify(receipt(app))); assert.equal(app.frame(), null, 'Delayed unchanged receipt cannot re-arm a privacy-blocked frame')
      await app.refetch(); await app.resolve(); assert.equal(app.frame(), null)
      await app.deny(); await app.approve(); assert.ok(app.frame()); assert.equal(introCount(app), 2)
    })
  }

  await check('sensitive SPA navigation during suspension cancels resume, even after returning before settings settle', async app => {
    await app.resolve(); await app.approve(); await app.refetch(); assert.ok(app.frame())
    await app.navigate('/snowland/membership/orders?order=QA_ORDER#QA_PERSON'); await app.navigate('/snowland/')
    await app.resolve(); assert.equal(app.frame(), null); assert.equal(introCount(app), 1)
    await app.deny(); await app.approve(); assert.ok(app.frame())
    for (const route of ['/snowland/login', '/snowland/contact', '/snowland/membership', '/snowland/booking', '/snowland/history', '/snowland/payment?order=QA_ORDER', '/snowland/console/orders', '/snowland/?email=QA_PERSON#QA_ORDER']) {
      await app.navigate(route); assert.equal(app.frame(), null, route)
      await app.navigate('/snowland/'); assert.equal(app.frame(), null, route)
    }
    assert.equal(introCount(app), 2)
  })

  await check('tenant change and true unmount invalidate suspended frame; old callback and remount do not duplicate', async app => {
    await app.resolve(); await app.approve(); const first = app.frame(); await app.refetch(); const stale = app.requests.length - 1
    await app.navigate('/other/'); await app.resolve(stale); await app.resolve(); assert.equal(app.frame(), null)
    await app.navigate('/snowland/'); await app.resolve(); assert.equal(app.frame(), null)
    await app.deny(); await app.approve(); assert.ok(app.frame()); first.onerror(); assert.ok(app.frame())
    await app.mount(false); assert.equal(app.frame(), null); await app.mount(true); await app.resolve(); assert.equal(app.frame(), null)
    assert.equal(introCount(app), 2)
  })

  await check('StrictMode mount/effect replay starts only one synthetic introduction after the active settings response', async app => {
    assert.ok(app.requests.length > 1); await app.resolve(0); assert.equal(app.frame(), null)
    await app.resolve(); assert.ok(app.frame()); assert.equal(app.frames.length, 1); assert.equal(introCount(app), 1)
  }, { strict: true, initial: syntheticGrant() })

  await check('existing grant cannot load when GPC is already enabled on initial mount', async app => {
    await app.resolve(); await app.open(); assert.equal(app.frame(), null)
    assert.equal(app.document.querySelector('aside input').checked, false); assert.equal(app.document.querySelector('aside input').disabled, true)
  }, { gpc: true, initial: syntheticGrant() })

  await check('settings failure and loader failure are fail-closed without automatic retry; booking route remains reachable', async app => {
    await app.resolve(); await app.approve(); assert.ok(app.frame()); await app.refetch(); await app.reject(); assert.equal(app.frame(), null)
    await app.refetch(); await app.resolve(); assert.equal(app.frame(), null)
    await app.deny(); app.failNextFrame(); await app.approve(); assert.equal(app.frame(), null); assert.match(app.document.body.textContent, /追蹤服務無法載入/)
    await app.refetch(); await app.resolve(); assert.equal(app.frame(), null); assert.equal(app.frames.length, 2)
    await app.click('QA booking entry'); assert.equal(app.win.location.pathname, '/snowland/booking'); assert.equal(app.frame(), null)
  })

  const excluded = [
    { url: 'https://snowland.tw/?email=QA_PERSON#QA_ORDER', expected: landing + '?email=QA_PERSON#QA_ORDER' },
    { url: 'https://www.snowland.tw/snowland/' }, { url: 'http://snowland.tw/snowland/' },
    { url: 'https://snowland.tw:8443/snowland/' }, { url: 'https://snowland.tw/other/' },
    { url: 'https://snowland.tw/snowland/login' }, { url: 'https://snowland.tw/snowland/contact' },
    { url: 'https://snowland.tw/snowland/membership/orders' }, { url: 'https://snowland.tw/snowland/booking' },
    { url: 'https://snowland.tw/snowland/history' }, { url: 'https://snowland.tw/snowland/payment?order=QA_ORDER' },
    { url: 'https://snowland.tw/snowland/console/orders' }, { url: landing, mode: false },
  ]
  for (const options of excluded) {
    await check(`exact URL/build exclusion ${options.url}${options.mode === false ? ' normal mode' : ''}`, async app => {
      await app.resolve(); assert.equal(app.frame(), null); assert.equal(app.document.querySelector('aside'), null)
      assert.equal(app.win.location.href, options.expected || options.url)
    }, { ...options, initial: { analytics: true, marketing: false, fingerprint: '1:preview:GTM-53Z559DD', expires: Date.now() + 100000 } })
  }

  await check('existing enabled GA4/Meta settings retain their two independent consent controls', async app => {
    await app.resolve(undefined, [legacy]); assert.equal(app.document.querySelectorAll('aside input').length, 2)
    assert.equal(app.frame(), null); await app.deny(); assert.equal(app.win.localStorage.getItem(key), null)
  })
  await check('default build retains ordinary GA4/Meta settings without the preview query', async app => {
    assert.equal(app.requests[0].params.gtm_preview, undefined)
    await app.resolve(undefined, [legacy]); assert.equal(app.document.querySelectorAll('aside input').length, 2)
    assert.equal(app.frame(), null); await app.deny(); assert.equal(app.win.localStorage.getItem(key), null)
  }, {mode: false})
  const gtm = 'https://www.googletagmanager.com/gtm.js?id=GTM-53Z559DD'
  const boxes = app => [...app.document.querySelectorAll('aside input')]
  const choose = async (app, analytics, marketing) => {
    await app.open()
    for (const [index, wanted] of [analytics, marketing].entries()) if (boxes(app)[index].checked !== wanted) await act(async () => boxes(app)[index].click())
    await app.click('儲存選擇')
  }
  await check('live: saving partial consent requests one fresh document and cannot load in place', async app => {
    await app.resolve(); assert.equal(boxes(app).length, 2); assert.deepEqual(app.loads, [])
    await choose(app, true, false)
    assert.equal(JSON.parse(app.win.localStorage.getItem(liveKey + ':withdrawal')).marketing, false)
    assert.deepEqual(app.loads, []); assert.equal(app.navigations.length, 1)
  }, { mode: 'live' })
  await check('live: saving both consents requests one fresh document and cannot load in place', async app => {
    await app.resolve(); await choose(app, true, true)
    assert.equal(JSON.parse(app.win.localStorage.getItem(liveKey)).marketing, true)
    assert.deepEqual(app.loads, []); assert.equal(app.navigations.length, 1)
    await app.refetch(); await app.resolve(); assert.deepEqual(app.loads, [])
  }, { mode: 'live' })
  await check('live: a startup grant loads once across locale switches and withdrawal replaces the page', async app => {
    await app.resolve(); assert.deepEqual(app.loads, [gtm])
    await app.language('en'); await app.resolve(); await app.click('Privacy settings')
    assert.match(app.document.body.textContent, /Saving a change reloads the home page/)
    await app.language('zh-Hant'); await app.resolve()
    assert.deepEqual(app.loads, [gtm]); assert.equal(app.frames.length, 0)
    await app.deny(); assert.match(app.document.body.textContent, /已載入的程式無法卸載/)
    assert.equal(app.navigations.length, 1)
    assert.equal(JSON.parse(app.win.localStorage.getItem(liveKey + ':withdrawal')).analytics, false)
  }, { mode: 'live', initial: liveGrant() })
  await check('live: BFCache reconciliation makes no request or navigation and stops a revoked grant', async app => {
    await app.resolve(); assert.deepEqual(app.loads, [gtm])
    const requestCount = app.requests.length
    await app.transition('pagehide')
    app.win.localStorage.removeItem(liveKey)
    await app.transition('pageshow')
    assert.match(app.document.body.textContent, /已載入的程式無法卸載/)
    assert.equal(app.requests.length, requestCount)
    assert.deepEqual(app.unexpectedFetches, [], 'a BFCache helper must not make an automatic request')
    assert.deepEqual(app.navigations, [])
    assert.deepEqual(app.loads, [gtm])
  }, { mode: 'live', initial: liveGrant() })
  await check('live: a settings response after BFCache restore cannot start the container', async app => {
    await app.transition('pagehide'); await app.transition('pageshow'); await app.resolve()
    assert.deepEqual(app.loads, []); assert.deepEqual(app.navigations, [])
  }, { mode: 'live', initial: liveGrant() })
  await check('live: ordinary same-document anchors are intercepted before container click listeners', async app => {
    await app.resolve(); assert.deepEqual(app.loads, [gtm])
    let scrolled = false, observedHref
    const section = app.document.createElement('section')
    section.id = 'qa-fragment'; section.scrollIntoView = () => { scrolled = true }
    const anchor = app.document.createElement('a')
    anchor.href = '#qa-fragment'; anchor.target = '_SELF'
    app.document.body.append(section, anchor)
    app.win.addEventListener('click', event => { observedHref = event.target.href }, true)
    await act(async () => anchor.click())
    assert.equal(app.win.location.href, landing)
    assert.equal(scrolled, true)
    assert.equal(observedHref, undefined)
  }, { mode: 'live', initial: liveGrant() })
  await check('live: SPA navigation to a sensitive page requests a full load before the router moves', async app => {
    await app.resolve(); assert.deepEqual(app.loads, [gtm])
    await app.navigate('/snowland/membership/orders?order=QA_ORDER')
    assert.equal(app.win.location.href, landing); assert.equal(app.navigations.length, 1)
  }, { mode: 'live', initial: liveGrant() })
  await check('live: after visiting another page the same document stays without the container', async app => {
    await app.navigate('/snowland/booking'); await app.navigate('/snowland/'); await app.resolve()
    assert.deepEqual(app.loads, [])
  }, { mode: 'live', initial: liveGrant() })
  await check('live: settings failure after loading stops and prompts; default build never loads', async app => {
    await app.resolve(); await app.refetch(); await app.reject()
    assert.match(app.document.body.textContent, /已載入的程式無法卸載/); assert.deepEqual(app.loads, [gtm])
    assert.deepEqual(app.navigations, [])
  }, { mode: 'live', initial: liveGrant() })
  await check('default build ignores a valid setting plus a matching stored live consent', async app => {
    app.win.localStorage.setItem('snowland:tracking-gtm:/snowland', JSON.stringify({ ...syntheticGrant(), marketing: true, fingerprint: '1:gtm:GTM-53Z559DD' }))
    assert.equal(app.requests[0].params.gtm_preview, undefined)
    await app.resolve(undefined, [disabledSetting]); assert.deepEqual(app.loads, []); assert.deepEqual(app.resourceAttempts, [])
    assert.equal(app.frame(), null); assert.equal(app.document.querySelector('aside'), null)
  }, { mode: false })
  for (const skew of [30000, -30000, 3600000, -3600000]) {
    await check(`live: a visitor clock off by ${skew} ms keeps the valid setting`, async app => {
      await app.resolve(); await app.open(); assert.ok(boxes(app).every(box => box.checked)); assert.deepEqual(app.loads, [gtm])
    }, { mode: 'live', skew, initial: liveGrant() })
    await check(`live: a visitor clock off by ${skew} ms keeps the existing GA4/Meta preferences`, async app => {
      await app.resolve(undefined, [legacy]); assert.equal(boxes(app).length, 2); assert.deepEqual(app.loads, [])
    }, { mode: 'live', skew })
    await check(`live: a visitor clock off by ${skew} ms never accepts an ended setting`, async app => {
      await app.resolve(undefined, [{ ...disabledSetting, end_at: new Date(Date.now() - 1000).toISOString() }])
      assert.equal(app.document.querySelector('aside'), null); assert.deepEqual(app.loads, [])
    }, { mode: 'live', skew })
    await check(`live: a visitor clock off by ${skew} ms accepts a setting that ends later`, async app => {
      await app.resolve(undefined, [{ ...disabledSetting, end_at: new Date(Date.now() + 600000).toISOString() }])
      assert.equal(boxes(app).length, 2)
    }, { mode: 'live', skew })
  }
  await check('live: a replayed response without this request token never enables the container but keeps GA4/Meta', async app => {
    const replay = async item => {
      const request = app.requests.at(-1)
      await act(async () => request.resolve([{ ...item, gtm_preview_proof: { source: 'snowland-site-tracking-unique-v1', tenant: 'snowland', cardinality: 1, locale: request.params.locale, checked_at: new Date().toISOString(), nonce: 'earlier-request', id: item.id, updated_at: item.updated_at, start_at: null, end_at: null } }]))
    }
    await replay(disabledSetting); assert.equal(app.document.querySelector('aside'), null)
    await app.refetch(); assert.notEqual(app.requests.at(-1).params.gtm_nonce, app.requests[0].params.gtm_nonce)
    await replay(legacy); assert.equal(boxes(app).length, 2)
  }, { mode: 'live' })
  console.log(`${passed} real React lifecycle groups passed (jsdom, strict synthetic transport)`)
}
main().catch(error => { console.error(error); process.exitCode = 1 })
