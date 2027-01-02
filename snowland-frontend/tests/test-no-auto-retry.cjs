// 小陌規則（team-rules §9）：前端請求失敗不可自動重送，也不可自動重抓、輪詢或自動整頁重新載入。
// 失敗時顯示錯誤，由使用者按「重試」／「重新整理」。此測試擋住任何回頭的自動重送寫法。
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const root = path.resolve(__dirname, '..')
const srcRoot = path.join(root, 'src')
const rel = file => path.relative(root, file).split(path.sep).join('/')

function walk(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap(entry => {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) return walk(full)
    return /\.(tsx?|jsx?)$/.test(entry.name) ? [full] : []
  })
}
const files = walk(srcRoot).map(file => ({ file: rel(file), text: fs.readFileSync(file, 'utf8') }))
const lineOf = (text, index) => text.slice(0, index).split('\n').length
const problems = []
const flag = (file, text, index, why) => problems.push(`${file}:${lineOf(text, index)} ${why}`)

// 1. 全域 QueryClient 預設：不重試、不在聚焦／重連時重抓、不輪詢。
const main = fs.readFileSync(path.join(srcRoot, 'main.tsx'), 'utf8')
const queries = main.match(/queries:\s*\{([\s\S]*?)\}/)
assert.ok(queries, 'main.tsx must configure QueryClient defaultOptions.queries')
assert.match(queries[1], /\bretry:\s*false\b/, 'Global query retry must be false')
assert.match(queries[1], /\brefetchOnWindowFocus:\s*false\b/, 'Global refetchOnWindowFocus must be false')
assert.match(queries[1], /\brefetchOnReconnect:\s*false\b/, 'Global refetchOnReconnect must be false')
assert.doesNotMatch(queries[1], /\brefetchInterval:(?!\s*false\b)/, 'Global refetchInterval must be absent or false')
const mutations = main.match(/mutations:\s*\{([\s\S]*?)\}/)
assert.ok(mutations && /\bretry:\s*false\b/.test(mutations[1]), 'Global mutation retry must be false')

// 2. 不可安裝自動重送套件。
const pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'))
for (const name of ['axios-retry', 'retry-axios', 'fetch-retry', 'p-retry', 'async-retry']) {
  assert.ok(!pkg.dependencies?.[name] && !pkg.devDependencies?.[name], `${name} must not be installed`)
}

// `retry:` 函式只允許作為「使用者按重試」的 callback 回傳（明列檔案）。
const manualRetryCallbacks = new Set([
  'src/hooks/useCourseCategories.ts', // 回傳 retry()，由「重新載入」按鈕呼叫
  'src/api/websiteCoaches.js', // 回傳 retry()，由 CoachLoadNotice「重新載入」按鈕呼叫
])

// setInterval 只允許非網路用途，逐檔列出原因。
const allowedIntervals = {
  'src/pages/site/CoachPage.jsx': 1, // 教練照片輪播
  'src/pages/site/SummerPhotographyPage.jsx': 3, // 三組照片輪播
  'src/pages/BookingFlowPage.tsx': 1, // 送出中的步驟文字輪替
}

// 延遲送出的單次請求（debounce），不是失敗重送或輪詢。
const allowedDelayedRequests = [
  ['src/pages/BookingFlowPage.tsx', 'previewDiscounts('], // 使用者輸入後 350ms 試算折扣
]

// 整頁重新載入只允許「使用者按的按鈕」：onClick={() => window.location.reload()}，逐檔列數量。
const manualReloadButtons = {
  'src/admin/pages/OrdersPage.tsx': 1, // 訂單載入失敗「重新載入」
  'src/components/booking/SchoolBookingGate.tsx': 1, // 學校資訊載入失敗「重新載入」
  'src/components/site/PhotographyContentGate.jsx': 1, // 攝影內容載入失敗「重新載入」
  'src/components/site/SiteTracking.jsx': 1, // 追蹤設定變更後「重新整理」
  'src/utils/siteTracking.js': 1, // 使用者改變 GTM 偏好後儲存，重新開啟首頁套用選擇
}

// 換到「其他網址」的整頁導向（不是重新整理目前頁面），逐檔列數量與原因；新增者須審查後加入。
const allowedNavigations = {
  'src/admin/components/InstagramPostSettings.tsx': 1, // 使用者按「連結」後前往 Instagram OAuth
  'src/admin/components/MetaChannelSettings.tsx': 1, // 使用者按「授權」後前往 Meta OAuth
  'src/admin/components/LearnerCourseTools.tsx': 1, // 使用者按下載，改走附件下載網址
  'src/admin/layout/AdminLayout.tsx': 1, // 無權限頁「回首頁」按鈕
  'src/components/auth/GoogleLoginButton.tsx': 1, // 登入成功後前往原頁
  'src/hooks/useAuth.ts': 1, // 確認登出後前往首頁
  'src/pages/AuthCallbackPage.tsx': 2, // 登入回呼完成後前往原頁／無租戶回根目錄
  'src/utils/siteTracking.js': 2, // 直接 SDK 與 GTM 各有一處整頁導覽
}

