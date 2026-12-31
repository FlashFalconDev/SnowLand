const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),Module=require('node:module')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),ts=req('typescript')
const compile=file=>ts.transpileModule(fs.readFileSync(path.join(root,file),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,esModuleInterop:true}}).outputText
const {document, NodeFilter}=new (req('jsdom').JSDOM)().window
const blockContext=vm.createContext({exports:{},URL})
vm.runInContext(compile('src/utils/guideArticleBlocks.ts'),blockContext)
const context=vm.createContext({exports:{},document,NodeFilter,require:()=>blockContext.exports})
vm.runInContext(compile('src/utils/guideArticleHtml.js'),context)
const prepare=context.exports.prepareGuideArticleHtml
const original='<div id="guide-section-1"></div><h2 class="old">第一節 <strong>粗體</strong></h2><h3 id="old-section">第二節 &amp; 內容</h3><h4 id="old-section">重複ID</h4><h2><img src="/qa.svg"></h2>'
const result=prepare(original)
assert.equal(result.toc.length,3)
assert.equal(result.toc[0].id,'guide-section-2');assert.equal(result.toc[0].label,'第一節 粗體')
assert.equal(result.toc[1].id,'old-section');assert.equal(result.toc[1].label,'第二節 & 內容')
assert.notEqual(result.toc[2].id,'old-section');assert.equal(result.toc[2].level,4)
assert.ok(result.html.includes('<strong>粗體</strong>'));assert.ok(result.html.includes('class="old"'))
const attributes=prepare('<h2 title=\'文字 id="not-an-id"\'>標題</h2><h3 id="snow&amp;ice">雪與冰</h3>')
assert.notEqual(attributes.toc[0].id,'not-an-id','title中的id字樣不是屬性')
assert.equal(attributes.toc[1].id,'snow&ice','目錄錨點必須使用瀏覽器解碼後的ID')
const attributeTemplate=document.createElement('template')
attributeTemplate.innerHTML=attributes.html
assert.equal(attributeTemplate.content.querySelector('h2').getAttribute('title'),'文字 id="not-an-id"')
assert.doesNotThrow(()=>encodeURIComponent(prepare('<h2 id="&#xD800;">安全錨點</h2>').toc[0].id))
console.log('PASS original article TOC: preserved markup and anchors, duplicate IDs, entity labels and quoted attributes')

for (const marker of ['<!-- editorial note -->', '<!-- editorial note --!>', '<![CDATA[editorial note]]>']) {
  const original = `<p>原文</p>${marker}<p>後續段落</p>`
  for (const options of [{}, { sandboxVideo: true }, { legacyToc: true }]) {
    const { html } = prepare(original, options)
    assert.ok(!html.includes('editorial note'), '註解及宣告不可傳入顯示用 HTML')
    assert.ok(html.includes('<p>原文</p>') && html.includes('<p>後續段落</p>'))
  }
}
console.log('PASS original article display: three inert comment and declaration forms removed')

for (const options of [{}, { legacyToc: true }]) {
  const {html, toc} = prepare('<h2 id="existing">保留章節</h2><form><h3>移除的章節</h3></form><h4>保留小節</h4>', options)
  assert.deepEqual(Array.from(toc, section => section.label), ['保留章節', '保留小節'])
  assert.deepEqual(Array.from(toc, section => section.level), [2, 4])
  assert.equal(toc[0].id, 'existing')
  assert.ok(!html.includes('移除的章節'))
}

const blocks = [
  {type:'heading',text:'雪場',level:2},
  {type:'paragraph',text:'body'},
  {type:'heading',text:'雪場',level:3,id:'guide-section-1'},
  {type:'heading',text:'交通',level:4,id:'guide-section-1'},
  {type:'heading',text:'  '},
  null,
  {type:'heading',text:'住宿',id:'舊錨點'},
  {type:'heading',text:'其他',id:'guide-article-toc'},
];
const before = JSON.stringify(blocks);
const blockToc = context.exports.prepareGuideArticleBlocks(blocks);
assert.deepEqual(Array.from(blockToc, section => section.id), ['guide-section-2', 'guide-section-1', 'guide-section-3', '舊錨點', 'guide-section-4']);
assert.deepEqual(Array.from(blockToc, section => section.level), [2, 3, 4, 2, 2]);
assert.deepEqual(Array.from(blockToc, section => section.index), [0, 2, 3, 6, 7]);
assert.equal(JSON.stringify(blockToc), JSON.stringify(context.exports.prepareGuideArticleBlocks(blocks)));
assert.equal(JSON.stringify(blocks), before);
assert.equal(context.exports.prepareGuideArticleBlocks([{type:'paragraph',text:'body'}]).length, 0);
const malformedBlockId = context.exports.prepareGuideArticleBlocks([{type:'heading',text:'標題',id:'\uD800'}])[0].id;
assert.doesNotThrow(() => encodeURIComponent(malformedBlockId));
console.log('PASS article TOC: only cleaned HTML headings and distinct stable legacy block anchors')

const requests=[]
const hookContext=vm.createContext({exports:{},URL,require:name=>name==='react'?{useState:initial=>[typeof initial==='function'?initial():initial,()=>{}],useEffect:effect=>effect()}:name.includes('SiteLocale')?{useSiteLocale:()=>({locale:'zh-Hant'})}:{fetchSiteContent:params=>{requests.push(params);return Promise.resolve([])}}})
vm.runInContext(compile('src/hooks/useSiteContent.js'),hookContext)
hookContext.exports.useSiteContent('guides.articles')
assert.equal(requests.at(-1).view,'cards')
hookContext.exports.useSiteContent('guides.articles',{contentId:'501',limit:1})
assert.equal(requests.at(-1).content_id,'501');assert.equal(requests.at(-1).view,undefined)
hookContext.exports.useSiteContent('offers.earlybird')
assert.equal(requests.at(-1).view,undefined)
console.log('PASS actual content hook: guide list requests cards, detail requests full, other pages remain unchanged')
