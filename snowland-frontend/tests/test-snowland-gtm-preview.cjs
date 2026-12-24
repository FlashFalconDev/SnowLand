const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const source = fs.readFileSync(path.join(__dirname, '../src/utils/siteTracking.js'), 'utf8')
const context = vm.createContext({ exports: {}, URL, Date, encodeURIComponent })
vm.runInContext(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText, context)
const { trackingConfig, gtmPreviewPage, createTrackingRuntime } = context.exports
const row = { id: 42, status: 'active', location_key: 'site.tracking', content_type: 'setting', updated_at: '2026-12-22T00:00:00Z', start_at: null, end_at: null, metadata: { enabled: false, auto_events_disabled: true, ga4_id: '', meta_pixel_id: '' } }
const proof = { source: 'snowland-site-tracking-unique-v1', tenant: 'snowland', cardinality: 1, locale: 'zh-Hant', checked_at: new Date().toISOString(), id: row.id, updated_at: row.updated_at, start_at: row.start_at, end_at: row.end_at }
const proven = { ...row, gtm_preview_proof: proof, gtm_preview_requested_at: Date.now() }
const config = trackingConfig(proven, true)
const legacy = { status: 'active', metadata: { enabled: true, auto_events_disabled: true, ga4_id: 'G-QA12345678', meta_pixel_id: '1234567890' } }
const consent = { analytics: true, marketing: false }
const landing = 'https://snowland.tw/snowland/'
const key = 'snowland:tracking-preview:/snowland'

function browser(href = landing) {
  const stored = new Map(), frames = [], events = new Map(), notices = []
  const win = {
    navigator: {}, location: new URL(href),
    document: {
      referrer: 'https://snowland.tw/snowland/payment?ORDER_SYNTHETIC=1',
      body: { appendChild(frame) { frames.push(frame) } },
      createElement(tag) {
        assert.equal(tag, 'iframe')
        return { setAttribute(name, value) { this[name] = value }, remove() { this.removed = true } }
      },
    },
    localStorage: { getItem: name => stored.get(name), setItem: (name, value) => stored.set(name, value) },
    history: {
      pushState(state, unused, url) { win.location = new URL(url, win.location.href) },
      replaceState(state, unused, url) { win.location = new URL(url, win.location.href) },
    },
    addEventListener: (name, handler) => events.set(name, handler),
    removeEventListener: name => events.delete(name),
  }
  const runtime = createTrackingRuntime(win)
  return { win, frames, events, stored, runtime, notices, configure: (value = config, base = '/snowland') => runtime.configure(value, base, message => notices.push(message)) }
}

let passed = 0
function check(name, run) { run(); passed++; console.log('PASS ' + name) }

check('default off, separate fingerprint, existing enabled settings take precedence', () => {
  assert.equal(trackingConfig(), null)
  assert.equal(trackingConfig(undefined, true), null)
  assert.equal(trackingConfig(row, true), null)
  for (const invalid of [{source: 'unknown'}, {tenant: 'other'}, {cardinality: 2}, {id: 43}, {updated_at: 'old'}, {checked_at: 'not-a-date'}]) {
    assert.equal(trackingConfig({ ...proven, gtm_preview_proof: {...proof, ...invalid} }, true), null)
  }
  for (const requested of [undefined, Date.now() - 61000]) assert.equal(trackingConfig({ ...proven, gtm_preview_requested_at: requested }, true), null)
  assert.equal(config.gtmPreview, true)
  assert.equal(config.ga4, undefined)
  assert.match(config.fingerprint, /GTM-53Z559DD/)
  assert.equal(trackingConfig(legacy, true).gtmPreview, undefined)
  assert.equal(trackingConfig({ metadata: { enabled: true } }, true), null)
  const b = browser(); b.configure(null); assert.equal(b.runtime.save(consent), false); assert.equal(b.frames.length, 0)
  b.stored.set('snowland:tracking:/snowland', 'legacy-preference'); b.configure(); b.runtime.save(consent)
  assert.equal(b.stored.get('snowland:tracking:/snowland'), 'legacy-preference')
  for (const property of ['gtag', 'dataLayer', 'fbq', '_fbq']) {
    const c = browser(); c.win[property] = {}; c.configure(); c.runtime.save(consent); assert.equal(c.frames.length, 0)
  }
})

