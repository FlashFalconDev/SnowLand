// Optional public-site analytics. Never derive event data from forms, text or URLs.
const VERSION = 1;
const MAX_AGE = 90 * 24 * 60 * 60 * 1000;
const PUBLIC_SECTIONS = new Set(['course', 'coach', 'about', 'faq', 'news', 'guides', 'photography', 'specialoffers', 'Gallery', 'privacy-policy', 'membership-terms', 'cancellation-policy']);
const BUTTONS = new Set(['booking_start', 'view_courses', 'contact_open', 'membership_open']);
const GTM_ID = 'GTM-53Z559DD';
const GTM_LANDING = 'https://snowland.tw/snowland/';
const GTM_ROOT = 'https://snowland.tw/';
const CLICK_IDS = new Set(['gclid', 'fbclid', 'gbraid', 'wbraid']);
const GOOGLE_AD_FIELDS = new Set(['gad_source', 'gad_campaignid']);
const CAMPAIGN_LABELS = new Set([
  'utm_id', 'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content',
  'utm_source_platform', 'utm_creative_format', 'utm_marketing_tactic',
]);
const LIVE_KEY = 'snowland:tracking-gtm:/snowland';
const WITHDRAWAL_KEY = `${LIVE_KEY}:withdrawal`;
const MAX_TIMEOUT = 2147483647;
// The two Google tags inside the container; used only for Google's opt-out flag.
const CONTAINER_GA_IDS = ['G-B8J08SQ1ML', 'G-NSVLG84B9X'];
const DENIED = {analytics_storage: 'denied', ad_storage: 'denied', ad_user_data: 'denied', ad_personalization: 'denied'};

export function trackingConfig(item, preview = false) {
  const m = item?.metadata;
  // A separate fingerprint requires a fresh Google choice. Existing vendor
  // settings take precedence, including enabled settings that fail validation.
  if (preview && m?.enabled !== true) {
    const live = preview === 'live';
    const fingerprint = `${VERSION}:${live ? 'gtm' : 'preview'}:${GTM_ID}`;
    // Public setting rows have a stable ID/revision and explicit availability.
    // Localized presentation text is irrelevant to tracking identity.
    if (!item || item.status !== 'active' || item.location_key !== 'site.tracking' || item.content_type !== 'setting' ||
      !Number.isSafeInteger(item.id) || item.id < 1 || typeof item.updated_at !== 'string' || !Number.isFinite(Date.parse(item.updated_at)) ||
      (item.start_at !== null && typeof item.start_at !== 'string') || (item.end_at !== null && typeof item.end_at !== 'string') ||
      !m || Array.isArray(m) || m.enabled !== false || typeof m.auto_events_disabled !== 'boolean' ||
      typeof m.ga4_id !== 'string' || (m.ga4_id !== '' && !/^G-[A-Z0-9]{4,20}$/.test(m.ga4_id)) ||
      typeof m.meta_pixel_id !== 'string' || (m.meta_pixel_id !== '' && !/^[0-9]{5,25}$/.test(m.meta_pixel_id)) ||
      Object.keys(m).some(name => !['enabled', 'auto_events_disabled', 'ga4_id', 'meta_pixel_id'].includes(name))) return null;
    const starts = item.start_at === null ? null : Date.parse(item.start_at);
    const ends = item.end_at === null ? null : Date.parse(item.end_at);
    const now = Date.now();
    // The visitor's clock is never compared with the server's: the hook matched
    // this response to its own request, and only server-side intervals are used.
    const requested = item.gtm_preview_requested_at;
    const requestedMono = item.gtm_preview_requested_mono;
    const proof = item.gtm_preview_proof;
    const checked = typeof proof?.checked_at === 'string' ? Date.parse(proof.checked_at) : NaN;
    if (proof?.source !== 'snowland-site-tracking-unique-v1' || proof.tenant !== 'snowland' ||
      proof.cardinality !== 1 || !['zh-Hant', 'en', 'ja'].includes(proof.locale) ||
      !Number.isFinite(checked) || !(now - requested <= 60000) ||
      (live && (!Number.isFinite(requestedMono) || performance.now() - requestedMono > 60000)) ||
      ['id', 'updated_at', 'start_at', 'end_at'].some(key => proof[key] !== item[key]) ||
      (starts !== null && checked < starts) || (ends !== null && checked >= ends)) return null;
    if ((starts !== null && !Number.isFinite(starts)) || (ends !== null && !Number.isFinite(ends))) return null;
    // Remaining lifetime by the server's clock, counted on the visitor's from
    // before the server answered, so it can only end early.
    const validUntil = ends === null ? null : requested + (ends - checked);
    const validUntilMono = ends === null ? Infinity : requestedMono + (ends - checked);
    if (validUntil !== null && (validUntil <= now || (live && validUntilMono <= performance.now()))) return null;
    const settingIdentity = JSON.stringify([item.id, item.updated_at, starts, ends, m.auto_events_disabled, m.ga4_id, m.meta_pixel_id]);
    // The live container also runs Meta, so it offers (and requires) both choices.
    return {gtmPreview: true, fingerprint, settingIdentity, validUntil, ...(live ? {live, validUntilMono, meta: 'container'} : {})};
  }
  if (item?.status !== 'active' || m?.enabled !== true || m.auto_events_disabled !== true) return null;
  const ga4 = typeof m.ga4_id === 'string' && /^G-[A-Z0-9]{4,20}$/.test(m.ga4_id) ? m.ga4_id : '';
  const meta = typeof m.meta_pixel_id === 'string' && /^[0-9]{5,25}$/.test(m.meta_pixel_id) ? m.meta_pixel_id : '';
  return ga4 || meta ? {ga4, meta, fingerprint: `${VERSION}:${ga4}:${meta}`} : null;
}

