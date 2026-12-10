// 小陌規則（team-rules §9）：前端請求失敗不可自動重送，也不可自動重抓或輪詢。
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

  // axios 攔截器不得在錯誤時重送原請求。
  if (/interceptors\.response\.use/.test(text)) {
    for (const m of text.matchAll(/\b\w+(\.request)?\(\s*(error|err|e)\.config\b/g)) flag(file, text, m.index, 'axios interceptor must not resend error.config')
  }
}

assert.deepEqual(problems, [], `Automatic retry/refetch/polling found:\n${problems.join('\n')}`)

// 3. 曾經輪詢或自動重抓的頁面必須提供手動按鈕。
const read = file => files.find(entry => entry.file === file).text
for (const [file, label] of [
  ['src/admin/pages/ChatSupportPage.tsx', '重新整理'],
  ['src/admin/pages/FrontendSupportPage.tsx', '重新整理'],
  ['src/admin/pages/OperationsHubPage.tsx', '重新整理'],
  ['src/admin/pages/VehiclePage.tsx', '重新整理'],
  ['src/pages/GuestAmendmentTopupPage.tsx', '重新整理'],
]) assert.ok(read(file).includes(label), `${file} needs a manual ${label} button`)

console.log(`PASS no automatic retry/refetch/polling across ${files.length} source files`)
