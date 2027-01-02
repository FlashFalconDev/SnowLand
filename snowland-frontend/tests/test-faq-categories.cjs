const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

function load(filename, requireModule) {
  const source = fs.readFileSync(path.join(__dirname, '..', 'src', filename), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, esModuleInterop: true },
  })
  const exports = {}
  vm.runInNewContext(outputText, { exports, require: requireModule })
  return exports
}

const categories = load('utils/faqCategories.ts')
const faq = [
  { metadata: { section: '預訂課程時', question: '舊課程問題' } },
  { metadata: {}, tags: ['上課期間'], title: '舊標籤問題' },
  { metadata: { section: '行前準備', question: '行前問題' } },
  { metadata: { section: '雪場選擇', question: '雪場問題' } },
  { metadata: { section: '親子課程', question: '親子問題' } },
  { metadata: {}, title: '不分組的舊問題' },
  { metadata: { section: '', question: '空字串的舊問題' }, tags: ['行前準備'] },
]

function renderFaq(category) {
  const dependencies = {
    react: React,
    'react-router-dom': { useParams: () => ({ category }), useNavigate: () => () => {} },
    '../../components/site/SiteLink': { SiteBasePathContext: React.createContext('/snowland') },
    '../../components/site/SiteFooter': () => null,
    '../../components/site/SiteHeader': () => null,
    '../../hooks/useSiteContent': { useSiteContent(location) {
      assert.equal(location, 'guides.faq')
      return { items: faq, isLoading: false }
    } },
    '../../contexts/SiteLocale': { useSiteLocale: () => ({ t: (text) => text }) },
    '../../utils/guideArticleHtml': { prepareGuideArticleHtml: (body) => ({ html: body || '' }) },
    '../../utils/faqCategories': categories,
  }
  const { default: FaqPage } = load('pages/site/FaqPage.jsx', (name) => dependencies[name])
  return renderToStaticMarkup(React.createElement(FaqPage))
}

const expected = {
  course: ['舊課程問題', '舊標籤問題'],
  preparation: ['行前問題'],
  skiresort: ['雪場問題'],
  familyski: ['親子問題'],
}
for (const [slug, titles] of Object.entries(expected)) {
  const html = renderFaq(slug)
  for (const title of Object.values(expected).flat()) {
    assert.equal(html.includes(title), titles.includes(title), slug + ': ' + title)
  }
  assert.doesNotMatch(html, /不分組的舊問題|空字串的舊問題/)
}
assert.match(renderFaq(undefined), /舊課程問題/)
faq[2].metadata.section = '親子課程'
assert.doesNotMatch(renderFaq('preparation'), /行前問題/)
assert.match(renderFaq('familyski'), /行前問題/)
console.log('FAQ routes, legacy sections, tag fallback, and category moves render correctly')