// 追蹤程式的例外不只看總數：整頁導向與唯一的 pageshow 處理都要逐字符合（忽略縮排與註解）。
const squash = text => text.replace(/\/\/.*$/gm, '').replace(/\s+/g, ' ').trim()
const trackingNavigations = [
  // GTM 容器：換到不同網址時用新文件重新判定，避免原容器看到新網址。
  "if (!gtmLivePage(target, base) || target.href !== win.location.href) { win.location[method === 'replaceState' ? 'replace' : 'assign'](target.href); return; }",
  // 直接 SDK：只在前往非公開頁時先停止追蹤再前往。
  "if (url != null && !publicTrackingPage(url, basePath, win.location.origin)) { stop(); cleanup(); win.location[method === 'replaceState' ? 'replace' : 'assign'](new URL(url, win.location.href).href); return; }",
]
const trackingConsentReload = "if (changed) { consentNavigation = true; win.location.reload(); } else reconcileLive();"
// BFCache 還原只重讀本機同意，不抓資料、不重新載入。
const trackingPageShow = "const onPageShow = event => { if (!active || !event.persisted) return; previewPageHidden = false; previewAttempted = true; removePreviewFrame(); if (config?.live) reconcileLive(true); else if (config?.gtmPreview) updatePreviewChoice(readChoice(), true); };"
const occurrences = (text, part) => text.split(part).length - 1

