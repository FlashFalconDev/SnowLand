// Live GTM-53Z559DD loader. Scripts are captured by a fake document: nothing is
// ever requested from Google or Meta.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const compile = file => ts.transpileModule(fs.readFileSync(path.join(__dirname, '..', file), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, esModuleInterop: true } }).outputText
// Timers follow elapsed time even when the wall clock moves backwards.
const day = 86400000, epoch = Date.parse('2026-12-24T00:00:00Z'), maxTimeout = 2147483647
let wall = epoch, mono = 0, revision = 0
class Clock extends Date { static now() { return wall } }
const performance = { now: () => mono }
const context = vm.createContext({ exports: {}, URL, Date: Clock, performance, encodeURIComponent })
vm.runInContext(compile('src/utils/siteTracking.js'), context)
const { trackingConfig, createTrackingRuntime, gtmLivePage } = context.exports

const landing = 'https://snowland.tw/snowland/'
const key = 'snowland:tracking-gtm:/snowland'
const withdrawalKey = key + ':withdrawal'
const gtmSrc = 'https://www.googletagmanager.com/gtm.js?id=GTM-53Z559DD'
const row = { id: 42, status: 'active', location_key: 'site.tracking', content_type: 'setting', updated_at: '2026-12-22T00:00:00Z', start_at: null, end_at: null, metadata: { enabled: false, auto_events_disabled: true, ga4_id: '', meta_pixel_id: '' } }
const proven = (over = {}) => {
  const item = { ...row, ...over }
  return { ...item, gtm_preview_requested_at: wall, gtm_preview_requested_mono: mono, gtm_preview_proof: { source: 'snowland-site-tracking-unique-v1', tenant: 'snowland', cardinality: 1, locale: 'zh-Hant', checked_at: new Date(wall).toISOString(), id: item.id, updated_at: item.updated_at, start_at: item.start_at, end_at: item.end_at } }
}
const config = trackingConfig(proven(), 'live')
const legacy = trackingConfig(proven({ metadata: { enabled: true, auto_events_disabled: true, ga4_id: 'G-QA12345678', meta_pixel_id: '1234567890' } }), 'live')
const both = { analytics: true, marketing: true }
const none = { analytics: false, marketing: false }
const receipt = (value = both, duration = 90 * day) => ({ ...value, fingerprint: config.fingerprint, settingIdentity: config.settingIdentity, expires: wall + duration })
const recorded = (value, duration) => new Map([[key, JSON.stringify(receipt(value, duration))]])

