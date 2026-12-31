const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const vm = require('node:vm')

const root = path.resolve(__dirname, '..')
const load = Module.createRequire(path.join(root, 'package.json'))
const ts = load('typescript')
const { JSDOM } = load('jsdom')
const document = new JSDOM().window.document
const context = vm.createContext({ exports: {}, document, URL })
vm.runInContext(ts.transpileModule(readFileSync(path.join(root, 'src/utils/guideArticleBlocks.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText, context)
const { parseGuidePaste, guideBlocksText, readGuideBlocks, safeGuideUrl } = context.exports
const plain = value => JSON.parse(JSON.stringify(value))

const docs = parseGuidePaste(`<b id="docs-internal-guid" style="font-weight:normal">
  <h2 style="color:red"><span>小標</span></h2>
  <p><span style="font-weight:700; color:red">粗體</span> <a href="/guides">安全連結</a><a href="jav&#x61;script:alert(1)">危險連結</a></p>
  <ul><li>外層<ol><li>內層</li></ol></li></ul>
</b>`, '')
assert.equal(docs.unsafeLinks, true)
assert.deepEqual(plain(docs.blocks.map(block => block.type)), ['heading', 'paragraph', 'list'])
assert.deepEqual(plain(docs.blocks[1].runs), [{ text: '粗體', bold: true }, { text: ' ' }, { text: '安全連結', href: '/guides' }, { text: '危險連結' }])
assert.deepEqual(plain(docs.blocks[2].entries[0].lists), [{ ordered: true, entries: [{ runs: [{ text: '內層' }] }] }])
assert.ok(!JSON.stringify(docs.blocks).includes('color:red'))

const word = parseGuidePaste(`<!--StartFragment--><h1 class="MsoNormal">標題</h1>
  <p class="MsoNormal" style="mso-margin-top-alt:auto"><b>Word 粗體</b><o:p>&nbsp;</o:p></p>
  <table><tr><td rowspan="2" style="background:red">合併儲存格</td><td>費用</td></tr><tr><td><strong>1,000</strong></td></tr></table>
  <script>不應出現</script><iframe src="https://example.test"></iframe><!--EndFragment-->`, '')
assert.equal(word.blocks[0].level, 2)
assert.deepEqual(plain(word.blocks[2].rows), [[[ { text: '合併儲存格' } ], [ { text: '費用' } ]], [[], [ { text: '1,000', bold: true } ]]])
assert.ok(!guideBlocksText(word.blocks).includes('不應出現'))
const titledTable = parseGuidePaste('<table><caption>價目表</caption><tr><td><p>第一段</p>\n  <p>第二段</p></td></tr></table>', '')
assert.deepEqual(plain(titledTable.blocks.map(block => block.type)), ['paragraph', 'table'])
assert.equal(titledTable.blocks[0].runs[0].text, '價目表')
assert.equal(titledTable.blocks[1].rows[0][0][0].text, '第一段\n第二段')
const wordList = parseGuidePaste(`<p class="MsoHeading2">裝備</p>
<p style="mso-list:l0 level1 lfo1"><span style="mso-list:Ignore">1. </span>外層</p>
<p style="mso-list:l0 level2 lfo1"><span style="mso-list:Ignore">• </span>內層</p>
<p style="mso-list:l0 level1 lfo1"><span style="mso-list:Ignore">2. </span>第二項</p>`, '')
assert.equal(wordList.blocks[0].level, 3)
assert.equal(wordList.blocks[1].entries.length, 2)
assert.deepEqual(plain(wordList.blocks[1].entries[0].lists), [{ ordered: false, entries: [{ runs: [{ text: '內層' }] }] }])

const wordpress = parseGuidePaste(`<div class="entry-content"><h3>雪場</h3><p><strong>原站</strong><em style="font-size:30px">說明</em></p>
  <blockquote><p>注意</p></blockquote><figure><img src="https://outside.example/image" onerror="alert(1)"></figure></div>`, '')
assert.deepEqual(plain(wordpress.blocks.map(block => block.type)), ['heading', 'paragraph', 'highlight'])
assert.ok(!JSON.stringify(wordpress.blocks).includes('outside.example'))
assert.equal(wordpress.discardedImages, true)

const sheet = parseGuidePaste('<google-sheets-html-origin><table><tbody><tr><td>品項</td><td>價格</td></tr><tr><td>課程</td><td>0</td></tr></tbody></table></google-sheets-html-origin>', '品項\t價格\n課程\t0')
assert.deepEqual(plain(sheet.blocks.map(block => block.type)), ['table'])
assert.equal(sheet.blocks[0].rows[1][1][0].text, '0')
const excel = parseGuidePaste('', '品項\t價格\t備註\r\n"一\r\n二"\t"1,000"\t"寫了""備註"""\r\n三\t0\t\r\n')
assert.deepEqual(plain(excel.blocks[0].rows), [
  [[{ text: '品項' }], [{ text: '價格' }], [{ text: '備註' }]],
  [[{ text: '一\n二' }], [{ text: '1,000' }], [{ text: '寫了"備註"' }]],
  [[{ text: '三' }], [{ text: '0' }], []],
])
assert.throws(() => parseGuidePaste('', Array(26).fill('欄').join('\t')), /25 欄/)
assert.throws(() => parseGuidePaste('', Array(101).fill('一\t二').join('\n')), /100 列/)
assert.ok(safeGuideUrl('mailto:hello@example.test', true))
for (const url of ['javascript:alert(1)', '//outside.example', '/\\outside.example', 'https://bad\thost']) assert.ok(!safeGuideUrl(url, true))

const legacy = { blocks: [{ type: 'paragraph', text: '<b>純文字</b>' }, { type: 'image', src: '/photo.png', alt: '舊圖說' }] }
assert.equal(readGuideBlocks(legacy)[0].runs[0].text, '<b>純文字</b>')
assert.equal(readGuideBlocks(legacy)[1].caption, '舊圖說')
assert.deepEqual(Object.keys(legacy), ['blocks'])
assert.equal(readGuideBlocks({ ...legacy, article: { html: '<p>原版全文</p>' } }).length, 0)
console.log('PASS guide article paste: Word, Docs, WordPress, Sheets, Excel, safe links, and legacy blocks')
