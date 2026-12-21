// 簽名板「還缺」清單：與 disabled 共用同一組判斷；選影像授權不取消同意；其他重置要明確提示。
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json'))
const React=req('react'),ts=req('typescript'),{renderToStaticMarkup}=req('react-dom/server')
const loadLocale=require('./helpers/site-locale-harness.cjs')
const source=fs.readFileSync(path.join(root,'src/pages/site/MembershipPage.jsx'),'utf8')
const component=source.slice(source.indexOf('function PreCourseForm('),source.indexOf('function MissingStudents('))
const find=(node,p)=>{if(!node||typeof node!=='object')return null;if(p(node))return node;for(const child of React.Children.toArray(node.props?.children)){const result=find(child,p);if(result)return result}return null}
const locale=loadLocale(React,'zh-Hant'),t=(text,values)=>locale.translateSiteText('zh-Hant',text,values)
const states=[];let cursor=0,pad={}
const context=vm.createContext({React,exports:{},useSiteLocale:locale.useSiteLocale,ageOptions:['25-34y'],ageLabel:v=>v,
 birthDateStatus:value=>value?{age:Number(value.slice(0,4))>2020?5:30,error:''}:{age:null,error:''},
 WaiverSignaturePad:props=>{pad=props;return null},WaiverSignaturePreview:()=>null,PreCourseExperience:()=>null,
 useState:initial=>{const index=cursor++;if(!(index in states))states[index]=typeof initial==='function'?initial():initial;return[states[index],value=>states[index]=typeof value==='function'?value(states[index]):value]},
 requestJson:async()=>({message:'ok'})})
vm.runInContext(ts.transpileModule(component,{fileName:'form.jsx',compilerOptions:{jsx:ts.JsxEmit.React,target:ts.ScriptTarget.ES2020}}).outputText,context)
const missingKeys=a=>[...context.signingMissingKeys(a)]
const full={guardianSigning:false,signerName:'A',hasBirthDate:true,missingGuardianDetails:false,guardianIdMissing:false,missingRequired:false,experienceIncomplete:false,mediaConsent:'agree',agreed:true}

// 純函式：缺哪項就列哪項，全滿足為空
assert.deepEqual(missingKeys(full),[])
assert.deepEqual(missingKeys({...full,signerName:''}),['name'])
assert.deepEqual(missingKeys({...full,hasBirthDate:false}),['birth'])
assert.deepEqual(missingKeys({...full,experienceIncomplete:true}),['experience'])
assert.deepEqual(missingKeys({...full,mediaConsent:''}),['media'])
assert.deepEqual(missingKeys({...full,agreed:false}),['agree'])
assert.deepEqual(missingKeys({...full,missingRequired:true}),['required'])
assert.deepEqual(missingKeys({...full,guardianSigning:true,signerName:'',missingGuardianDetails:true,guardianIdMissing:true}),['guardian','guardianId'])
assert.deepEqual(missingKeys({signerName:'',hasBirthDate:false,experienceIncomplete:true,mediaConsent:'',agreed:false}),['name','birth','experience','media','agree'])

// 元件：disabled 與清單來自同一組判斷
let form={id:7,age_range:'25-34y',insurance_data:{full_name:'測試',birth_date:'1995-05-05'},snowboard_skills:[],ski_skills:[],waiver_completed:false,waiver_signature:'',media_consent:'',snowland_waiver_rules:true,experience_assessment:{kind:'new',recent:'no',finished:false}}
const render=()=>{cursor=0;return context.PreCourseForm({form,waiverDocument:{title:'T',version:'v1',body:'本文',reference_date:'2026-12-13',guardian_age_limit:18,questions:[]},skillOptions:{},onSaved:async()=>{}})}
find(render(),n=>n.type==='button'&&n.props.children===t('填寫／修改資料')).props.onClick()
const padDisabled=()=>find(render(),n=>n.type===context.WaiverSignaturePad).props.disabled
const missingText=()=>{const node=find(render(),n=>n.props?.['data-testid']==='signing-missing');return node?renderToStaticMarkup(node).replace(/<[^>]+>/g,''):null}
const input=label=>find(find(render(),n=>n.type==='label'&&React.Children.toArray(n.props.children).some(c=>c===t(label)||(c&&c.props&&c.props.children===t(label)))),n=>n.type==='input')
const agree=()=>find(render(),n=>n.type==='input'&&n.props.type==='checkbox'&&n.props.checked!==undefined&&!n.props.className?.includes?.('xx')&&n.props.className==='mt-1')

