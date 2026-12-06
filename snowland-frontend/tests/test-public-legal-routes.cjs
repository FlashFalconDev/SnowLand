const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const router = require('react-router-dom')
const testRouter = {
  ...router,
  Navigate: ({ to, replace }) => React.createElement('output', { 'data-replace': replace }, typeof to === 'string' ? to : router.createPath(to)),
}
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const root = path.resolve(__dirname, '..')
function load(file, resolve, globals = {}) {
  const source = fs.readFileSync(path.join(root, 'src', file), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  } })
  const context = { exports: {}, require: resolve, ...globals }
  vm.runInNewContext(outputText, context, { filename: file })
  return context.exports
}

const documents = load('data/site/publicLegalDocuments.ts', require)
const siteBasePath = load('hooks/useSiteBasePath.ts', require)
const basePathContext = React.createContext('')
const Stub = () => null
const SiteHeader = () => React.createElement('header', null, React.useContext(basePathContext))
let locale = 'zh-Hant'
const page = load('pages/site/PublicLegalPage.tsx', name => {
  if (name === '@/data/site/publicLegalDocuments') return documents
  if (name === '@/hooks/useSiteBasePath') return siteBasePath
  if (name === '@/components/site/SiteLink') return { SiteBasePathContext: basePathContext }
  if (name === '@/components/site/SiteHeader') return SiteHeader
  if (name === '@/contexts/SiteLocale') return { useSiteLocale: () => ({ locale, t: text => text }) }
  if (name.startsWith('@/components/site/')) return Stub
  return require(name)
})
let hostname = 'booking.example.test'
let rememberedSchool
let canReadStorage = true
const browser = {
  location: { get hostname() { return hostname } },
  localStorage: {
    getItem(key) {
      assert.equal(key, 'client_code')
      if (!canReadStorage) throw new Error('Storage unavailable')
      return rememberedSchool ?? null
    },
  },
}
const tenant = load('utils/tenant.ts', require, { localStorage: browser.localStorage })
const { default: App } = load('App.tsx', name => {
  if (name === 'react-router-dom') return testRouter
  if (name === '@/utils/tenant') return tenant
  if (name === '@/pages/site/PublicLegalPage') return page
  if (name === '@/hooks/useAuth') return { useAuth: () => assert.fail('Public documents must render without calling useAuth') }
  if (name.startsWith('@/')) return Stub
  return require(name)
}, { window: browser })

const cases = [
  ['/privacy', '隱私權政策', '客戶隱私權保障', '/snowland'],
  ['/terms', '會員條款', '客戶服務與權利義務', '/snowland'],
  ['/school-a/privacy', '隱私權政策', '與第三人共用個人資料之政策', '/school-a'],
  ['/school-a/terms', '會員條款', '滑雪課程安全性免責聲明', '/school-a'],
]
function render(url) {
  return renderToStaticMarkup(React.createElement(router.StaticRouter, { location: url }, React.createElement(App)))
}
for (const [url, title, copy, basePath] of cases) {
  const html = render(url)
  assert.ok(html.includes(`${title}</h1>`), url)
  assert.ok(html.includes(copy), url)
  assert.ok(html.includes(`<header>${basePath}</header>`), url)
  assert.ok(html.includes('mailto:land110602@gmail.com'), url)
  assert.ok(html.includes('2026-12-06'), url)
  assert.ok(html.includes('SnowLand 滑雪學校'), url)
  assert.ok(!html.includes('待確認後替換'), url)
}
for (const url of ['/privacy', '/school-a/privacy']) {
  const html = render(url)
  const lilyEnd = html.indexOf('修正後的條款將刊登於網站上。')
  assert.ok(lilyEnd >= 0, url)
  for (const disclosure of [
    '用於驗證身分的憑證及 Google 帳號基本資料，例如電子郵件、顯示名稱和大頭照網址。',
    'Google 帳號資料用於驗證身分、建立或登入帳號及顯示會員資料。',
    '不會出售 Google 帳號資料或用於廣告。',
    '供登入後顯示的會員資料',
  ]) {
    assert.ok(html.indexOf(disclosure) > lilyEnd, url)
  }
  assert.ok(html.includes('<li>前項但書之情形包括不限於：<ul><li>經由您書面同意。</li>'), url)
}

for (const [language, privacyTitle, termsTitle] of [
  ['en', 'Privacy policy', 'Terms of service'],
  ['ja', 'プライバシーポリシー', '利用規約'],
]) {
  locale = language
  assert.ok(render('/privacy').includes(`${privacyTitle}</h1>`))
  assert.ok(render('/school-a/terms').includes(`${termsTitle}</h1>`))
}

function assertCancellationRedirect(url, destination) {
  assert.equal(render(url), '<output data-replace="true">' + destination + '</output>')
}

assertCancellationRedirect('/cancellation-policy', '/snowland/cancellation-policy')
rememberedSchool = 'school-a'
assertCancellationRedirect('/cancellation-policy?source=guide#changes', '/school-a/cancellation-policy?source=guide#changes')
assert.ok(render('/privacy').includes('<header>/snowland</header>'))
assert.ok(render('/terms').includes('<header>/snowland</header>'))

hostname = 'WWW.SNOWLAND.TW'
assertCancellationRedirect('/cancellation-policy', '/snowland/cancellation-policy')
hostname = 'booking.example.test'
for (const invalid of ['', 'auth', 'terms', 'cancellation-policy', '../school-a', 'school-a/booking']) {
  rememberedSchool = invalid
  assertCancellationRedirect('/cancellation-policy', '/snowland/cancellation-policy')
}
canReadStorage = false
assertCancellationRedirect('/cancellation-policy', '/snowland/cancellation-policy')

const redirects = fs.readFileSync(path.join(root, 'public', '_redirects'), 'utf8')
assert.match(redirects, /^\/\*\s+\/index\.html\s+200\s*$/m)
console.log('PASS direct public and tenant legal routes, static localized copy, tenant cancellation redirects and SPA host fallback')
