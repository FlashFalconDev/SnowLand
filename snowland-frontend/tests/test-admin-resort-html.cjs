const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const test = require('node:test')
const React = require('react')
const { createRoot } = require('react-dom/client')
const { JSDOM } = require('jsdom')
const ts = require('typescript')

const { window } = new JSDOM('<div id="root"></div>', { url: 'https://example.test/snowland/console/cms/course' })
global.window = window
global.document = window.document
global.IS_REACT_ACT_ENVIRONMENT = true
const rootDirectory = path.resolve(__dirname, '../src')

function load(file, resolve, expose = '') {
  const source = fs.readFileSync(path.join(rootDirectory, file), 'utf8') + expose
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.React, esModuleInterop: true,
  } })
  const context = { exports: {}, React, URL, window, document, NodeFilter: window.NodeFilter, require: resolve }
  vm.runInNewContext(outputText, context, { filename: file })
  return context.exports
}

const guideBlocks = load('utils/guideArticleBlocks.ts')
const guideHtml = load('utils/guideArticleHtml.js', () => guideBlocks)
const { ContentDrawer } = load('admin/pages/cms/SiteContentPage.tsx', name => {
  if (name === 'react' || name === 'lucide-react') return require(name)
  if (name === '@tanstack/react-query') return { useQuery: () => ({}) }
  if (name.includes('guideArticleBlocks')) return guideBlocks
  if (name.includes('guideArticleHtml')) return guideHtml
  if (name.includes('useSiteContent')) return { GUIDE_CATEGORIES: [], guideArticleMode: () => 'internal' }
  if (name.includes('utils/tenant')) return { currentClientCode: () => 'snowland' }
  return {}
}, '\nexport { ContentDrawer }')

const safeHtml = '<p style="text-align:center"><strong>示範雪場</strong> <a href="/snowland/course">查看課程</a></p>'
  + '<table><thead><tr><th scope="col">費用</th></tr></thead><tbody><tr><td>800</td></tr></tbody></table>'
  + '<img src="/favicon.png" alt="示意圖">'
const cases = [
  { html: '<p data-editor-only="placeholder">欄位示意</p>', selector: '[data-editor-only]' },
  { html: '<a href="tel:+1000000">電話連結示意</a>', selector: 'a[href^="tel:"]' },
  { html: '<img src="/favicon.png" onerror="" alt="空事件屬性">', selector: '[onerror]' },
  { html: '<iframe src="about:blank" title="空白框架"></iframe>', selector: 'iframe' },
  { html: '<script type="text/plain">純文字資料區</script>', selector: 'script' },
  { html: '<svg><title>不支援的向量圖</title></svg>', selector: 'svg' },
  { html: '<span style="background-image:url(/favicon.png)">樣式示意</span>', selector: '[style*="background-image"]' },
  { html: '<!-- QA editorial note -->', comment: 'QA editorial note' },
]
const originalHtml = safeHtml + cases.map(entry => entry.html).join('')

async function withDrawer(html, run) {
  const host = document.querySelector('#root')
  const root = createRoot(host)
  const location = { key: 'course.resort-pages', label: '雪場介紹分頁', type: 'page' }
  const item = { id: 261, title: '雪場', location_key: location.key, content_type: 'page', external_id: 'kamui',
    start_at: null, end_at: null, status: 'active', metadata: { resort: { tabs: [{ slug: 'rental', title: '租借雪具', html }] } } }
  const submitted = []
  try {
    await React.act(async () => root.render(React.createElement(ContentDrawer, {
      group: 'course', groups: [{ id: 'course', label: '課程', locations: [location] }],
      item, galleryItems: [], resortOptions: [{ value: 'kamui', label: '神居' }],
      onSubmit: value => submitted.push(value), isSaving: false,
    })))
    const editor = host.querySelector('[contenteditable][aria-label="租借雪具內容"]')
    const preview = host.querySelector('article [class*="max-h-72"]')
    assert.ok(editor && preview)
    const save = () => React.act(async () => host.querySelector('form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true })))
    await run({ editor, preview, save, submitted })
  } finally {
    await React.act(async () => root.unmount())
  }
}

for (const surface of ['editor', 'preview']) {
  test(`resort ${surface} removes disallowed markup and keeps the formatted content`, async () => {
    await withDrawer(originalHtml, async ({ [surface]: element }) => {
      const retained = cases.filter(({ selector, comment }) => selector ? element.querySelector(selector) : element.innerHTML.includes(comment))
      assert.deepEqual(retained.map(({ selector, comment }) => selector || comment), [])
      assert.equal(element.querySelector('strong').textContent, '示範雪場')
      assert.equal(element.querySelector('p').style.textAlign, 'center')
      assert.equal(element.querySelector('a').getAttribute('href'), '/snowland/course')
      assert.equal(element.querySelector('img').alt, '示意圖')
      assert.equal(element.querySelector('td').textContent, '800')
    })
  })
}

test('opening and saving a resort tab keeps its original HTML byte for byte', async () => {
  await withDrawer(originalHtml, async ({ editor, save, submitted }) => {
    editor.focus()
    editor.blur()
    await save()
    assert.equal(submitted.length, 1)
    assert.equal(submitted[0].metadata.resort.tabs[0].html, originalHtml)
  })
})