check('exact host and canonical root redirect destination only', () => {
  assert.equal(gtmPreviewPage(new URL(landing), '/snowland'), true)
  const disallowed = ['https://snowland.tw/', 'https://www.snowland.tw/snowland/', 'http://snowland.tw/snowland/', 'https://snowland.tw:8443/snowland/', 'https://snowland.tw.example/snowland/', 'https://snowland.tw/other/', 'https://snowland.tw/snowland', 'https://snowland.tw/snowland/?', 'https://snowland.tw/snowland/#', 'https://snowland.tw/snowland/?email=SYNTHETIC', 'https://snowland.tw/snowland/#ORDER_SYNTHETIC', ...['login', 'contact', 'membership', 'membership/orders', 'booking', 'booking-legacy', 'history', 'payment', 'console/orders', 'about', 'course/tomamu'].map(path => landing + path)]
  for (const url of disallowed) {
    const b = browser(url); b.configure(); b.runtime.save(consent)
    assert.equal(b.frames.length, 0, url)
  }
  const b = browser(); b.configure(config, '/other'); b.runtime.save(consent); assert.equal(b.frames.length, 0)
})

check('execute the exact synthetic document bootstrap, fail closed on origin/referrer/base mismatch', () => {
  const b = browser(); b.configure(); b.runtime.save(consent)
  const html = decodeURIComponent(b.frames[0].src.split(',')[1])
  const bootstrap = html.match(/<script>([\s\S]*?)<\/script>/)[1]
  function run(origin, referrer, baseURI) {
    const loaders = [], document = { referrer, baseURI, documentElement: { dataset: {} }, createElement: () => ({ remove() { this.removed = true } }), head: { appendChild: node => loaders.push(node) } }
    const sandbox = vm.createContext({ self: { origin }, document }); sandbox.window = sandbox
    vm.runInContext(bootstrap, sandbox)
    return { sandbox, document, loaders }
  }
  for (const input of [['https://snowland.tw', '', 'data:'], ['null', landing + '?QA_ORDER=1', 'data:'], ['null', '', landing]]) {
    const { sandbox, loaders } = run(...input); assert.equal(sandbox.dataLayer, undefined); assert.equal(loaders.length, 0)
  }
  const { sandbox, document, loaders } = run('null', '', 'data:text/html,fixed')
  assert.equal(loaders.length, 1); assert.equal(loaders[0].async, true)
  assert.equal(sandbox.dataLayer.filter(item => item.event === 'snowland_intro_view').length, 1)
  assert.match(loaders[0].src, /^data:text\/javascript,/)
  vm.runInContext(decodeURIComponent(loaders[0].src.split(',')[1]), sandbox)
  assert.equal(document.documentElement.dataset.loaded, 'GTM-53Z559DD')
  loaders[0].onerror(); assert.equal(document.documentElement.dataset.loaded, 'failed'); assert.equal(loaders[0].removed, true); assert.equal(loaders.length, 1)
})

check('no consent, reject, old fingerprint, privacy signal, corrupt or expired choice', () => {
  const b = browser(); assert.equal(b.configure(), null); b.runtime.page(); assert.equal(b.frames.length, 0)
  b.runtime.save({ analytics: false, marketing: false }); b.configure(); assert.equal(b.frames.length, 0)
  for (const stored of ['{', JSON.stringify({ ...consent, fingerprint: trackingConfig(legacy).fingerprint, expires: Date.now() + 1000 }), JSON.stringify({ ...consent, fingerprint: config.fingerprint, expires: 1 }), JSON.stringify({ analytics: true, marketing: true, fingerprint: config.fingerprint, expires: Date.now() + 1000 })]) {
    const c = browser(); c.stored.set(key, stored); assert.equal(c.configure(), null); assert.equal(c.frames.length, 0)
  }
  const c = browser(); c.win.navigator.globalPrivacyControl = true; c.configure(); c.runtime.save(consent); assert.equal(c.frames.length, 0)
})