const networkCall = /\b(refetch\w*|invalidateQueries|resetQueries|fetch\w*|preview\w*|load\w*|adminApi\.\w+|api\.\w+|axios(\.\w+)?|reload)\s*\(/

function callText(text, start) {
  let depth = 0
  for (let i = text.indexOf('(', start); i < text.length; i++) {
    if (text[i] === '(') depth++
    else if (text[i] === ')' && --depth === 0) return text.slice(start, i + 1)
  }
  return text.slice(start)
}

for (const { file, text } of files) {
  for (const m of text.matchAll(/\brefetchInterval\s*:(?!\s*false\b)/g)) flag(file, text, m.index, 'refetchInterval polling is forbidden')
  // 物件簡寫 `{ refetchInterval }` / `refetchInterval,` 也算設定輪詢。
  for (const m of text.matchAll(/[{,]\s*refetchInterval\s*[,}]/g)) flag(file, text, m.index, 'refetchInterval shorthand polling is forbidden')
  for (const m of text.matchAll(/\b(refetchOnWindowFocus|refetchOnReconnect|refetchOnMount)\s*:(?!\s*false\b)/g)) {
    flag(file, text, m.index, `${m[1]} must be false or omitted`)
  }
  for (const m of text.matchAll(/\bretryDelay\s*:/g)) flag(file, text, m.index, 'retryDelay implies automatic retry')
  // retry: 只能是 false 或 0；true、正整數、函式、變數（retry: somePolicy）都可能是自動重試。
  // 例外：明列檔案中「使用者按重試」的 callback，以及 destructuring 改名（const { retry: retryX } = ...）。
  for (const m of text.matchAll(/\bretry\s*:\s*(?!(?:false|0)\b)(?=\S)/g)) {
    if (manualRetryCallbacks.has(file)) continue
    const destructuring = /\b(?:const|let|var)\s*\{[^{}=;]*$/.test(text.slice(Math.max(0, m.index - 300), m.index))
    if (!destructuring) flag(file, text, m.index, 'retry must be false or 0 (no automatic retry)')
  }
  for (const m of text.matchAll(/\b(axios-retry|retry-axios|fetch-retry)\b/g)) flag(file, text, m.index, `${m[1]} is forbidden`)
  for (const m of text.matchAll(/addEventListener\(\s*['"](focus|visibilitychange|online|pageshow)['"]/g)) {
    // One BFCache handler in the tracking runtime may reconcile local consent.
    if (file === 'src/utils/siteTracking.js' && text.startsWith("addEventListener('pageshow', onPageShow, true)", m.index) &&
      occurrences(text, "addEventListener('pageshow'") === 1 && occurrences(text, 'const onPageShow') === 1 &&
      occurrences(squash(text), trackingPageShow) === 1) continue
    flag(file, text, m.index, `re-fetching on window ${m[1]} is automatic refetch; use a manual 重新整理 button`)
  }

  const intervals = [...text.matchAll(/\bsetInterval\s*\(/g)]
  if (intervals.length > (allowedIntervals[file] || 0)) {
    flag(file, text, intervals[0].index, `setInterval not allow-listed (${intervals.length} found); polling is forbidden`)
  }
  for (const m of intervals) {
    if (networkCall.test(callText(text, m.index))) flag(file, text, m.index, 'setInterval must not trigger requests')
  }

  for (const m of text.matchAll(/\bsetTimeout\s*\(/g)) {
    const body = callText(text, m.index)
    if (!networkCall.test(body)) continue
    if (allowedDelayedRequests.some(([allowedFile, marker]) => allowedFile === file && body.includes(marker))) continue
    flag(file, text, m.index, 'setTimeout must not trigger a request (auto refetch/retry)')
  }

  // 只允許列出的手動按鈕，以及 GTM 偏好儲存的單次導向。
  const reloads = [...text.matchAll(/\blocation\.reload\s*\(/g)]
  for (const m of reloads) {
    const inClick = /onClick=\{\s*\(\)\s*=>\s*(?:window|win)\.$/.test(text.slice(Math.max(0, m.index - 60), m.index)) ||
      file === 'src/utils/siteTracking.js' && occurrences(squash(text), trackingConsentReload) === 1 &&
      squash(text.slice(m.index - 85, m.index + 65)).includes(trackingConsentReload)
    if (!inClick) flag(file, text, m.index, 'location.reload() outside a button onClick is an automatic reload; show a 重新整理 button instead')
  }
  if (reloads.length > (manualReloadButtons[file] || 0)) {
    flag(file, text, reloads[0].index, `location.reload() not allow-listed (${reloads.length} found); add a reviewed manual button entry`)
  }
  for (const m of text.matchAll(/\bhistory\.go\s*\(|\bnavigate\s*\(\s*0\s*\)/g)) flag(file, text, m.index, 'history.go()/navigate(0) reloads the page')
  // 導向目前網址等同重新整理。
  for (const m of text.matchAll(/\blocation\.(?:assign|replace)\s*\(\s*(?:window\.|win\.|document\.)?location\b|\blocation(?:\.href)?\s*=\s*(?:window\.|win\.|document\.)?location\b/g)) {
    flag(file, text, m.index, 'navigating to the current location is a reload')
  }
  // 任何 location / location.href / .search / .pathname 的指定都會整頁導向（含裸 location、globalThis.location）。
  // 已知限制（regex 抓不到，靠審查）：別名後呼叫（const l = window.location; l.reload()）、
  // 解構後 reload.call(...)、window.open(url, '_self')、允許清單檔案內透過變數導向目前網址
  // （const here = location.href; location.href = here）。
  // 排除非導向寫法：宣告（const location = useLocation()）、箭頭參數（location =>）、JSX 屬性（location={...}）。
  const navigations = [...text.matchAll(/\blocation\.(?:assign|replace)\s*\(|\blocation\s*\[|(?<!\b(?:const|let|var)\s+)\blocation(?:\.(?:href|search|pathname))?(?:\s+=|=(?!\{))(?![=>])/g)]
  if (navigations.length > (allowedNavigations[file] || 0)) {
    flag(file, text, navigations[0].index, `full-page navigation not allow-listed (${navigations.length} found); it must not be used to refresh`)
  }

  if (file === 'src/utils/siteTracking.js') {
    for (const expected of trackingNavigations) {
      if (occurrences(squash(text), expected) !== 1) flag(file, text, 0, `reviewed navigation changed or moved: ${expected}`)
    }
  }

  // axios 攔截器不得在錯誤時重送原請求。
  if (/interceptors\.response\.use/.test(text)) {
    for (const m of text.matchAll(/\b\w+(\.request)?\(\s*(error|err|e)\.config\b/g)) flag(file, text, m.index, 'axios interceptor must not resend error.config')
  }
}

assert.deepEqual(problems, [], `Automatic retry/refetch/polling/reload found:\n${problems.join('\n')}`)

// 3. 曾經輪詢或自動重抓的頁面必須提供手動按鈕。
const read = file => files.find(entry => entry.file === file).text
for (const [file, label] of [
  ['src/admin/pages/ChatSupportPage.tsx', '重新整理'],
  ['src/admin/pages/FrontendSupportPage.tsx', '重新整理'],
  ['src/admin/pages/OperationsHubPage.tsx', '重新整理'],
  ['src/admin/pages/VehiclePage.tsx', '重新整理'],
  ['src/pages/GuestAmendmentTopupPage.tsx', '重新整理'],
  ['src/components/site/SiteTracking.jsx', '{t("重新整理")}'],
]) assert.ok(read(file).includes(label), `${file} needs a manual ${label} button`)

console.log(`PASS no automatic retry/refetch/polling/page reload across ${files.length} source files`)