function browser({ href = landing, referrer = '', stored = new Map(), entry = href } = {}) {
  const scripts = [], events = new Map(), navigations = [], hints = [], pushed = []
  const timers = [], scrolled = [], capture = new Map()
  const win = {
    performance: { ...performance, getEntriesByType: () => [{ name: entry }] },
    crypto: { randomUUID: () => String(++revision) },
    setTimeout(run, ms) { const timer = { run, ms }; timers.push(timer); return timer },
    clearTimeout(timer) { const index = timers.indexOf(timer); if (index >= 0) timers.splice(index, 1) },
    setInterval: () => assert.fail('polling must not be scheduled'),
    scrollTo: () => scrolled.push('top'),
    navigator: {}, location: new URL(href),
    document: { referrer, head: { appendChild: node => scripts.push(node) }, body: { appendChild: () => assert.fail('live mode must not create a preview frame') }, createElement: () => ({}), querySelector: () => null, getElementById: id => ({ scrollIntoView: () => scrolled.push(id) }) },
    localStorage: { getItem: name => stored.get(name) ?? null, setItem: (name, value) => stored.set(name, value) },
    history: {
      pushState(state, unused, url) { pushed.push(url); win.location = fake(new URL(url, win.location.href)) },
      replaceState(state, unused, url) { pushed.push(url); win.location = fake(new URL(url, win.location.href)) },
    },
    addEventListener: (name, handler, capturePhase) => { events.set(name, handler); capture.set(name, capturePhase) },
    removeEventListener: name => events.delete(name),
  }
  function fake(url) {
    url.reload = () => navigations.push(['reload', url.href])
    url.assign = target => navigations.push(['assign', target])
    url.replace = target => navigations.push(['replace', target])
    return url
  }
  win.location = fake(win.location)
  const runtime = createTrackingRuntime(win, true)
  const configure = (value = config, base = '/snowland') => runtime.configure(value, base, () => {}, () => hints.push(1))
  const commands = () => Array.from(win.dataLayer || [], item => item.event ? item : Array.from(item))
  const save = (value, withdrawal = runtime.liveWithdrawal()) => runtime.save(value, { fingerprint: config.fingerprint, settingIdentity: config.settingIdentity, base: '/snowland', withdrawal })
  return { win, stored, timers, scrolled, scripts, events, capture, navigations, hints, pushed, runtime, configure, save, commands, go: url => { win.location = fake(new URL(url)) } }
}
const loaded = ({ setting = config, stored = new Map([[key, JSON.stringify({ ...receipt(), settingIdentity: setting.settingIdentity })]]) } = {}) => {
  const b = browser({ stored }); b.configure(setting); assert.equal(b.scripts.length, 1); return b
}
// What the published Meta base snippet and then fbevents.js do, whether they run
// from a custom HTML tag or a template. Returns everything that would be sent.
function runMeta(win, { arrive = true } = {}) {
  const sent = []
  if (!win.fbq) {
    const stub = function () { stub.callMethod ? stub.callMethod.apply(stub, arguments) : stub.queue.push(arguments) }
    stub.queue = []; win.fbq = stub; win._fbq = stub
  }
  win.fbq('init', '1234567890'); win.fbq('track', 'PageView')
  const fbq = win.fbq
  const queued = fbq.queue
  const deliver = () => {
    let revoked = false
    fbq.callMethod = (...args) => { if (args[0] === 'consent') revoked = args[1] === 'revoke'; else if (args[0] === 'track' && !revoked) sent.push(args) }
    for (const args of (queued || []).splice(0)) fbq.callMethod(...args)
    return sent
  }
  return arrive ? deliver() : deliver
}
function assertStopped(b) {
  assert.equal(b.runtime.containerStopped(), true)
  assert.equal(b.win['ga-disable-G-B8J08SQ1ML'], true); assert.equal(b.win['ga-disable-G-NSVLG84B9X'], true)
  assert.deepEqual(b.commands(), [], 'all pending dataLayer entries are removed')
  assert.ok(b.hints.length >= 1); assert.equal(b.runtime.refreshNeeded(), true)
}

let passed = 0
function check(name, run) { if (process.argv[2] && !name.includes(process.argv[2])) return; run(); passed++; console.log('PASS ' + name) }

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

check('only both choices stored before startup load; saving navigates once', () => {
  for (const selected of [null, none, { analytics: true, marketing: false }, { analytics: false, marketing: true }]) {
    const b = browser({ stored: selected ? recorded(selected) : new Map() }); b.configure(); b.runtime.page(); b.configure()
    if (selected === null) {
      assert.equal(b.save(both), true)
      assert.equal(b.save(both), false, 'ignore a second click before the browser leaves')
      assert.deepEqual(b.navigations, [['reload', landing]])
      b.events.get('storage')({ key, newValue: b.stored.get(key) })
    }
    assert.equal(b.scripts.length, 0, JSON.stringify(selected)); assert.equal(b.win.dataLayer, undefined)
  }
  const b = loaded(); b.save(both); b.runtime.page(); b.configure(); b.configure(trackingConfig(proven(), 'live'))
  assert.deepEqual(b.navigations, [], 'unchanged grant does not navigate or renew')
  b.events.get('storage')({ key, newValue: b.stored.get(key) })
  assert.equal(b.scripts.length, 1); assert.equal(b.scripts[0].src, gtmSrc); assert.equal(b.scripts[0].referrerPolicy, 'no-referrer')
  const commands = b.commands()
  assert.equal(commands[0][1], 'default'); assert.equal(commands[0][2].analytics_storage, 'denied')
  assert.equal(commands[1][2].analytics_storage, 'granted'); assert.equal(commands[1][2].ad_storage, 'denied')
  assert.equal(commands.filter(item => item.event === 'gtm.js').length, 1)
  assert.equal(b.win.gtag, undefined); assert.equal(b.win.fbq, undefined, 'the site adds no Pixel of its own')
})

