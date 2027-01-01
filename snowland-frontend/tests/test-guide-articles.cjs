const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),React=req('react'),ts=req('typescript'),{renderToStaticMarkup}=req('react-dom/server')
const compile=file=>ts.transpileModule(fs.readFileSync(path.join(root,file),'utf8'),{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,esModuleInterop:true}}).outputText
const ctx=vm.createContext({exports:{},URL,require:name=>name==='react'?React:{}})
vm.runInContext(compile('src/hooks/useSiteContent.js'),ctx)
const guideBlocksCtx=vm.createContext({exports:{},URL})
vm.runInContext(compile('src/utils/guideArticleBlocks.ts'),guideBlocksCtx)
const {document, NodeFilter}=new (req('jsdom').JSDOM)().window
const articleHtmlCtx=vm.createContext({exports:{},document,NodeFilter,require:()=>guideBlocksCtx.exports})
vm.runInContext(compile('src/utils/guideArticleHtml.js'),articleHtmlCtx)
const guideViewCtx=vm.createContext({exports:{},React,require:name=>{
 if(name==='react')return React
 if(name.includes('guideArticleBlocks.css'))return {}
 if(name.includes('guideArticleBlocks'))return guideBlocksCtx.exports
 throw Error(name)
}})
vm.runInContext(compile('src/components/site/GuideArticleBlocks.tsx'),guideViewCtx)
const map=ctx.exports.siteContentToArticle
const row={id:501,location_key:'guides.articles',title:'QA新文章',summary:'QA摘要',image_url:'/vite.svg',link_url:'',metadata:{category:'親子滑雪',date:'2026-10-18',article_mode:'internal',blocks:[{type:'paragraph',text:'QA完整內文'}]}}
assert.equal(map(row).url,'/guides/articles/501','新增文章必須能點進完整內頁，不是空白連結')
assert.equal(map({...row,metadata:{...row.metadata,article_mode:'external'},link_url:'https://example.test/original'}).url,'https://example.test/original')
assert.equal(ctx.exports.guideArticleTarget({...row,metadata:{category:'裝備與技巧'},link_url:'https://land110602.com/packing-checklist/'}),'/guides/packing-checklist')
assert.equal(ctx.exports.guideArticleTarget({...row,metadata:{},link_url:'javascript:alert(1)'}),'')
assert.equal(ctx.exports.guideArticleTarget({...row,metadata:{},link_url:'https://land110602.com/%e6%9e%97%e9%96%93%e9%9b%aa%e9%81%93/'}),'/guides/best-hokkaido-tree-runs')
assert.equal(ctx.exports.guideArticleTarget({...row,metadata:{},link_url:'__proto__'}),'')
function render(file,{items=[row],loading=false,error=null,articleId='501',category,query='',language='zh-Hant',props}={}){
 let stateIndex=0
 const react=file.includes('NewsPage')?{...React,useState:initial=>[stateIndex++===2?items:initial,()=>{}]}:React
 const context=vm.createContext({exports:{},React,require:name=>{
  if(name==='react')return react
  if(name.includes('contexts/SiteLocale'))return require('./helpers/site-locale-harness.cjs')(React,language)
  if(name==='react-router-dom')return{useParams:()=>({articleId,category}),useNavigate:()=>()=>{},useSearchParams:()=>[new URLSearchParams(query)]}
  if(name.includes('SiteHeader')||name.includes('SiteFooter')||name.includes('HokkaidoMap')||name.includes('ResortGrid'))return()=>null
  if(name.includes('SiteLink'))return{__esModule:true,SiteBasePathContext:React.createContext('/snowland'),default:({to,children,...props})=>React.createElement('a',{...props,href:to},children)}
  if(name.includes('useSiteContent'))return{...ctx.exports,useSiteContent:key=>({items:['guides.articles','guides.article-pages'].includes(key)?items:[],isLoading:loading,error,refetch(){}})}
  if(name.includes('/api/booking'))return{fetchSiteContent:()=>Promise.resolve([])}
  if(name.includes('guideArticleHtml'))return articleHtmlCtx.exports
  if(name.includes('components/site/GuideArticleBlocks'))return guideViewCtx.exports
  if(name.includes('utils/guideArticleBlocks'))return guideBlocksCtx.exports
  throw Error(name)
 }})
 vm.runInContext(compile(file),context)
 return renderToStaticMarkup(React.createElement(context.exports.default,props))
}
const list=render('src/pages/site/GuidesCollectionPage.jsx')
assert.ok(list.includes('href="/guides/articles/501"'));assert.ok(list.includes('親子滑雪'))
assert.ok(render('src/pages/site/GuidesCollectionPage.jsx',{query:'category='+encodeURIComponent('親子滑雪')}).includes('QA新文章'))
const detail=render('src/pages/site/GuideArticlePage.jsx')
assert.ok(detail.includes('QA完整內文'));assert.ok(detail.includes('QA新文章'));assert.ok(detail.includes('親子滑雪'));assert.ok(detail.includes('返回文章列表'))
assert.ok(!detail.includes('guide-article-toc'));
const legacyBlocks=[
 {type:'heading',text:'雪場',level:2}, {type:'paragraph',text:'body'},
 {type:'heading',text:'雪場',level:3}, {type:'heading',text:'交通',level:4,id:'舊錨點'},
 {type:'heading',text:'  '},
];
const legacyWithHeadings=render('src/pages/site/GuideArticlePage.jsx',{items:[{...row,metadata:{...row.metadata,blocks:legacyBlocks}}]});
const legacyDoc=new (req('jsdom').JSDOM)(legacyWithHeadings).window.document;
const legacyLinks=[...legacyDoc.querySelectorAll('#guide-article-toc a')];
assert.equal(legacyLinks.length,3);
assert.equal(new Set(legacyLinks.map(link=>link.hash)).size,3);
assert.ok(legacyLinks[1].classList.contains('pl-3'));
assert.ok(legacyLinks[2].classList.contains('pl-6'));
for(const [index, link] of legacyLinks.entries()){
 const target=legacyDoc.getElementById(decodeURIComponent(link.hash.slice(1)));
 assert.equal(target?.tagName,`H${index+2}`);
 assert.equal(target.textContent,link.textContent);
 assert.ok(target.classList.contains('scroll-mt-24'));
}
assert.equal(legacyDoc.getElementById('舊錨點').tagName,'H4');
const longHeading = 'https://forms.gle/' + 'A7'.repeat(60);
for (const [format, metadata] of [
 ['imported HTML', { article: { html: `<h2>${longHeading}</h2>` } }],
 ['formatted blocks', { guide_blocks: [{ id: 'long', type: 'heading', level: 2, runs: [{ text: longHeading }] }] }],
 ['legacy blocks', { blocks: [{ id: 'long', type: 'heading', level: 2, text: longHeading }] }],
]) {
 const markup = render('src/pages/site/GuideArticlePage.jsx', { items: [{ ...row, metadata: { article_mode: 'internal', ...metadata } }] });
 const doc = new (req('jsdom').JSDOM)(markup).window.document;
 const link = doc.querySelector('#guide-article-toc a');
 assert.equal(link.textContent, longHeading, format);
 assert.ok(link.closest('aside').parentElement.classList.contains('grid-cols-1'), `${format} must constrain the mobile grid track`);
 assert.ok(link.classList.contains('[overflow-wrap:anywhere]'), `${format} must wrap long unbroken contents links`);
}
console.log('PASS guide article mobile TOC wraps long headings for all three article formats');
const rich=render('src/pages/site/GuideArticlePage.jsx',{items:[{...row,metadata:{...row.metadata,blocks:[],article:{html:'<h2>原標題</h2><p>原完整正文</p><table><tr><td>原表格</td></tr></table><iframe src="https://www.youtube.com/embed/ouVZgVr3HJ4" title="影片" loading="lazy"></iframe><img src="/qa.jpg" loading="lazy">'}}}]})
assert.ok(rich.includes('<table tabindex="0">'));assert.ok(rich.includes('原完整正文'));assert.ok(rich.includes('youtube.com/embed/ouVZgVr3HJ4'));assert.ok(rich.includes('imported-guide'))
assert.ok(rich.includes('表格可左右滑動'))
assert.ok(rich.includes('title="影片" loading="eager"'),'動態正文影片不可因lazy維持空白')
assert.ok(rich.includes('<img src="/qa.jpg" loading="lazy">'),'不影響一般圖片延遲載入')
const legacyAndHtml=render('src/pages/site/GuideArticlePage.jsx',{items:[{...row,metadata:{...row.metadata,blocks:legacyBlocks,article:{
 html:'<h2 id="existing-anchor">原文</h2><form><h3>移除的章節</h3></form>',
}}}]});
const legacyAndHtmlDoc=new (req('jsdom').JSDOM)(legacyAndHtml).window.document;
assert.deepEqual([...legacyAndHtmlDoc.querySelectorAll('#guide-article-toc a')].map(link=>link.hash),['#existing-anchor']);
assert.ok(!legacyAndHtml.includes('移除的章節'));
const covered=render('src/pages/site/GuideArticlePage.jsx',{items:[{...row,metadata:{...row.metadata,article:{html:'<p>原文</p><img src="/vite.svg" alt="正文封面">'}}}]})
assert.equal((covered.match(/src="\/vite.svg"/g)||[]).length,1,'原文已有封面圖時不可再顯示重複首圖')
assert.ok(render('src/pages/site/GuideArticlePage.jsx',{loading:true,items:[]}).includes('文章載入中'))
assert.ok(render('src/pages/site/GuideArticlePage.jsx',{error:Error('qa'),items:[]}).includes('重新載入'))
assert.ok(render('src/pages/site/GuideArticlePage.jsx',{items:[]}).includes('文章不存在或已下架'))
assert.ok(render('src/pages/site/GuideArticlePage.jsx',{items:[{...row,metadata:{...row.metadata,blocks:[{type:'paragraph',text:'<script>unsafe</script>'}]}}]}).includes('&lt;script&gt;'))
assert.doesNotThrow(()=>render('src/pages/site/GuideArticlePage.jsx',{items:[{...row,metadata:{...row.metadata,blocks:[{type:'image',src:'/qa.svg',alt:{}}]}}]}),'舊資料的錯誤圖片說明不可造成空白頁')
const formatted = render('src/pages/site/GuideArticlePage.jsx', { items: [{ ...row, metadata: {
 ...row.metadata, cover_caption: '© 測試封面', guide_blocks: [
  { id: 'lead', type: 'paragraph', runs: [{ text: '課程', bold: true }, { text: '看介紹', href: '/guides' }] },
  { id: 'cost', type: 'table', rows: [[[ { text: '項目' } ], [ { text: '金額' } ]], [[ { text: '課程' } ], [ { text: '1,000' } ]]] },
  { id: 'tip', type: 'highlight', runs: [{ text: '請先預約' }] },
  { id: 'photo', type: 'image', src: '/photo.png', alt: '山景', caption: '© 測試攝影' },
 ],
} }] })
assert.match(formatted, /<strong>課程<\/strong><a href="\/guides">看介紹<\/a>/)
assert.match(formatted, /<div class="guide-blocks-table-scroll"[^>]+tabindex="0"><table><thead><tr><th scope="col">項目/)
assert.match(formatted, /<blockquote><p>請先預約<\/p><\/blockquote>/)
assert.match(formatted, /<figcaption>© 測試攝影<\/figcaption>/)
assert.match(formatted, /<figcaption>© 測試封面<\/figcaption>/)
assert.ok(!formatted.includes('guide-article-toc'), 'Formatted articles without headings have no contents panel')
const formattedHeadings = [
 {id:'shared',type:'heading',level:2,runs:[{text:'準備',bold:true},{text:' 雪具'}]},
 {id:'shared',type:'heading',level:3,runs:[{text:'準備 雪具'}]},
 {id:'details',type:'heading',level:4,runs:[{text:'填寫尺寸'}]},
 {id:'blank',type:'heading',level:3,runs:[{text:' '}]},
];
for (const article of [undefined,{html:'<h2 id="shared">保留原文</h2><form><h3>移除的標題</h3></form>'}]) {
 const markup=render('src/pages/site/GuideArticlePage.jsx',{items:[{...row,metadata:{...row.metadata,article,guide_blocks:formattedHeadings}}]});
 const doc=new (req('jsdom').JSDOM)(markup).window.document;
 const links=[...doc.querySelectorAll('#guide-article-toc a')];
 const labels=article?['保留原文','準備 雪具','準備 雪具','填寫尺寸']:['準備 雪具','準備 雪具','填寫尺寸'];
 assert.deepEqual(links.map(link=>link.textContent),labels);
 assert.equal(new Set(links.map(link=>link.hash)).size,links.length);
 assert.equal(links[0].hash,'#shared');
 const levels=article?['H2','H2','H3','H4']:['H2','H3','H4'];
 for (const [index,link] of links.entries()) {
  const target=doc.getElementById(decodeURIComponent(link.hash.slice(1)));
  assert.equal(target?.tagName,levels[index]);
  assert.equal(target.textContent,link.textContent);
 }
 assert.ok(doc.querySelector('.guide-blocks h2 strong'));
 assert.ok(!markup.includes('移除的標題'));
}
assert.ok(!detail.includes('class="guide-blocks"'), '舊區塊記事保留舊樣式')
assert.ok(!rich.includes('class="guide-blocks"'), '原始 HTML 記事保留舊樣式')
for (const marker of ['<!-- editorial note -->', '<!-- editorial note --!>', '<![CDATA[editorial note]]>']) {
 const legacy = {...row, metadata:{...row.metadata,article:{title:'原標題',html:`<h2>原文</h2>${marker}<p>後續段落</p>`}}}
 const outputs = [render('src/pages/site/GuideArticlePage.jsx',{items:[legacy]}),
  render('src/admin/components/GuideArticleDraftPreview.tsx',{props:{form:legacy}}),
  render('src/pages/site/PackingChecklistPage.jsx',{items:[{...legacy,external_id:'packing-checklist'}]}),
  render('src/pages/site/BestHokkaidoTreeRunsPage.jsx',{items:[{...legacy,external_id:'best-hokkaido-tree-runs'}]})]
 for (const markup of outputs) {
  assert.ok(!markup.includes('editorial note'))
  assert.ok(markup.includes('原文')&&markup.includes('後續段落'))
 }
}
function checkLegacyGuideTocUsesCleanDom() {
 const legacyHtml = '<p title="文字 <h2>這不是標題</h2>">段落</p>'
   + '<h2>裝備清單</h2><h3 class="old" id="existing-anchor">準備 <strong>裝備</strong></h3>'
   + '<h4>3. 出發</h4><h2>裝備清單</h2>'
 for (const [file, slug] of [
  ['PackingChecklistPage.jsx', 'packing-checklist'],
  ['BestHokkaidoTreeRunsPage.jsx', 'best-hokkaido-tree-runs'],
 ]) {
  const template = document.createElement('template')
  template.innerHTML = render('src/pages/site/' + file, { items: [{
   ...row, external_id: slug, metadata: { article: { title: '原文', html: legacyHtml } },
  }] })
  const root = template.content
  const paragraph = root.querySelector('p[title]')
  assert.equal(paragraph.getAttribute('title'), '文字 <h2>這不是標題</h2>')
  assert.equal(paragraph.attributes.length, 1)
  const headings = [...root.querySelectorAll('.article-content :is(h2, h3, h4)')]
  const links = [...root.querySelectorAll('aside a[href^="#"]')]
  assert.equal(headings.length, 4)
  assert.equal(links.length, headings.length)
  assert.deepEqual(links.map(link => link.textContent), ['1 裝備清單', '1.1 準備 裝備', '3. 出發', '2 裝備清單'])
  assert.equal(headings[0].id, 'section-裝備清單')
  assert.equal(headings[1].id, 'existing-anchor')
  assert.equal(headings[1].querySelector('strong').textContent, '裝備')
  assert.equal(new Set(headings.map(heading => heading.id)).size, headings.length)
  for (const [index, link] of links.entries()) {
   assert.equal(root.getElementById(link.getAttribute('href').slice(1)), headings[index])
  }
 }
}
checkLegacyGuideTocUsesCleanDom()
console.log('PASS checkLegacyGuideTocUsesCleanDom: stable anchors and untouched heading-like attribute text on both routes')
for(const language of ['en','ja']){
 const html=render('src/pages/site/GuideArticlePage.jsx',{language,items:[{...row,metadata:{...row.metadata,category:'裝備與技巧',article:{html:'<h2>QA原始章節</h2><p>QA原始內文</p><table><tr><td>QA表格</td></tr></table>'}}}]})
 assert.ok(html.includes(language==='en'?'Article contents':'記事の目次'))
 assert.ok(html.includes(language==='en'?'Back to articles':'記事一覧へ戻る'))
 assert.ok(html.includes(language==='en'?'Scroll tables sideways':'表を左右にスクロール'))
 assert.ok(html.includes('QA原始章節')&&html.includes('QA原始內文')&&html.includes('QA表格'))
 assert.ok(render('src/pages/site/GuideArticlePage.jsx',{language,items:[]}).includes(language==='en'?'unavailable or has been unpublished':'公開が終了しています'))
 for(const [file,slug] of [['PackingChecklistPage.jsx','packing-checklist'],['BestHokkaidoTreeRunsPage.jsx','best-hokkaido-tree-runs']]){
  const markup=render('src/pages/site/'+file,{language,items:[{...row,external_id:slug,metadata:{article:{title:'QA原始文章',date:'2026-10-19',html:'<h2>QA原始章節</h2><p>QA原始內容</p>'}}}]})
  assert.ok(markup.includes(language==='en'?'Collapse contents':'目次を閉じる'))
  assert.ok(markup.includes('min-h-11 min-w-11'),'Legacy TOC toggles need44px touch targets')
  assert.ok(markup.includes('QA原始章節')&&markup.includes('QA原始內容'))
 }
}
assert.ok(render('src/pages/site/NewsPage.jsx').includes('href="/guides/articles/501"'),'新文章在最新消息也要連到同一篇，不能是#')
assert.ok(render('src/pages/site/SkiResortsPage.jsx',{items:[{...row,metadata:{...row.metadata,category:'北海道滑雪場'}}]}).includes('href="/guides/articles/501"'),'雪場延伸閱讀不能漏掉客戶路徑')
console.log('PASS guide articles: internal/external/legacy targets, custom categories, real list/detail, escaped body and loading/error/hidden states')
const fieldCtx=vm.createContext({React,exports:{}})
vm.runInContext(compile('src/admin/components/GuideArticleFields.tsx'),fieldCtx)
let metadata={category:'原分類',date:'2024.10.01',keep:'legacy'},changed
let fields=fieldCtx.exports.default({metadata,mode:'internal',categories:['裝備與技巧','原分類'],onChange:value=>changed=value})
function find(node,test){if(!node||typeof node!=='object')return null;if(test(node))return node;for(const child of React.Children.toArray(node.props?.children)){const found=find(child,test);if(found)return found}return null}
assert.equal(find(fields,n=>n.type==='input'&&n.props.type==='date').props.value,'2024-10-01')
find(fields,n=>n.type==='input'&&n.props.list).props.onChange({target:{value:'新分類'}})
assert.equal(changed.category,'新分類');assert.equal(changed.keep,'legacy');assert.equal(changed.date,'2024.10.01')
find(fields,n=>n.type==='input'&&n.props.type==='date').props.onChange({target:{value:'2026-10-18'}})
assert.equal(changed.date,'2026-10-18');assert.equal(changed.category,'原分類')
find(fields,n=>n.type==='select').props.onChange({target:{value:'external'}})
assert.equal(changed.article_mode,'external');assert.equal(changed.keep,'legacy')
console.log('PASS actual guide editor: custom/existing category, native date conversion/update, mode switch and retained metadata')
