// Live GTM-53Z559DD loader. Scripts are captured by a fake document: nothing is
// ever requested from Google or Meta.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const compile = file => ts.transpileModule(fs.readFileSync(path.join(__dirname, '..', file), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, esModuleInterop: true } }).outputText
const context = vm.createContext({ exports: {}, URL, Date, encodeURIComponent })
vm.runInContext(compile('src/utils/siteTracking.js'), context)
const { trackingConfig, createTrackingRuntime } = context.exports

const landing = 'https://snowland.tw/snowland/'
const key = 'snowland:tracking-gtm:/snowland'
const gtmSrc = 'https://www.googletagmanager.com/gtm.js?id=GTM-53Z559DD'
const row = { id: 42, status: 'active', location_key: 'site.tracking', content_type: 'setting', updated_at: '2026-12-22T00:00:00Z', start_at: null, end_at: null, metadata: { enabled: false, auto_events_disabled: true, ga4_id: '', meta_pixel_id: '' } }
const proven = (over = {}) => {
  const item = { ...row, ...over }
  return { ...item, gtm_preview_proof: { source: 'snowland-site-tracking-unique-v1', tenant: 'snowland', cardinality: 1, locale: 'zh-Hant', checked_at: new Date().toISOString(), id: item.id, updated_at: item.updated_at, start_at: item.start_at, end_at: item.end_at } }
}
const config = trackingConfig(proven(), 'live')
const legacy = trackingConfig(proven({ metadata: { enabled: true, auto_events_disabled: true, ga4_id: 'G-QA12345678', meta_pixel_id: '1234567890' } }), 'live')
const both = { analytics: true, marketing: true }
const none = { analytics: false, marketing: false }

function browser({ href = landing, referrer = '', stored = new Map() } = {}) {
  const scripts = [], events = new Map(), navigations = [], hints = [], pushed = []
  const win = {
    navigator: {}, location: new URL(href),
    document: { referrer, head: { appendChild: node => scripts.push(node) }, body: { appendChild: () => assert.fail('live mode must not create a preview frame') }, createElement: () => ({}) },
    localStorage: { getItem: name => stored.get(name) ?? null, setItem: (name, value) => stored.set(name, value) },
    history: {
      pushState(state, unused, url) { pushed.push(url); win.location = fake(new URL(url, win.location.href)) },
      replaceState(state, unused, url) { pushed.push(url); win.location = fake(new URL(url, win.location.href)) },
    },
    addEventListener: (name, handler) => events.set(name, handler),
    removeEventListener: name => events.delete(name),
  }
  function fake(url) {
    url.assign = target => navigations.push(['assign', target])
    url.replace = target => navigations.push(['replace', target])
    return url
  }
  win.location = fake(win.location)
  const runtime = createTrackingRuntime(win)
  const configure = (value = config, base = '/snowland') => runtime.configure(value, base, () => {}, () => hints.push(1))
  const commands = () => Array.from(win.dataLayer || [], item => item.event ? item : Array.from(item))
  return { win, stored, scripts, events, navigations, hints, pushed, runtime, configure, commands, go: url => { win.location = fake(new URL(url)) } }
}
const loaded = () => { const b = browser(); b.configure(); b.runtime.save(both); assert.equal(b.scripts.length, 1); return b }
function assertStopped(b) {
  assert.equal(b.runtime.containerStopped(), true)
  assert.equal(b.win['ga-disable-G-B8J08SQ1ML'], true); assert.equal(b.win['ga-disable-G-NSVLG84B9X'], true)
  const last = b.commands().filter(item => item[0] === 'consent').at(-1)
  assert.equal(last[1], 'update'); assert.equal(last[2].analytics_storage, 'denied')
  assert.ok(b.hints.length >= 1); assert.equal(b.runtime.refreshNeeded(), true)
}

let passed = 0
function check(name, run) { run(); passed++; console.log('PASS ' + name) }

