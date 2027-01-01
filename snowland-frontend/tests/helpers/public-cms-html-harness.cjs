const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')
const { JSDOM } = require('jsdom')

const { document, NodeFilter } = new JSDOM().window
const root = path.resolve(__dirname, '../../src')
function load(file, requireModule) {
  const code = fs.readFileSync(path.join(root, file), 'utf8')
  const context = { exports: {}, document, NodeFilter, URL, require: requireModule }
  vm.runInNewContext(ts.transpileModule(code, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
  } }).outputText, context)
  return context.exports
}

const utility = load('utils/guideArticleBlocks.ts')
const guideArticleHtml = load('utils/guideArticleHtml.js', () => utility)

const fixture = [
  '<p class="example" style="text-align:center">QA 正常段落 <a href="/snowland/guides">站內連結</a></p>',
  '<table><caption>QA 費用表</caption><tbody><tr><td>QA 表格資料</td></tr></tbody></table>',
  '<img src="/favicon.png" alt="QA 正常圖片">',
  '<p data-editor-only="placeholder">編輯器欄位示意</p>',
  '<a href="tel:+1000000">電話連結示意</a>',
  '<img src="/favicon.png" alt="QA 空事件屬性" onerror="">',
  '<iframe src="about:blank" title="空白框架"></iframe>',
  '<script type="text/plain">QA 純文字資料區</script>',
  '<svg><title>QA 不支援的向量圖</title></svg>',
  '<span style="background-image:url(/favicon.png)">樣式示意</span>',
  '<!-- QA 編輯備註 -->',
].join('')

function assertPublicCmsHtml(markup, selector) {
  const template = document.createElement('template')
  template.innerHTML = markup
  const content = template.content.querySelector(selector)
  assert.ok(content, selector)
  assert.doesNotMatch(content.innerHTML, /QA 編輯備註/, 'remove editorial comments')
  assert.equal(content.querySelector('[data-editor-only]'), null, 'remove editor-only data')
  assert.equal(content.querySelector('[onerror]'), null, 'remove empty event attributes')
  assert.equal(content.querySelector('a[href^="tel:"]'), null, 'remove a scheme outside the shared allowlist')
  assert.equal(content.querySelector('iframe'), null, 'remove an unapproved blank embed')
  assert.equal(content.querySelector('script'), null, 'remove the inert data element')
  assert.equal(content.querySelector('svg'), null, 'remove unsupported elements')
  assert.equal(content.querySelector('[style*="background-image"]'), null, 'remove CSS URL values')
  assert.equal(content.querySelector('p.example').getAttribute('style'), 'text-align:center')
  assert.equal(content.querySelector('td').textContent, 'QA 表格資料')
  assert.equal(content.querySelector('img').getAttribute('src'), '/favicon.png')
  assert.equal(content.querySelector('img').alt, 'QA 正常圖片')
  assert.equal(content.querySelector('a').getAttribute('href'), '/snowland/guides')
}

module.exports = { guideArticleHtml, fixture, assertPublicCmsHtml, document, utility }