// The networkless preview keeps its exact landing URL.
export function gtmPreviewPage(location, basePath) {
  return basePath === '/snowland' && location.href === GTM_LANDING;
}

function validLandingUrl(href, landing) {
  if (href === landing) return true;
  if (typeof href !== 'string' || !href.startsWith(landing + '?')) return false;
  const query = href.slice(landing.length + 1);
  if (!query || query.length > 2048) return false;
  const seen = new Set();
  for (const part of query.split('&')) {
    // Validate each raw pair rather than normalizing unknown keys or values.
    const match = /^([a-z_]+)=([A-Za-z0-9._~-]+)$/.exec(part);
    if (!match || match[0] !== part) return false;
    const [, key, value] = match;
    if (seen.has(key)) return false;
    seen.add(key);
    if (key === '_dbg' && value === '1') continue;
    if (GOOGLE_AD_FIELDS.has(key) && /^[0-9]{1,20}$/.test(value)) continue;
    if (key === 'gtm_debug' && /^[0-9]{10,16}$/.test(value)) continue;
    const compact = value.replace(/[-._~]/g, '');
    if (/^(?:0|(?:00)?8860?)9[0-9]{8}$/.test(compact) || /^[A-Za-z][0-9]{9}$/.test(compact)) return false;
    if (CLICK_IDS.has(key) && /^[A-Za-z0-9_-]{1,512}$/.test(value)) continue;
    if (CAMPAIGN_LABELS.has(key) && value.length <= 160) continue;
    return false;
  }
  return true;
}

export function gtmLivePage(location, basePath) {
  return basePath === '/snowland' && validLandingUrl(location.href, GTM_LANDING);
}

// An opaque, fixed data document: no inherited URL/base, credentials, parent
// DOM, or messages. This preview document never contains a remote loader.
function previewDocument() {
  const fakeLoader = `document.documentElement.dataset.loaded = '${GTM_ID}';`;
  const fakeSource = `data:text/javascript,${encodeURIComponent(fakeLoader)}`;
  const html = `<!doctype html><html><head><meta charset="utf-8"><meta name="referrer" content="no-referrer">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' data:; base-uri 'none'; form-action 'none'">
    <script>(() => {
    if (self.origin !== 'null' || document.referrer || !document.baseURI.startsWith('data:')) return;
    window.dataLayer = [];
    function gtag(){dataLayer.push(Array.from(arguments));}
    gtag('consent','default',{analytics_storage:'denied',ad_storage:'denied',ad_user_data:'denied',ad_personalization:'denied'});
    gtag('consent','update',{analytics_storage:'granted',ad_storage:'denied',ad_user_data:'denied',ad_personalization:'denied'});
    dataLayer.push({event:'gtm.js',container:'${GTM_ID}'});
    dataLayer.push({event:'snowland_intro_view',page_category:'home'});
    const loader = document.createElement('script');
    loader.async = true;
    loader.src = ${JSON.stringify(fakeSource)};
    loader.onerror = () => { document.documentElement.dataset.loaded = 'failed'; loader.remove(); };
    document.head.appendChild(loader);
    })();</script></head><body></body></html>`;
  return `data:text/html,${encodeURIComponent(html)}`;
}

