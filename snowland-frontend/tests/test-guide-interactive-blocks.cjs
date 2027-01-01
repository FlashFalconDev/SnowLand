const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')
const React = require('react')
const { createRoot } = require('react-dom/client')
const { JSDOM } = require('jsdom')
const siteLocale = require('./helpers/site-locale-harness.cjs')(React)

const exportsObject = {}
const source = fs.readFileSync(path.join(__dirname, '../src/utils/guideArticleBlocks.ts'), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } })
vm.runInNewContext(outputText, { exports: exportsObject, URL })
const { serializeGuideBlocks, storedGuideBlocks, guideBlocksText } = exportsObject
const clean = value => JSON.parse(JSON.stringify(value))

const blocks = [
  { id: 'faq', type: 'faq', items: [
    { question: 'What do I need?', answer: [{ text: 'Book first', bold: true, href: '/guides' }] },
    { question: 'Where?', answer: [{ text: 'At the resort.' }] },
  ] },
  { id: 'code', type: 'coupon', code: 'QA-WINTER-27', description: 'Use at checkout.' },
  { id: 'old', type: 'paragraph', runs: [{ text: 'Existing paragraph' }] },
]
const stored = serializeGuideBlocks(blocks)
assert.deepEqual(clean(storedGuideBlocks(stored)), blocks)
assert.deepEqual(clean(stored.guide_blocks.map(block => block.type)), ['paragraph', 'paragraph', 'paragraph'])
assert.equal(guideBlocksText(stored.guide_blocks), 'What do I need?\nBook first\n\nWhere?\nAt the resort.\n\nQA-WINTER-27\nUse at checkout.\n\nExisting paragraph')
assert.equal(guideBlocksText(blocks), guideBlocksText(stored.guide_blocks))
assert.deepEqual(clean(storedGuideBlocks({ guide_blocks: stored.guide_blocks })), clean(stored.guide_blocks))
assert.deepEqual(clean(storedGuideBlocks({ ...stored, guide_interactive_blocks: { faq: { type: 'faq', answer_lengths: [100] } } })), clean(stored.guide_blocks))
assert.deepEqual(clean(serializeGuideBlocks([blocks[2]])), { guide_blocks: [blocks[2]] })
console.log('Guide FAQ and coupon storage, text fallback, and malformed-layout recovery passed')

async function testInteractions() {
  const { window } = new JSDOM('<div id="root"></div>', { url: 'https://example.test' })
  global.window = window
  global.document = window.document
  global.IS_REACT_ACT_ENVIRONMENT = true
  const clipboard = []
  const navigator = { clipboard: { writeText: async text => { clipboard.push(text) } } }
  let locale = 'zh-Hant'
  const compile = (file, load) => {
    const context = { exports: {}, React, navigator, require: load }
    const sourceText = fs.readFileSync(path.join(__dirname, '../src/components/site', file), 'utf8')
    vm.runInNewContext(ts.transpileModule(sourceText, {
      compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
    }).outputText, context)
    return context.exports
  }
  const interactive = compile('guideArticleBlocksInteractive.tsx', name => {
    if (name.includes('SiteLocale')) return { useSiteLocale: () => ({ t: text => siteLocale.translateSiteText(locale, text) }) }
    return name.endsWith('.css') ? {} : require(name)
  })
  const view = compile('GuideArticleBlocks.tsx', name => {
    if (name.endsWith('.css')) return {}
    if (name.includes('BlocksInteractive')) return interactive
    if (name.includes('utils/guideArticleBlocks')) return exportsObject
    return require(name)
  }).default
  const page = document.getElementById('root')
  const root = createRoot(page)
  const click = element => React.act(async () => element.click())
  const render = content => React.act(async () => root.render(React.createElement(view, { blocks: content })))
  const restored = storedGuideBlocks(stored)
  await render(restored)
  const [first, second, copy] = page.querySelectorAll('button')
  const firstAnswer = document.getElementById(first.getAttribute('aria-controls'))
  assert.equal(first.getAttribute('aria-expanded'), 'false')
  assert.equal(firstAnswer.hidden, true)
  await click(first)
  assert.equal(first.getAttribute('aria-expanded'), 'true')
  assert.equal(firstAnswer.hidden, false)
  assert.equal(firstAnswer.querySelector('strong').textContent, 'Book first')
  assert.equal(firstAnswer.querySelector('a').getAttribute('href'), '/guides')
  await click(second)
  assert.equal(firstAnswer.hidden, true)
  assert.equal(second.getAttribute('aria-expanded'), 'true')
  await click(second)
  assert.equal(second.getAttribute('aria-expanded'), 'false')

  const status = page.querySelector('[role=status]')
  assert.equal(copy.textContent, '複製優惠碼')
  await click(copy)
  assert.deepEqual(clipboard, ['QA-WINTER-27'])
  assert.equal(status.textContent, '優惠碼已複製')
  navigator.clipboard.writeText = async () => { throw Error('Clipboard permission denied') }
  locale = 'en'
  await render(restored)
  assert.equal(copy.textContent, 'Copy discount code')
  await click(copy)
  assert.equal(status.textContent, 'Select and copy the discount code manually.')
  assert.equal(page.querySelector('code').textContent, 'QA-WINTER-27')
  locale = 'ja'
  await render(restored)
  assert.equal(copy.textContent, 'クーポンコードをコピー')
  assert.equal(status.textContent, 'クーポンコードを選択して手動でコピーしてください。')

  const unsafe = clean(restored)
  unsafe[0].items[0].answer = [{ text: '<b>literal text</b>', href: 'data:text/plain,unsafe' }]
  await render(unsafe)
  await click(first)
  assert.equal(firstAnswer.textContent, '<b>literal text</b>')
  assert.equal(firstAnswer.querySelector('a, b'), null)
  await React.act(async () => root.unmount())
  window.close()
  console.log('Guide FAQ accordion, inline formatting, safe rendering, and localized clipboard feedback passed')
}

testInteractions().catch(error => { console.error(error); process.exitCode = 1 })