check('a later grant or settings recovery cannot enable the current document', () => {
  const pending = browser(); pending.runtime.configure(null, '/snowland', undefined, undefined, { pendingPreview: true })
  pending.stored.set(key, JSON.stringify(receipt())); pending.configure()
  assert.equal(pending.scripts.length, 0)
  const recovered = browser({ stored: recorded() }); recovered.configure(null); recovered.configure()
  assert.equal(recovered.scripts.length, 0)
})

check('stored live consent loads on a fresh document; other receipts do not carry over', () => {
  const stored = loaded().stored
  const b = browser({ stored }); b.configure(); assert.equal(b.scripts.length, 1)
  for (const name of ['snowland:tracking:/snowland', 'snowland:tracking-preview:/snowland']) {
    const c = browser({ stored: new Map([[name, stored.get(key)]]) }); c.configure(); assert.equal(c.scripts.length, 0, name)
  }
  const d = browser({ stored }); d.win.navigator.globalPrivacyControl = true; d.configure(); d.save(both); assert.equal(d.scripts.length, 0)
})

check('GPC and DNT report an explicit denial on each landing without loading the container', () => {
  for (const signal of [{ globalPrivacyControl: true }, { doNotTrack: '1' }]) {
    const b = browser({ stored: recorded() })
    Object.assign(b.win.navigator, signal)
    assert.deepEqual({ ...b.configure() }, none)
    assert.equal(b.save(none), true)
    assert.deepEqual(b.navigations, [])
    assert.deepEqual(b.scripts, [])

    const fresh = browser({ stored: b.stored })
    Object.assign(fresh.win.navigator, signal)
    assert.deepEqual({ ...fresh.configure() }, none)
    assert.deepEqual(fresh.scripts, [])
  }
})

check('sensitive pages, other hosts, tenants and unsafe referrers are excluded', () => {
  for (const url of ['https://snowland.tw/', 'https://www.snowland.tw/snowland/', landing + '?order=QA', landing + '#QA', ...['membership', 'login', 'booking', 'payment', 'contact', 'console/orders', 'about'].map(item => landing + item)]) {
    const b = browser({ href: url, stored: recorded() }); b.configure(); assert.equal(b.scripts.length, 0, url)
  }
  const other = browser({ stored: recorded() }); other.configure(config, '/other'); assert.equal(other.scripts.length, 0)
  for (const referrer of [landing + 'payment', landing + '?order=QA', 'https://external.example/?q=QA']) {
    const b = browser({ referrer, stored: recorded() }); b.configure(); assert.equal(b.scripts.length, 0, referrer)
  }
})

check('a document that has shown any other page never receives the container', () => {
  const b = browser({ href: landing + 'booking', stored: recorded() }); b.runtime.page()
  b.go(landing); b.configure()
  assert.equal(b.scripts.length, 0, 'Back would return to booking with the script still running')
  for (const [url, count] of [[landing + 'payment', 0], [landing, 1], ['https://snowland.tw/', 1]]) {
    const c = browser({ entry: url, stored: recorded() })
    c.configure(); assert.equal(c.scripts.length, count, url)
  }
})

check('leaving the landing page is a full navigation and never mutates history', () => {
  for (const method of ['pushState', 'replaceState']) {
    const b = loaded()
    b.win.history[method]({}, '', '/snowland/membership/orders?order=QA')
    assert.deepEqual(b.pushed, []); assert.deepEqual(b.navigations, [[method === 'pushState' ? 'assign' : 'replace', landing + 'membership/orders?order=QA']])
    // The guard outlives withdrawal and disposal, because the script does too.
    b.save(none); b.runtime.disposePreview(); b.win.history[method]({}, '', '/other/')
    assert.equal(b.navigations.length, 3); assert.deepEqual(b.pushed, [])
  }
})