check('build switch: off by default, on only when the command names the exact container', () => {
  const load = (env, mode = 'production') => {
    const mod = { exports: {} }
    vm.runInNewContext(compile('vite.config.ts'), {
      module: mod, exports: mod.exports, __dirname: path.join(__dirname, '..'), process: { env },
      require: name => name === 'vite' ? { defineConfig: value => value, loadEnv: () => ({ SNOWLAND_GTM_CONTAINER: 'GTM-53Z559DD' }) }
        : name === '@vitejs/plugin-react' ? () => ({}) : require(name === 'node:fs' || name === 'fs' ? 'node:fs' : name),
    })
    return mod.exports.default({ mode }).define.__SNOWLAND_GTM_LIVE__
  }
  assert.equal(load({}), false, 'env files alone cannot enable it')
  for (const value of ['', '1', 'true', 'GTM-OTHER']) assert.equal(load({ SNOWLAND_GTM_CONTAINER: value }), false, value)
  assert.equal(load({ SNOWLAND_GTM_CONTAINER: 'GTM-53Z559DD' }), true)
  assert.equal(load({ SNOWLAND_GTM_CONTAINER: 'GTM-53Z559DD' }, 'snowland-gtm-preview'), false)
})

check('unset, rejection or a single consent never loads; both load exactly once', () => {
  for (const choice of [null, none, { analytics: true, marketing: false }, { analytics: false, marketing: true }]) {
    const b = browser(); b.configure(); if (choice) b.runtime.save(choice); b.runtime.page(); b.configure()
    assert.equal(b.scripts.length, 0, JSON.stringify(choice)); assert.equal(b.win.dataLayer, undefined)
  }
  const b = loaded(); b.runtime.save(both); b.runtime.page(); b.configure(); b.configure(trackingConfig(proven(), 'live'))
  b.events.get('storage')({ key, newValue: b.stored.get(key) })
  assert.equal(b.scripts.length, 1); assert.equal(b.scripts[0].src, gtmSrc); assert.equal(b.scripts[0].referrerPolicy, 'no-referrer')
  const commands = b.commands()
  assert.equal(commands[0][1], 'default'); assert.equal(commands[0][2].analytics_storage, 'denied')
  assert.equal(commands[1][2].analytics_storage, 'granted'); assert.equal(commands[1][2].ad_storage, 'denied')
  assert.equal(commands.filter(item => item.event === 'gtm.js').length, 1)
  assert.equal(b.win.gtag, undefined); assert.equal(b.win.fbq, undefined, 'the site adds no Pixel of its own')
})

check('stored live consent loads on a fresh document; other receipts do not carry over', () => {
  const stored = loaded().stored
  const b = browser({ stored }); b.configure(); assert.equal(b.scripts.length, 1)
  for (const name of ['snowland:tracking:/snowland', 'snowland:tracking-preview:/snowland']) {
    const c = browser({ stored: new Map([[name, stored.get(key)]]) }); c.configure(); assert.equal(c.scripts.length, 0, name)
  }
  const d = browser({ stored }); d.win.navigator.globalPrivacyControl = true; d.configure(); d.runtime.save(both); assert.equal(d.scripts.length, 0)
})

check('sensitive pages, other hosts, tenants and unsafe referrers are excluded', () => {
  for (const url of ['https://snowland.tw/', 'https://www.snowland.tw/snowland/', landing + '?order=QA', landing + '#QA', ...['membership', 'login', 'booking', 'payment', 'contact', 'console/orders', 'about'].map(item => landing + item)]) {
    const b = browser({ href: url }); b.configure(); b.runtime.save(both); assert.equal(b.scripts.length, 0, url)
  }
  const other = browser(); other.configure(config, '/other'); other.runtime.save(both); assert.equal(other.scripts.length, 0)
  for (const referrer of [landing + 'payment', landing + '?order=QA', 'https://external.example/?q=QA']) {
    const b = browser({ referrer }); b.configure(); b.runtime.save(both); assert.equal(b.scripts.length, 0, referrer)
  }
})