check('Google-only isolated loader, no raw URL, referrer, identity or Meta payload', () => {
  const b = browser(); b.configure(); b.runtime.save({ analytics: true, marketing: true }); b.runtime.page(); b.configure()
  assert.equal(b.frames.length, 1)
  assert.equal(b.win.dataLayer, undefined); assert.equal(b.win.gtag, undefined); assert.equal(b.win.fbq, undefined)
  const frame = b.frames[0], html = decodeURIComponent(frame.src.split(',')[1])
  assert.equal(frame.sandbox, 'allow-scripts'); assert.equal(frame.referrerPolicy, 'no-referrer'); assert.equal(frame.hidden, true)
  assert.match(html, /GTM-53Z559DD/); assert.match(html, /default-src 'none'/)
  assert.match(html, /analytics_storage:'granted',ad_storage:'denied',ad_user_data:'denied',ad_personalization:'denied'/)
  for (const value of ['snowland.tw', 'ORDER_SYNTHETIC', 'http:', 'https:', 'postMessage', 'facebook', 'noscript']) assert.equal(html.includes(value), false, value)
  assert.equal(JSON.parse(b.stored.get(key)).marketing, false)
})

check('navigation tears down before URL mutation; back/forward and rerender do not duplicate', () => {
  for (const method of ['pushState', 'replaceState']) {
    const b = browser(); const original = b.win.history[method]
    b.win.history[method] = function(...args) { assert.equal(b.frames[0].removed, true); return original.apply(this, args) }
    b.configure(); b.runtime.save(consent)
    b.win.history[method]({}, '', '/snowland/booking?ORDER_SYNTHETIC=1')
    assert.equal(b.frames[0].removed, true); assert.equal(b.win.location.pathname, '/snowland/booking')
    b.win.location = new URL(landing); b.runtime.page(); b.configure(); assert.equal(b.frames.length, 1)
  }
  for (const event of ['popstate', 'hashchange', 'pagehide', 'storage']) {
    const b = browser(); b.configure(); b.runtime.save(consent)
    if (event === 'popstate' || event === 'hashchange') b.win.location = new URL(landing + 'booking#synthetic')
    if (event === 'storage') b.stored.delete(key)
    b.events.get(event)({ key, newValue: null }); assert.equal(b.frames[0].removed, true)
    b.runtime.disposePreview(); assert.equal(b.events.size, 0)
  }
})

check('withdrawal, explicit re-consent, failure, configuration changes, and tenant teardown', () => {
  const b = browser(); b.configure(); b.runtime.save(consent); b.runtime.save({ analytics: false }); assert.equal(b.frames[0].removed, true)
  b.runtime.save(consent); assert.equal(b.frames.length, 2); b.runtime.save(consent); assert.equal(b.frames.length, 2)
  b.frames[0].onerror(); assert.equal(b.frames[1].removed, undefined, 'A retired frame error must not remove the new frame')
  b.frames[1].onerror(); assert.equal(b.frames[1].removed, true); b.runtime.page(); assert.equal(b.frames.length, 2)
  b.runtime.save({ analytics: false }); b.runtime.save(consent); b.configure(null); assert.equal(b.frames[2].removed, true)
  const c = browser(); c.configure(); c.runtime.save(consent); c.configure(config, '/other'); assert.equal(c.frames[0].removed, true)
  const d = browser(); d.configure(); d.win.document.body.appendChild = () => { throw Error('synthetic loader failure') }; assert.doesNotThrow(() => d.runtime.save(consent)); assert.equal(d.notices.length, 1)
  const e = browser(); e.configure(); e.runtime.save(consent); e.win.localStorage.setItem = () => { throw Error('blocked') }; assert.equal(e.runtime.save({ analytics: false }), false); assert.equal(e.frames[0].removed, true)
  const f = browser(); f.configure(); f.runtime.save(consent); f.runtime.disposePreview(); assert.equal(f.frames[0].removed, true); assert.equal(f.events.size, 0)
  const g = browser(); const push = g.win.history.pushState; g.win.addEventListener = () => { throw Error('synthetic setup failure') }; g.configure(); assert.equal(g.runtime.save(consent), false); assert.equal(g.win.history.pushState, push); assert.equal(g.frames.length, 0)
})

console.log(`${passed} isolated preview contract groups passed (synthetic loader only)`)