check('withdrawal blocks vendor callbacks before storage, then navigates once', () => {
  const b = loaded()
  const layer = b.win.dataLayer
  const sent = [], pixel = (...args) => sent.push(args)
  layer.push = () => { runMeta(b.win).forEach(args => sent.push(args)) }
  b.win.gtag = (...args) => layer.push(args)
  const oldGtag = b.win.gtag
  const write = b.win.localStorage.setItem
  b.win.localStorage.setItem = (name, value) => {
    assert.equal(name, withdrawalKey); assertStopped(b)
    assert.deepEqual(b.navigations, [], 'storage precedes navigation')
    b.win.fbq = pixel; b.win._fbq = pixel
    b.win.fbq('track', 'PageView'); b.win._fbq('track', 'PageView')
    b.win.gtag('event', 'page_view'); oldGtag('event', 'page_view')
    b.win.dataLayer.push({ event: 'page_view' })
    write(name, value)
  }
  assert.equal(b.save(none), true); assert.deepEqual(sent, [])
  assert.deepEqual(b.navigations, [['reload', landing]])
  b.save(both); b.runtime.page(); b.configure()
  assert.equal(b.scripts.length, 1); assert.equal(b.navigations.length, 1)
  const half = loaded(); half.save({ analytics: true, marketing: false }); assertStopped(half)
})

check('withdrawal persists across navigation without crypto.randomUUID', () => {
  const b = loaded()
  delete b.win.crypto.randomUUID
  assert.equal(b.save(none), true)
  assertStopped(b)
  assert.deepEqual(b.navigations, [['reload', landing]])

  const fresh = browser({ stored: b.stored })
  const choice = fresh.configure()
  assert.equal(choice?.analytics, false)
  assert.equal(choice?.marketing, false)
  assert.deepEqual(fresh.scripts, [])
})

check('withdrawal storage failure stays blocked and never navigates', () => {
  const b = loaded()
  b.win.localStorage.setItem = () => { throw Error('Synthetic write failure') }
  assert.equal(b.save(none), false)
  assertStopped(b); assert.deepEqual(b.navigations, [])
})

