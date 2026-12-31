const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm'),crypto=require('node:crypto')
const root=path.resolve(__dirname,'../..'),front=path.join(root,'snowland-frontend'),req=Module.createRequire(path.join(front,'package.json')),React=req('react'),ts=req('typescript')
const original=JSON.parse(fs.readFileSync(path.join(root,'snowland/Client/fixtures/site_content_defaults.json'),'utf8')).find(r=>r.location_key==='about.join-us').metadata.page
const imageCtx=vm.createContext({exports:{},require:()=>React})
const compilerOptions={jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,esModuleInterop:true}
vm.runInContext(ts.transpileModule(fs.readFileSync(path.join(front,'src/components/site/SiteImage.jsx'),'utf8'),{compilerOptions}).outputText,imageCtx)
function render(source,page,recruitmentEnabled=false,locale='zh-Hant'){
 const motion=tag=>({initial,animate,variants,transition,whileInView,viewport,...props})=>React.createElement(tag,props)
 const ctx=vm.createContext({exports:{},require:name=>name==='react'?React:name.includes('contexts/SiteLocale')?require('./helpers/site-locale-harness.cjs')(React,locale):name==='framer-motion'?{motion:new Proxy({},{get:(_t,tag)=>motion(tag)}),useReducedMotion:()=>true,useScroll:()=>({}),useTransform(){}}:name.includes('useSiteContent')?{}:name.endsWith('SiteImage')?imageCtx.exports:name.endsWith('SiteLink')?{__esModule:true,default:({to,...props})=>React.createElement('a',{...props,href:to})}:{__esModule:true,default:()=>null}})
 vm.runInContext(ts.transpileModule(source,{compilerOptions}).outputText+'\nexports.Layout=LegacyContentLayout;',ctx)
 return req('react-dom/server').renderToStaticMarkup(React.createElement(ctx.exports.Layout,{pageKey:'join-us',page,guidesArticles:[],recruitmentEnabled}))
}
const source=fs.readFileSync(path.join(front,'src/pages/site/LegacyContentPage.jsx'),'utf8'),file=path.join(root,'snowland/Client/fixtures/join_page_defaults.json')
const schema=fs.existsSync(file)?JSON.parse(fs.readFileSync(file,'utf8')):{sections:[{fields:[{key:'join_001',kind:'text',value:'原稿'}]}]}
const values=Object.fromEntries(schema.sections.flatMap(s=>s.fields.map(f=>[f.key,f.value]))),page={...original,layout:{version:1,page_key:'join-us',values}}
// Reproduce a published legacy CMS layout with missing and empty step fields.
const partialValues={...values,join_001:'CMS Step One',join_004:'  ',join_008:'CMS contact'}
delete partialValues.join_002
delete partialValues.join_005
const partialHtml=render(source,{...page,layout:{...page.layout,values:partialValues}})
for(const key of ['join_002','join_004','join_005']) assert.ok(partialHtml.includes(values[key]),`missing ${key} should keep the approved original step text`)
assert.ok(partialHtml.includes('CMS Step One')&&partialHtml.includes('CMS contact'))
for(const [locale,text] of [['en','Submit your application'],['ja','応募フォームを送信']]){
 const localized=render(source,{...page,layout:{...page.layout,values:partialValues}},false,locale)
 assert.ok(localized.includes(text))
 assert.ok(localized.includes('CMS Step One')&&localized.includes('CMS contact'))
}
const html=render(source,page),hash=crypto.createHash('sha256').update(html).digest('hex')
if(process.argv.includes('--baseline')){console.log(hash);process.exit(0)}
const backgroundFallback=render(source,{...page,layout:{...page.layout,values:{...values,join_050:'',join_086:''}}})
assert.equal((backgroundFallback.match(/aria-hidden="true" class="h-full w-full bg-\[#17384f\]"/g)??[]).length,2)
assert.ok(!backgroundFallback.includes('照片準備中'))
const galleryFallback=render(source,{...page,layout:{...page.layout,values:{...values,join_063:''}}})
assert.ok(galleryFallback.includes('照片準備中'))
const text=schema.sections.flatMap(s=>s.fields).find(f=>f.kind==='text')
assert.ok(render(source,{...page,layout:{...page.layout,values:{...values,[text.key]:'QA招募原稿同步'}}}).includes('QA招募原稿同步'),'招募原稿不可繼續寫死，後台修改必須進入原頁')
// Deliberate fixes: CTA, carousel hit areas, and previously hidden mobile copy.
const normalize=html=>html.replace(/<(button|a)\b[^>]*>填寫履歷<\/\1>/g,'<apply-cta/>').replace(/<p data-recruit-notice="true"[^>]*>[\s\S]*?<\/p>/g,'').replace(/<button\b[^>]*aria-label="顯示第 [123] 張照片"[^>]*>[\s\S]*?<\/button>/g,'<carousel-control/>').replace('hidden lg:grid gap-12 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.1fr)] items-start','grid gap-12 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.1fr)] items-start').replace('hidden lg:block space-y-4 lg:sticky lg:top-28','space-y-4 lg:sticky lg:top-28')
assert.equal(crypto.createHash('sha256').update(normalize(html)).digest('hex'),'a03ab119d7a23dc8cd763c1ba6152006fbcf70ec7deb0e445e87ea9a6d6268f1','除已核對的互動與手機可見修正外，不可改原稿及排版')
assert.deepEqual([...new Set([...source.matchAll(/j\("([^"]+)"\)/g)].map(match=>match[1]))].sort(),Object.keys(values).sort())
assert.ok(render(source,{...page,layout:{...page.layout,values:{...values,join_034:'QA改語言標題',join_037:'QA改加分條件'}}}).includes('具備以上加分語言者優先錄取'),'修改可見標題或文字不可讓附註消失')
const before=path.join(root,'tmp/join-before-cms.jsx')
if(fs.existsSync(before)){
 const old=render(fs.readFileSync(before,'utf8'),original)
 assert.equal(crypto.createHash('sha256').update(old).digest('hex'),'2904d2e827c9bb907b862c5508d842836f321d293cbed66194ce5637d7c9d633')
 assert.equal(normalize(html),normalize(old),'除申請入口外，原版型、照片與原文案必須完整保留')
}
assert.ok(html.includes('href="https://www.surveycake.com/s/mYz4K"'))
assert.ok(html.includes('目前使用外部應徵表單。'))
const published=render(source,page,true)
assert.ok(published.includes('href="/join-us/apply"'),'已開放時應前往站內表單')
assert.ok(!published.includes('目前使用外部應徵表單。'))
assert.ok(!html.includes('hidden lg:grid gap-12'),'不能再將招募條件與薪資福利全部藏在桌面專用容器中')
console.log(`PASS original recruitment layout parity and ${Object.keys(values).length} actual CMS bindings; normalized baseline ${crypto.createHash('sha256').update(normalize(html)).digest('hex')}`)