let text=missingText();render()
assert.ok(text.includes('還缺：')&&text.includes('程度自評')&&text.includes('影像授權')&&text.includes('勾選'),text)
assert.ok(!text.includes('出生年月日（西元）')&&!text.includes('學員姓名'),text)
assert.equal(padDisabled(),true,'有缺項時按鈕要停用')

// 先勾同意，再選影像授權：同意不可被取消
agree().props.onChange({target:{checked:true}})
input('同意公開宣傳').props.onChange()
render();assert.equal(states.find(s=>s&&typeof s==='object'&&'waiver_agreed' in s).waiver_agreed,true,'選影像授權不得取消同意')
text=missingText();assert.ok(text.includes('程度自評')&&!text.includes('影像授權')&&!text.includes('勾選'),text)

// 完成程度自評後，清單消失、按鈕可按
const draftIndex=states.findIndex(s=>s&&typeof s==='object'&&'waiver_agreed' in s)
states[draftIndex]={...states[draftIndex],experience_assessment:{...states[draftIndex].experience_assessment,finished:true}}
assert.equal(missingText(),null);render()
assert.equal(padDisabled(),false,'全部滿足後按鈕可按')

// 改姓名會取消同意：畫面必須明確告知
assert.ok(!renderToStaticMarkup(render()).includes('已取消同意，請重新勾選'))
input('被保險人中文姓名（與證件一致）').props.onChange({target:{value:'新名字'}})
const html=renderToStaticMarkup(render())
assert.ok(html.includes('已取消同意，請重新勾選'),'重置同意時要明確顯示提示')
assert.ok(missingText().includes('勾選'),'重置後清單列出勾選同意')

// 已簽署表單（載入 waiver_agreed=true、有簽名）切換影像授權：清掉簽名與同意並提示
states.length=0;cursor=0
form={...form,waiver_completed:true,waiver_signature:'測試',waiver_signature_strokes:[],media_consent:'agree',experience_assessment:{kind:'new',recent:'no',finished:true}}
find(render(),n=>n.type==='button'&&n.props.children===t('填寫／修改資料')).props.onClick()
const cur=()=>states.find(s=>s&&typeof s==='object'&&'waiver_agreed' in s)
render();assert.equal(cur().waiver_agreed,true);assert.equal(cur().waiver_signature,'測試');assert.ok(!renderToStaticMarkup(render()).includes('已取消同意，請重新勾選'))
input('不同意公開宣傳').props.onChange()
render();assert.equal(cur().media_consent,'decline');assert.equal(cur().waiver_agreed,false,'已簽署表單改影像授權要取消同意')
assert.equal(cur().waiver_signature,'');assert.equal(cur().waiver_signature_ink,null)
assert.ok(renderToStaticMarkup(render()).includes('已取消同意，請重新勾選'))
assert.ok(missingText().includes('勾選'))
// 剛簽完名再改授權也要重置
agree().props.onChange({target:{checked:true}})
find(render(),n=>n.type===context.WaiverSignaturePad).props.onConfirm([[{x:1,y:1}]])
render();assert.equal(cur().waiver_signature,'測試')
input('同意公開宣傳').props.onChange()
render();assert.equal(cur().waiver_signature_ink,null);assert.equal(cur().waiver_agreed,false)
// 同值重點不重置
agree().props.onChange({target:{checked:true}});input('同意公開宣傳').props.onChange()
render();assert.equal(cur().waiver_agreed,true)

// 沒有舊的「要先勾同意才出現」警告，且 en/ja 有翻譯
assert.ok(!component.includes('draft.waiver_agreed && missingRequired'))
for(const lang of ['en','ja']) for(const key of ['還缺：','已取消同意，請重新勾選','必填題目','宣傳影像授權','法定代理人姓名及與學員的關係','程度自評（請按「完成程度自我評估」）','勾選「本人已完整閱讀並同意」','資料已齊全，請按「開啟電子簽名板」簽名。'])
  assert.notEqual(locale.translateSiteText(lang,key),key,`${lang}: ${key}`)
console.log('ok')