check('cross-tab withdrawal, back/forward, setting change, tenant change and load error all stop', () => {
  const tab = loaded(); tab.stored.delete(key); tab.events.get('storage')({ key, newValue: null }); assertStopped(tab)
  assert.deepEqual(tab.navigations, [])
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

check('late initialization and the old captured Meta queue send no PageView after withdrawal', () => {
  assert.equal(runMeta(loaded().win).length, 1, 'control: the harness does send while consented')
  const early = loaded(); early.save(none)
  assert.deepEqual(runMeta(early.win), [])
  assert.equal(early.commands().filter(item => item.event === 'gtm.js').length, 0, 'an unstarted container gets no page view trigger')
  // A tag that assigns window.fbq without looking first cannot replace the sink.
  const sink = early.win.fbq
  early.win.fbq = () => assert.fail('replaced'); early.win._fbq = early.win.fbq
  assert.equal(early.win.fbq, sink); assert.equal(early.win._fbq, sink)
  // Snippet already ran and queued, fbevents.js still downloading.
  const queued = loaded(); const arrive = runMeta(queued.win, { arrive: false }); queued.save(none)
  assert.deepEqual(arrive(), [], 'an already captured Meta stub must have its queued PageView removed')
})

check('a fragment never reaches the address of the document holding the container', () => {
  for (const method of ['pushState', 'replaceState']) {
    for (const target of ['#order=QA', '/snowland/#order=QA', landing + '#']) {
      const b = loaded()
      b.win.history[method]({}, '', target)
      b.save(none); b.win.history[method]({}, '', target)
      assert.deepEqual(b.pushed, [], target); assert.deepEqual(b.navigations, [['reload', landing]], 'a fragment must scroll without navigating: ' + target)
      assert.equal(b.win.location.href, landing)
    }
  }
  const b = loaded()
  assert.equal(b.capture.get('click'), true, 'capture precedes the container listeners')
  let downstreamClicks = 0
  const click = (href, over = {}) => {
    let prevented = false, stopped = false
    b.events.get('click')({ button: 0, preventDefault: () => { prevented = true }, stopImmediatePropagation: () => { stopped = true }, target: { closest: () => ({ href, target: '_SELF' }) }, ...over })
    if (!stopped) downstreamClicks++
    return prevented
  }
  assert.equal(click(landing + '#about-snowland'), true); assert.deepEqual(b.scrolled, ['about-snowland'])
  assert.equal(downstreamClicks, 0, 'the container click listener cannot read the fragment')
  assert.equal(click(landing + '#'), true); assert.equal(b.scrolled.at(-1), 'top')
  assert.equal(click(landing + 'course#pricing'), false, 'other pages are ordinary navigations')
  assert.equal(click(landing + '#faq', { ctrlKey: true }), false, 'a new tab is a new document')
})

check('withdraw then re-consent in another tab still retires the running container', () => {
  for (const notify of [b => b.events.get('storage')({ key, newValue: b.stored.get(key) }), b => b.events.get('pageshow')({ persisted: true })]) {
    const b = loaded(), other = browser({ stored: b.stored })
    other.configure(); other.save(none)
    const fresh = browser({ stored: b.stored }); fresh.configure(); fresh.save(both)
    notify(b); assertStopped(b)
    assert.deepEqual(b.navigations, [])
  }
  const kept = loaded(), other = browser({ stored: kept.stored })
  other.configure(); other.save(both)
  kept.events.get('storage')({ key, newValue: kept.stored.get(key) })
  assert.equal(kept.runtime.containerStopped(), false, 'saving an unchanged grant is not a withdrawal')
})

check('concurrent withdrawal wins even when a stale grant writes last', () => {
  const writer = browser(), denier = browser({ stored: writer.stored })
  writer.configure(); denier.configure()
  const write = writer.win.localStorage.setItem
  writer.win.localStorage.setItem = (name, value) => {
    assert.equal(denier.save(none), true)
    write(name, value)
  }
  assert.equal(writer.save(both), false)
  assert.deepEqual(writer.navigations, [])
  assert.equal(JSON.parse(writer.stored.get(key)).marketing, true, 'the stale grant really was written last')
  const fresh = browser({ stored: writer.stored })
  assert.equal(fresh.configure().marketing, false)
  assert.deepEqual(fresh.scripts, [])
  assert.equal(fresh.save(both, null), false, 'an open dialog with a stale revision cannot resurrect consent')
  const newPage = browser({ stored: writer.stored }); newPage.configure()
  assert.equal(newPage.save(both), true, 'a new informed choice can grant consent again')
  loaded({ stored: writer.stored })
})

check('idle deadlines never poll and do not extend when the wall clock rolls back', () => {
  const fire = (b, expectedDelay, wallElapsed = expectedDelay) => {
    assert.equal(b.timers.length, 1)
    const timer = b.timers.shift()
    assert.equal(timer.ms, expectedDelay, 'schedule the deadline or maximum timer chunk, never a polling interval')
    mono += timer.ms; wall += wallElapsed
    timer.run()
  }
  try {
    const b = loaded({ stored: recorded(both, 30 * day) })
    fire(b, maxTimeout); assert.equal(b.runtime.containerStopped(), false)
    fire(b, 30 * day - maxTimeout, -day); assertStopped(b); assert.equal(b.timers.length, 0)
    assert.deepEqual(b.navigations, [])

    const setting = trackingConfig(proven({ end_at: new Date(wall + 600000).toISOString() }), 'live')
    const ending = loaded({ setting })
    fire(ending, 600000, -600000); assertStopped(ending)
    assert.deepEqual(ending.navigations, [])
  } finally { wall = epoch; mono = 0 }
})

check('allowlisted landing values block Taiwan mobile and ID shapes without blocking ordinary campaign IDs', () => {
  const allows = query => gtmLivePage(new URL(landing + '?' + query), '/snowland')
  for (const value of [
    '0912345678', '0912-345-678', '886912345678', '886-912-345-678', '8860912345678',
    '00886912345678', '0912.345.678', '0912_345_678', '0912~345~678', 'A-123456789',
  ]) assert.equal(allows('utm_content=' + value), false, value)
  for (const value of [
    '12345678901', '1234567890123', '123456789012345', '123456789012345678',
    '20260912', '2026-0915', '912345678', 'AB12345678',
  ]) assert.equal(allows('utm_campaign=' + value), true, value)
  assert.equal(allows('gclid=0912_345_678'), false)
  assert.equal(allows('fbclid=A-123456789'), false)
  assert.equal(allows('gclid=QA&gad_source=1&gad_campaignid=123456'), true)
  assert.equal(allows('gad_source=0912345678&gad_campaignid=0912345678&gtm_debug=0912345678'), true)
  for (const query of [
    'utm_source=QA&gad_source=A1', 'gtm_debug=123456789', 'gad_campaignid=1&gad_campaignid=1',
    'gad_source=1&_gl=QA', 'gad_source=1&srsltid=QA',
  ]) assert.equal(allows(query), false, query)
})

console.log(`${passed} live loader contract groups passed (captured scripts only)`)