export function publicTrackingPage(href, basePath, origin) {
  try {
    const url = new URL(href, origin);
    if (!basePath || url.origin !== origin || url.search || url.hash || /[%\\]/.test(url.pathname)) return '';
    if (url.pathname === basePath || url.pathname === `${basePath}/`) return 'home';
    if (!url.pathname.startsWith(`${basePath}/`)) return '';
    const section = url.pathname.slice(basePath.length + 1).split('/')[0];
    return PUBLIC_SECTIONS.has(section) ? section : '';
  } catch { return ''; }
}

export function trackingButton(to) {
  if (typeof to !== 'string' || /[?#]/.test(to)) return '';
  const section = to.split('/')[1];
  return {booking: 'booking_start', course: 'view_courses', contact: 'contact_open', membership: 'membership_open'}[section] || '';
}

export function createTrackingRuntime(win, liveBuild = false) {
  let config = null, basePath = '', choice = null, started = false, halted = false, lastPage = '', cleanup = () => {};
  let ownGtag = null, ownFbq = null, notice = () => {}, refreshHint = () => {}, refreshNeeded = false;
  let previewFrame = null, previewAttempted = false, previewPending = false, previewPageHidden = false;
  let previewCleanup = null, previewChoiceChanged = () => {}, previewReceipt = null;
  let containerLayer = null, containerHalted = false, liveChecked = false, consentNavigation = false;
  let deadlineTimer, deadlineWall, deadlineMono, liveWithdrawal;
  const key = () => `snowland:tracking${config?.gtmPreview ? '-preview' : ''}:${basePath}`;
  // Back/forward inside one document cannot be intercepted, so the container may
  // only enter a document that has never shown any page but the landing page.
  const navigation = win.performance?.getEntriesByType?.('navigation')?.[0];
  const entry = navigation?.name;
  const landingPage = liveBuild ? gtmLivePage : gtmPreviewPage;
  const landingEntry = href => (liveBuild ? validLandingUrl(href, GTM_ROOT) : href === GTM_ROOT) ||
    landingPage({href}, '/snowland');
  let leftLanding = !landingEntry(win.location.href) || Boolean(entry && !landingEntry(entry));
  const noteRoute = () => { if (!landingPage(win.location, '/snowland')) leftLanding = true; };
  // The preview needs Google consent; the live container needs Google AND Meta.
  const granted = value => value?.analytics === true && (!config?.live || value.marketing === true);
  const privacySignal = () => win.navigator.globalPrivacyControl === true || win.navigator.doNotTrack === '1';
  const local = () => /^(localhost|127\.0\.0\.1|\[::1\])$|\.localhost$/.test(win.location.hostname) || win.location.protocol !== 'https:';
  const page = () => publicTrackingPage(win.location.href, basePath, win.location.origin);
  const competingTracking = () => started || win.gtag || win.dataLayer || win.fbq || win._fbq || win.google_tag_manager;
  const parseReceipt = raw => {
    try { return JSON.parse(raw); } catch { return null; }
  };
  const readLive = () => {
    const receipt = win.localStorage.getItem(LIVE_KEY);
    const withdrawal = win.localStorage.getItem(WITHDRAWAL_KEY);
    const grant = parseReceipt(receipt);
    return {receipt, withdrawal, value: (grant && (grant.withdrawal ?? null) === withdrawal) ? grant : parseReceipt(withdrawal)};
  };
  // A decision received after this document starts cannot opt this document in.
  let initialLive = null, consentDeadlineMono = -Infinity;
  if (liveBuild && !leftLanding) {
    try {
      initialLive = readLive();
      consentDeadlineMono = win.performance.now() + (initialLive.value?.expires - Date.now());
    } catch { /* The settings UI reports a storage failure when it reads the preference. */ }
  }
  function removePreviewFrame() {
    const frame = previewFrame;
    previewFrame = null;
    frame?.remove();
  }
  function haltContainer() {
    if (!containerLayer || containerHalted) return;
    containerHalted = true; halted = true;
    win.clearTimeout(deadlineTimer);
    for (const id of CONTAINER_GA_IDS) win[`ga-disable-${id}`] = true;
    // A vendor's push or consent call can execute a tag before returning.
    // Drop writes and retire both queues without invoking any vendor callback.
    const oldPixels = new Set([win.fbq, win._fbq]);
    const layers = new Set([containerLayer, win.dataLayer]);
    const sink = function() {};
    Object.assign(sink, {queue: [], push: sink, loaded: true, version: '2.0', disablePushState: true});
    function block(name, value) {
      try { Object.defineProperty(win, name, {configurable: false, enumerable: true, get: () => value, set: sink}); }
      catch { try { Object.defineProperty(win, name, {value, writable: false}); } catch { /* Vendor owns this property. */ } }
    }
    block('fbq', sink);
    block('_fbq', sink);
    block('gtag', sink);
    for (const layer of layers) {
      if (!Array.isArray(layer)) continue;
      try { Object.defineProperty(layer, 'push', {value: sink, configurable: false, writable: false}); } catch { /* Vendor owns push. */ }
      try { layer.length = 0; } catch { /* Vendor owns the queue. */ }
    }
    block('dataLayer', containerLayer);
    for (const pixel of oldPixels) {
      try { if (pixel?.queue) pixel.queue.length = 0; } catch { /* Vendor owns the queue. */ }
    }
    needRefresh();
  }
  function stopPreview() {
    removePreviewFrame();
    haltContainer();
  }
  const matchesInitial = snapshot => snapshot && initialLive && snapshot.receipt === initialLive.receipt &&
    snapshot.withdrawal === initialLive.withdrawal;
  const remaining = () => Math.min(deadlineWall - Date.now(), deadlineMono - win.performance.now());
  function reconcileLive(force = false) {
    let snapshot;
    try { snapshot = readLive(); } catch { /* Fail closed below. */ }
    const consentElapsed = matchesInitial(snapshot) && win.performance.now() >= consentDeadlineMono;
    const next = privacySignal() ? {analytics: false, marketing: false}
      : (consentElapsed ? null : validChoice(snapshot?.value));
    if (containerLayer && (!matchesInitial(snapshot) || !granted(next) || remaining() <= 0 ||
      !gtmLivePage(win.location, basePath))) haltContainer();
    const changed = liveWithdrawal !== snapshot?.withdrawal;
    liveWithdrawal = snapshot?.withdrawal;
    updatePreviewChoice(next, force || changed);
    if (!snapshot) notice('無法讀取隱私偏好，追蹤保持關閉。');
    return snapshot;
  }
  // Only deadlines and chunks of the browser's maximum timer delay.
  function armDeadline() {
    win.clearTimeout(deadlineTimer);
    if (containerHalted) return;
    const delay = remaining();
    if (delay <= 0) { haltContainer(); return; }
    deadlineTimer = win.setTimeout(() => {
      reconcileLive();
      armDeadline();
    }, Math.min(Math.ceil(delay), MAX_TIMEOUT));
  }
  // A URL differing only by fragment stays in this document, where the container
  // could read it, and assign() would not replace the document either. So the
  // address is left unchanged and the page only scrolls there.
  const sameDocumentAnchor = target => target.href.includes('#') && target.href.split('#')[0] === win.location.href.split('#')[0];
  function reveal(target) {
    try {
      const id = decodeURIComponent(target.hash.slice(1));
      if (id) win.document.getElementById(id)?.scrollIntoView();
      else win.scrollTo(0, 0);
    } catch { /* A malformed anchor only loses the scroll. */ }
  }
  function onContainerClick(event) {
    if (event.button !== 0) return;
    const link = event.target?.closest?.('a[href]');
    if (!link) return;
    const target = new URL(link.href, win.location.href);
    if (!sameDocumentAnchor(target)) return;
    // This capture listener precedes the container's click listeners.
    event.stopImmediatePropagation();
    const context = link.target || win.document.querySelector('base[target]')?.target;
    if (context?.toLowerCase() === '_blank' || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    reveal(target);
  }
  function loadContainer() {
    const base = basePath;
    try {
      // Installed for the life of the document: leaving the landing page is a full
      // navigation, so the container never sees another route or its DOM.
      for (const method of ['pushState', 'replaceState']) {
        const original = win.history[method];
        win.history[method] = function(state, unused, url) {
          if (url != null) {
            const target = new URL(url, win.location.href);
            if (sameDocumentAnchor(target)) { reveal(target); return; }
            if (!gtmLivePage(target, base) || target.href !== win.location.href) {
              win.location[method === 'replaceState' ? 'replace' : 'assign'](target.href);
              return;
            }
          }
          return original.call(win.history, state, unused, url);
        };
      }
      win.addEventListener('click', onContainerClick, true);
      const layer = containerLayer = win.dataLayer = [];
      const containerGtag = function() { layer.push(arguments); };
      containerGtag('consent', 'default', DENIED);
      containerGtag('consent', 'update', {...DENIED, analytics_storage: 'granted'});
      layer.push({'gtm.start': Date.now(), event: 'gtm.js'});
      const node = win.document.createElement('script');
      node.async = true; node.referrerPolicy = 'no-referrer';
      node.src = `https://www.googletagmanager.com/gtm.js?id=${GTM_ID}`;
      node.onerror = () => { haltContainer(); notice('追蹤服務無法載入，已停止追蹤；不影響網站使用。'); };
      win.document.head.appendChild(node);
    } catch {
      haltContainer();
      notice('追蹤服務無法載入，已停止追蹤；不影響網站使用。');
    }
  }
  function disposePreview() {
    stopPreview();
    previewPending = false;
    previewPageHidden = false;
    previewCleanup?.();
    previewCleanup = null;
    previewChoiceChanged = () => {};
    if (config?.gtmPreview) { previewAttempted = true; config = null; choice = null; }
  }
  function validChoice(value) {
    const now = Date.now();
    return !privacySignal() && value?.fingerprint === config.fingerprint && value.expires > now &&
      value.expires <= now + MAX_AGE && typeof value.analytics === 'boolean' && typeof value.marketing === 'boolean' &&
      (!config.gtmPreview || (value.settingIdentity === config.settingIdentity && (config.live || !value.marketing)))
      ? value : null;
  }
  function readChoice() {
    let value = null;
    try {
      const raw = win.localStorage.getItem(key());
      if (config.gtmPreview && basePath === '/snowland') previewReceipt = raw;
      value = validChoice(JSON.parse(raw || 'null'));
    } catch { notice('無法讀取隱私偏好，追蹤保持關閉。'); }
    return privacySignal() ? {analytics: false, marketing: false} : value;
  }
  function updatePreviewChoice(next, force = false) {
    const changed = choice?.analytics !== next?.analytics || choice?.marketing !== next?.marketing || choice?.expires !== next?.expires;
    choice = next;
    if (changed || force) previewChoiceChanged(next);
  }
  function bindPreview() {
    if (previewCleanup) return true;
    let active = true;
    const originalPush = win.history.pushState, originalReplace = win.history.replaceState;
    function guard(original) {
      return function(state, unused, url) {
        if (active && url != null && !landingPage(new URL(url, win.location.href), basePath)) {
          leftLanding = true; previewAttempted = true; removePreviewFrame();
        }
        return original.call(win.history, state, unused, url);
      };
    }
    const push = guard(originalPush), replace = guard(originalReplace);
    const onNavigation = () => {
      if (active && !landingPage(win.location, basePath)) { leftLanding = true; previewAttempted = true; stopPreview(); }
    };
    const onPageHide = event => {
      if (!active) return;
      // A live document that is really unloading takes the container with it.
      if (!event.persisted) { if (!containerLayer) disposePreview(); return; }
      // A cached React tree will not necessarily configure again on restore.
      // Keep its preference binding, but retire the frame and consume the attempt.
      previewPageHidden = true;
      previewAttempted = true;
      liveChecked = true;
      removePreviewFrame();
    };
    const onPageShow = event => {
      if (!active || !event.persisted) return;
      previewPageHidden = false;
      previewAttempted = true;
      removePreviewFrame();
      // Reconcile local storage only; never refetch or initialize on BFCache restore.
      if (config?.live) reconcileLive(true);
      else if (config?.gtmPreview) updatePreviewChoice(readChoice(), true);
    };
    const onStorage = event => {
      if (!active || !config?.gtmPreview) return;
      if (event.key !== null && (config.live ? event.key !== LIVE_KEY && event.key !== WITHDRAWAL_KEY : event.key !== key())) return;
      try { if (event.storageArea && event.storageArea !== win.localStorage) return; }
      catch { stopPreview(); return; }
      if (config.live) { reconcileLive(); return; }
      const previousReceipt = previewReceipt;
      const next = readChoice();
      // Read the current receipt, not a queued event's stale value. A new
      // explicit grant from another tab can start a new consent period.
      if (!previewPageHidden && granted(next) && !granted(choice) && event.key === key() && gtmPreviewPage(win.location, basePath) &&
        previousReceipt !== previewReceipt && event.newValue === previewReceipt) {
        previewAttempted = false;
      }
      updatePreviewChoice(next);
      syncPreview();
    };
    previewCleanup = () => {
      active = false;
      if (win.history.pushState === push) win.history.pushState = originalPush;
      if (win.history.replaceState === replace) win.history.replaceState = originalReplace;
      win.removeEventListener('popstate', onNavigation, true);
      win.removeEventListener('hashchange', onNavigation, true);
      win.removeEventListener('pagehide', onPageHide, true);
      win.removeEventListener('pageshow', onPageShow, true);
      win.removeEventListener('storage', onStorage);
    };
    try {
      win.history.pushState = push;
      win.history.replaceState = replace;
      win.addEventListener('popstate', onNavigation, true);
      win.addEventListener('hashchange', onNavigation, true);
      win.addEventListener('pagehide', onPageHide, true);
      win.addEventListener('pageshow', onPageShow, true);
      win.addEventListener('storage', onStorage);
      return true;
    } catch {
      disposePreview();
      previewAttempted = true;
      notice('追蹤服務無法載入，已停止追蹤；不影響網站使用。');
      return false;
    }
  }
  function syncPreview() {
    if (!config?.gtmPreview || config.live) return;
    updatePreviewChoice(readChoice());
    const eligible = granted(choice) &&
      choice.expires > Date.now() && (config.validUntil === null || config.validUntil > Date.now()) &&
      !previewPageHidden && !privacySignal() && !competingTracking() &&
      gtmPreviewPage(win.location, basePath);
    if (!eligible) {
      if (privacySignal() || previewPageHidden || (config.validUntil !== null && config.validUntil <= Date.now())) previewAttempted = true;
      stopPreview(); return;
    }
    if (previewPending || previewFrame || previewAttempted) return;
    if (!bindPreview()) return;
    previewAttempted = true;
    try {
      const frame = win.document.createElement('iframe');
      frame.hidden = true;
      frame.title = 'SnowLand GTM isolated test';
      frame.setAttribute('sandbox', 'allow-scripts');
      frame.referrerPolicy = 'no-referrer';
      frame.src = previewDocument();
      previewFrame = frame;
      frame.onerror = () => { if (previewFrame === frame) stopPreview(); };
      win.document.body.appendChild(frame);
    } catch {
      stopPreview();
      notice('追蹤服務無法載入，已停止追蹤；不影響網站使用。');
    }
  }
  const referrerSafe = (live = false) => {
    if (!win.document.referrer) return true;
    try {
      const ref = new URL(win.document.referrer);
      // Saving consent reloads the same approved landing URL. Do not extend
      // this exception to other referrals, query changes, or other routes.
      if (live && navigation?.type === 'reload' && ref.href === win.location.href &&
        gtmLivePage(win.location, basePath)) return true;
      return !ref.search && !ref.hash && (ref.origin !== win.location.origin || Boolean(publicTrackingPage(ref.href, basePath, win.location.origin)));
    } catch { return false; }
  };
  function stop() {
    halted = true;
    if (config?.ga4) win[`ga-disable-${config.ga4}`] = true;
    try { if (ownGtag) ownGtag('consent', 'update', {analytics_storage: 'denied', ad_storage: 'denied', ad_user_data: 'denied', ad_personalization: 'denied'}); } catch { /* Vendor failures must not block navigation. */ }
    try { if (ownFbq) ownFbq('consent', 'revoke'); } catch { /* Full navigation removes the failed SDK. */ }
  }
  // 小陌規則（team-rules §9）：不自動整頁重新載入。已載入的追蹤程式無法卸載，
  // 先停止並撤回同意，再提示使用者按「重新整理」完全移除。
  function needRefresh() {
    refreshNeeded = true;
    refreshHint();
  }
  function guardNavigation() {
    const originals = {};
    for (const method of ['pushState', 'replaceState']) {
      const original = win.history[method];
      originals[method] = original;
      const guarded = function(state, unused, url) {
        if (url != null && !publicTrackingPage(url, basePath, win.location.origin)) {
          stop(); cleanup();
          win.location[method === 'replaceState' ? 'replace' : 'assign'](new URL(url, win.location.href).href);
          return;
        }
        return original.call(win.history, state, unused, url);
      };
      win.history[method] = guarded;
      originals[`${method}Guard`] = guarded;
    }
    const pop = () => { if (!page()) { stop(); cleanup(); needRefresh(); } };
    win.addEventListener('popstate', pop);
    cleanup = () => {
      for (const method of ['pushState', 'replaceState']) {
        if (win.history[method] === originals[`${method}Guard`]) win.history[method] = originals[method];
      }
      win.removeEventListener('popstate', pop);
    };
  }
  function script(src) {
    const node = win.document.createElement('script');
    node.async = true; node.src = src; node.referrerPolicy = 'no-referrer';
    node.onerror = () => { stop(); notice('追蹤服務無法載入，已停止追蹤；不影響網站使用。'); };
    win.document.head.appendChild(node);
  }
  function sendPage() {
    const category = page();
    if (!started || halted || privacySignal() || !category || win.location.href === lastPage) return;
    lastPage = win.location.href;
    if (ownGtag && choice.analytics) ownGtag('event', 'page_view', {
      send_to: config.ga4, page_title: category,
      page_location: `${win.location.origin}${basePath}/${category === 'home' ? '' : category}`,
      page_referrer: '',
    });
    if (ownFbq && choice.marketing) ownFbq('trackSingle', config.meta, 'PageView', {page_category: category});
  }
  function start() {
    if (!config || !choice || halted || privacySignal() || !page() || !referrerSafe() || local()) return;
    if (started) { sendPage(); return; }
    const ga = choice.analytics && config.ga4, meta = choice.marketing && config.meta;
    if (!ga && !meta) return;
    if ((ga && ((win.gtag && win.gtag !== ownGtag) || (win.dataLayer && !ownGtag))) || (meta && ((win.fbq && win.fbq !== ownFbq) || (win._fbq && win._fbq !== ownFbq)))) {
      notice('偵測到其他追蹤程式，已停止載入，請管理員檢查設定。'); return;
    }
    guardNavigation(); started = true;
    if (ga) {
      win.dataLayer = win.dataLayer || [];
      ownGtag = function() { win.dataLayer.push(arguments); };
      win.gtag = ownGtag; win[`ga-disable-${ga}`] = false;
      ownGtag('consent', 'default', {analytics_storage: 'denied', ad_storage: 'denied', ad_user_data: 'denied', ad_personalization: 'denied'});
      ownGtag('consent', 'update', {analytics_storage: 'granted', ad_storage: 'denied', ad_user_data: 'denied', ad_personalization: 'denied'});
      ownGtag('js', new Date());
      ownGtag('config', ga, {send_page_view: false, allow_google_signals: false, allow_ad_personalization_signals: false,
        page_title: page(), page_referrer: '', page_location: `${win.location.origin}${basePath}/${page() === 'home' ? '' : page()}`});
      script(`https://www.googletagmanager.com/gtag/js?id=${ga}`);
    }
    if (meta) {
      ownFbq = function() { if (ownFbq.callMethod) ownFbq.callMethod.apply(ownFbq, arguments); else ownFbq.queue.push(arguments); };
      ownFbq.queue = []; ownFbq.loaded = true; ownFbq.version = '2.0'; ownFbq.disablePushState = true;
      win.fbq = ownFbq; win._fbq = ownFbq;
      ownFbq('consent', 'grant'); ownFbq('set', 'autoConfig', false, meta); ownFbq('init', meta);
      script('https://connect.facebook.net/en_US/fbevents.js');
    }
    sendPage();
  }
  function safely(action) {
    try { action(); }
    catch { stop(); notice('追蹤服務無法執行，已停止追蹤；不影響網站使用。'); }
  }
  function saveLive(selected, expected) {
    if (consentNavigation || !gtmLivePage(win.location, basePath)) return false;
    const snapshot = reconcileLive();
    if (!snapshot) return false;
    const allow = granted(selected);
    const changed = choice?.analytics !== selected.analytics || choice?.marketing !== selected.marketing;
    if (allow && (expected?.withdrawal !== snapshot.withdrawal || previewPending || previewPageHidden)) {
      updatePreviewChoice(choice, true);
      return false;
    }
    if (allow && !changed) return true;

    haltContainer();
    const stored = {...selected, fingerprint: config.fingerprint, settingIdentity: config.settingIdentity,
      expires: Date.now() + MAX_AGE};
    try {
      // Denial has its own record: a concurrent grant can write only to the
      // grant key, and its old revision can never supersede this withdrawal.
      if (allow) {
        win.localStorage.setItem(LIVE_KEY, JSON.stringify({...stored, withdrawal: snapshot.withdrawal}));
        if (win.localStorage.getItem(WITHDRAWAL_KEY) !== snapshot.withdrawal) {
          reconcileLive(true);
          return false;
        }
      } else {
        const revision = `${Date.now()}-${Math.random()}`;
        win.localStorage.setItem(WITHDRAWAL_KEY, JSON.stringify({...stored, revision}));
      }
    } catch {
      notice('無法儲存隱私偏好，追蹤保持關閉。');
      return false;
    }
    if (changed) {
      consentNavigation = true;
      win.location.reload();
    } else reconcileLive();
    return true;
  }
  return {
    configure(next, base, onNotice = () => {}, onRefreshNeeded = () => {}, {pendingPreview = false, onPreviewChoice = () => {}} = {}) {
      notice = onNotice; refreshHint = onRefreshNeeded;
      noteRoute();
      if (refreshNeeded) refreshHint();
      if (pendingPreview && !next && (!config || (config.gtmPreview && base === basePath)) &&
        base === '/snowland' && win.location.origin === 'https://snowland.tw') {
        basePath = base;
        previewChoiceChanged = onPreviewChoice;
        previewPending = true;
        // Observe page departure even before the first settings response.
        if (!competingTracking() && !bindPreview()) return null;
        // Only the finite, networkless test document can remain alive under the
        // last confirmed setting. No new document may start during a refetch.
        if (config?.live) reconcileLive();
        else syncPreview();
        return choice;
      }
      const firstLiveCheck = liveBuild && !liveChecked && base === '/snowland' && win.location.origin === 'https://snowland.tw';
      if (firstLiveCheck) liveChecked = true;
      if (started && (next?.fingerprint !== config?.fingerprint || base !== basePath)) { stop(); needRefresh(); }
      const samePreview = config?.gtmPreview && next?.gtmPreview && next.fingerprint === config.fingerprint &&
        next.settingIdentity === config.settingIdentity && base === basePath;
      const wasHidden = previewPageHidden;
      if (!samePreview) disposePreview();
      config = next; basePath = base;
      if (!samePreview) choice = null;
      if (!config) return null;
      if (config.gtmPreview) {
        previewPending = false;
        previewPageHidden = wasHidden;
        previewChoiceChanged = onPreviewChoice;
        if (basePath === '/snowland' && win.location.origin === 'https://snowland.tw' && !competingTracking() && !bindPreview()) return null;
        if (config.live) {
          const wall = config.validUntil ?? Infinity, mono = config.validUntilMono;
          const earlierDeadline = containerLayer && (wall < deadlineWall || mono < deadlineMono);
          if (earlierDeadline) {
            deadlineWall = Math.min(deadlineWall, wall);
            deadlineMono = Math.min(deadlineMono, mono);
          }
          const snapshot = reconcileLive();
          if (firstLiveCheck && !leftLanding && !previewPageHidden && referrerSafe(true) && !competingTracking() &&
            gtmLivePage(win.location, basePath) && granted(choice) && matchesInitial(snapshot)) {
            deadlineWall = Math.min(choice.expires, wall);
            deadlineMono = Math.min(consentDeadlineMono, mono);
            if (remaining() > 0) { loadContainer(); armDeadline(); }
          } else if (earlierDeadline) armDeadline();
        } else syncPreview();
        return choice;
      }
      choice = readChoice();
      if (!wasHidden) safely(start); return choice;
    },
    save(next, expected) {
      if (!config) return false;
      if (expected && (expected.fingerprint !== config.fingerprint || expected.base !== basePath ||
        (expected.settingIdentity !== config.settingIdentity && (config.live ? granted(next) : next.analytics === true)))) return false;
      const selected = {analytics: !privacySignal() && next.analytics === true && Boolean(config.ga4 || config.gtmPreview), marketing: !privacySignal() && next.marketing === true && Boolean(config.meta)};
      if (config.live) return saveLive(selected, expected);
      if (config.gtmPreview && granted(next) && (previewPending || previewPageHidden)) {
        syncPreview();
        // Saving an unchanged valid grant is harmless; a pending response can
        // never create, extend or renew consent. Withdrawal remains available.
        return !previewPageHidden && granted(choice);
      }
      const stored = {...selected, fingerprint: config.fingerprint, expires: Date.now() + MAX_AGE,
        ...(config.gtmPreview ? {settingIdentity: config.settingIdentity} : {})};
      try { win.localStorage.setItem(key(), JSON.stringify(stored)); }
      catch { if (config.gtmPreview) stopPreview(); notice('無法儲存隱私偏好，追蹤保持關閉。'); return false; }
      if (config.gtmPreview) {
        if (granted(selected) && !granted(choice)) previewAttempted = false;
        choice = stored;
        syncPreview();
        previewChoiceChanged(choice);
        return true;
      }
      choice = selected;
      if (started) { stop(); needRefresh(); } else safely(start);
      return true;
    },
    page: () => { noteRoute(); if (config?.live) reconcileLive(); else if (config?.gtmPreview) syncPreview(); else safely(sendPage); },
    disposePreview,
    liveWithdrawal: () => liveWithdrawal,
    containerStopped: () => containerHalted,
    button(name) {
      if (!started || halted || privacySignal() || !page() || !BUTTONS.has(name)) return;
      safely(() => {
        if (ownGtag && choice.analytics) ownGtag('event', 'navigation_click', {send_to: config.ga4, button_name: name});
        if (ownFbq && choice.marketing) ownFbq('trackSingleCustom', config.meta, 'NavigationClick', {button_name: name});
      });
    },
    refreshNeeded: () => refreshNeeded,
    isLocal: local,
    privacySignal,
  };
}

export const siteTracking = typeof window === 'undefined' ? null : createTrackingRuntime(window,
  typeof __SNOWLAND_GTM_LIVE__ !== 'undefined' && __SNOWLAND_GTM_LIVE__);
