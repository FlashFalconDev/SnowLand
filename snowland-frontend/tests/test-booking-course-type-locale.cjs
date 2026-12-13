const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),React=req('react'),ts=req('typescript'),{renderToStaticMarkup}=req('react-dom/server')
// Real product components; effects do not run in static render, so seed useState in call order.
let seeds=[],translations={}
const hooks={...React,useEffect(){},useState:initial=>[seeds.length?seeds.shift():initial,()=>{}]}
const locale={useSiteLocale:()=>({locale:'en',t:text=>text,siteText:(scope,key,source)=>translations[`${scope}|${key}`]||source})}
const cart={cart:[],removeFromCart(){},removeCourseFromGroup(){}}
const cartService={hasUnconfirmedCartPrice:()=>false,isPhotoCartGroup:()=>false}
function load(file){
  const context=vm.createContext({React,exports:{},require:name=>{
    if(name==='react')return hooks
    if(name==='@/contexts/SiteLocale')return locale
    if(name==='lucide-react')return new Proxy({},{get:()=>()=>null})
    if(name==='@/store/bookingStore')return{useBookingStore:select=>select({...cart,selectedCourseCategory:1,selectedResort:1,selectedCourseType:1,peopleCount:1,setSelectedCourseType(){},setSelectedCourseTemplate(){}})}
    if(name==='@/utils/cartService')return cartService
    if(name==='@/components/ui/Modal')return{__esModule:true,default:({children})=>React.createElement('div',null,children)}
    if(name==='@/api/booking')return{fetchCourseTypes(){},fetchCourseTemplates(){}}
    return {__esModule:true,default:()=>null}
  }})
  vm.runInContext(ts.transpileModule(fs.readFileSync(path.join(root,file),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React,target:ts.ScriptTarget.ES2020,esModuleInterop:true}}).outputText,context)
  return context.exports.default
}
const Modal=load('src/components/booking/CourseTypeModal.tsx'),Grid=load('src/components/booking/steps/CourseTemplateGrid.tsx'),Cart=load('src/components/booking/CartModal.tsx')
const renderModal=()=>{seeds=[[{id:5,name:'單板體驗'}],false,null];return renderToStaticMarkup(React.createElement(Modal,{isOpen:true,onClose(){},onNext(){},onBack(){}}))}
const renderGrid=()=>{seeds=[[{id:9,name:'單板初級',course_type_id:5,course_type_name:'單板體驗',category_name:'單板',duration_hours:3,billing_mode:'per_person',resorts:['R']}],false,null];return renderToStaticMarkup(React.createElement(Grid,{onNext(){},onBack(){}}))}
const renderCart=course=>{seeds=[null];cart.cart=[{id:'g',resortName:'R',courseCategory:'C',coach:'any',coachName:'x',peopleCount:1,abilityLevel:'no_exp',language:'zh',equipmentOption:'own_equipment',totalPrice:100,courses:[{date:'2026-11-06',timeSlotStart:'09:00',timeSlotEnd:'12:00',price:100,...course}]}];return renderToStaticMarkup(React.createElement(Cart,{isOpen:true,onClose(){},onConfirm(){}}))}
// No translation: Chinese original stays.
let html=renderModal();assert.ok(html.includes('單板體驗'))
html=renderGrid();assert.ok(html.includes('單板初級')&&html.includes('單板體驗'))
html=renderCart({courseTemplateId:9,courseTemplateName:'單板初級',courseTypeId:5,courseTypeName:'單板體驗'});assert.ok(html.includes('單板初級'))
html=renderCart({courseTemplateId:0,courseTemplateName:'',courseTypeId:5,courseTypeName:'單板體驗'});assert.ok(html.includes('單板體驗'))
// English translations exist: translated names replace Chinese.
translations={'type:5|name':'Snowboard Intro','template:9|name':'Beginner Snowboard'}
html=renderModal();assert.ok(html.includes('Snowboard Intro')&&!html.includes('單板體驗'))
html=renderGrid();assert.ok(html.includes('Snowboard Intro')&&html.includes('Beginner Snowboard')&&!html.includes('單板體驗')&&!html.includes('單板初級'))
html=renderCart({courseTemplateId:9,courseTemplateName:'單板初級',courseTypeId:5,courseTypeName:'單板體驗'});assert.ok(html.includes('Beginner Snowboard')&&!html.includes('單板初級'))
html=renderCart({courseTemplateId:0,courseTemplateName:'',courseTypeId:5,courseTypeName:'單板體驗'});assert.ok(html.includes('Snowboard Intro'))
console.log('PASS course type/template names translate via siteText in CourseTypeModal, CourseTemplateGrid, CartModal and fall back to Chinese')