check('a document that has shown any other page never receives the container', () => {
  const b = browser({ href: landing + 'booking' }); b.configure(); b.runtime.page()
  b.go(landing); b.runtime.page(); b.configure(); b.runtime.save(both)
  assert.equal(b.scripts.length, 0, 'Back would return to booking with the script still running')
  const entry = url => { const c = browser(); c.win.performance = { getEntriesByType: () => [{ name: url }] }; return c }
  for (const [url, count] of [[landing + 'payment', 0], [landing, 1], ['https://snowland.tw/', 1]]) {
    const c = entry(url), runtime = createTrackingRuntime(c.win)
    runtime.configure(config, '/snowland'); runtime.save(both); assert.equal(c.scripts.length, count, url)
  }
})

check('leaving the landing page is a full navigation and never mutates history', () => {
  for (const method of ['pushState', 'replaceState']) {
    const b = loaded()
    b.win.history[method]({}, '', '/snowland/membership/orders?order=QA')
    assert.deepEqual(b.pushed, []); assert.deepEqual(b.navigations, [[method === 'pushState' ? 'assign' : 'replace', landing + 'membership/orders?order=QA']])
    // The guard outlives withdrawal and disposal, because the script does too.
    b.runtime.save(none); b.runtime.disposePreview(); b.win.history[method]({}, '', '/other/')
    assert.equal(b.navigations.length, 2); assert.deepEqual(b.pushed, [])
  }
})

check('withdrawal disables, asks for refresh and never re-arms in the same document', () => {
  const b = loaded(); b.win.fbqCalls = []; b.win.fbq = (...args) => b.win.fbqCalls.push(args)
  b.runtime.save(none); assertStopped(b); assert.deepEqual(b.win.fbqCalls, [['consent', 'revoke']])
  b.runtime.save(both); b.runtime.page(); b.configure(); assert.equal(b.scripts.length, 1); assert.equal(b.runtime.containerStopped(), true)
  const half = loaded(); half.runtime.save({ analytics: true, marketing: false }); assertStopped(half)
})

check('cross-tab withdrawal, back/forward, setting change, tenant change and load error all stop', () => {
  const tab = loaded(); tab.stored.delete(key); tab.events.get('storage')({ key, newValue: null }); assertStopped(tab)
  for (const event of ['popstate', 'hashchange']) { const b = loaded(); b.go(landing + '#QA'); b.events.get(event)({}); assertStopped(b) }
  for (const next of [null, legacy, trackingConfig(proven({ updated_at: '2026-12-23T00:00:00Z' }), 'live')]) {
    const b = loaded(); b.configure(next); assertStopped(b); assert.equal(b.scripts.length, 1, 'no second vendor path in this document')
  }
  const moved = loaded(); moved.configure(config, '/other'); assertStopped(moved)
  const failed = loaded(); failed.scripts[0].onerror(); assertStopped(failed)
})

check('back/forward cache: valid consent keeps the single script, stale consent stops, never a late load', () => {
  const kept = loaded(); kept.events.get('pagehide')({ persisted: true }); kept.events.get('pageshow')({ persisted: true })
  assert.equal(kept.runtime.containerStopped(), false); assert.equal(kept.scripts.length, 1)
  const revoked = loaded(); revoked.events.get('pagehide')({ persisted: true }); revoked.stored.delete(key)
  revoked.events.get('pageshow')({ persisted: true }); assertStopped(revoked)
  const never = browser(); never.configure(); never.events.get('pagehide')({ persisted: true }); never.stored.set(key, loaded().stored.get(key))
  never.events.get('pageshow')({ persisted: true }); never.runtime.page(); assert.equal(never.scripts.length, 0)
})

check('existing GA4/Meta settings take precedence: the container is never added alongside', () => {
  assert.equal(legacy.live, undefined)
  const b = browser(); b.configure(legacy); b.runtime.save(both)
  assert.equal(b.scripts.length, 2); assert.ok(b.scripts.every(script => !script.src.includes('gtm.js')))
  b.configure(config); b.runtime.save(both); assert.equal(b.scripts.length, 2, 'no container after direct SDKs started')
})

console.log(`${passed} live loader contract groups passed (captured scripts only)`)
