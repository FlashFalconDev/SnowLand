const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json'))
const React=req('react'),ts=req('typescript'),{renderToStaticMarkup}=req('react-dom/server')
const read=file=>fs.readFileSync(path.join(root,file),'utf8')
const compile=code=>ts.transpileModule(code,{fileName:'source.tsx',compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const find=(node,match,found=[])=>{
  if(!node||typeof node!=='object')return found
  if(Array.isArray(node)){node.forEach(item=>find(item,match,found));return found}
  if(match(node))found.push(node)
  find(node.props?.children,match,found)
  return found
}
const checkboxes=node=>find(node,item=>item.type==='input'&&item.props.type==='checkbox')

// 會員端：跨課程組套用的選擇。
const member=read('src/pages/site/MembershipPage.jsx')
const between=(start,end)=>member.slice(member.indexOf(start),member.indexOf(end,member.indexOf(start)))
const memberContext=vm.createContext({React,exports:{},URLSearchParams,useLocation:()=>({search:''}),formatDate:value=>value,
  useSiteLocale:()=>({t:(key,values={})=>key.replace(/\{(\w+)\}/g,(_,name)=>values[name])}),
  ParticipantRoster:()=>null,MissingStudents:()=>null,ManageLearnerProfiles:()=>null,LinkCourseLearner:()=>null,
  SiteLink:()=>null,EmptyState:()=>null,PreCourseForm:({form,orderPlaces})=>{captured[form.id]=orderPlaces;return null}})
const captured={}
vm.runInContext(compile(between('function ApplyInsuranceToOrder(','function PreCourseQuestions(')+between('function Forms(','function SatisfactionForm(')),memberContext)
const place=(id,order_id,reservation_id,learner_id,extra={})=>({id,order_id,order_number:`QA-${order_id}`,reservation_id,learner_id,
  can_link_learner:true,student_number:1,insurance_data:{full_name:'QA 同名'},...extra})
const forms=[place(1,10,100,7),place(2,10,101,7),place(3,10,102,null),place(4,10,102,8),place(5,10,103,null,{can_link_learner:false}),
  place(6,20,200,null),place(7,10,100,null),place(8,10,101,null)]
const reservation=id=>({id,course_template:`QA 課程 ${id}`,bookings:[{date:'2026-12-01'}],status:'confirmed'})
renderToStaticMarkup(React.createElement(memberContext.Forms,{forms,participantCourses:[],onSaved(){},
  orders:[{id:10,order_number:'QA-10',reservations:[100,101,102,103].map(reservation)},{id:20,order_number:'QA-20',reservations:[reservation(200)]}]}))
const places=captured[1]
assert.deepEqual(Array.from(places,item=>item.id).sort(),[2,3,4,8],'只列同一張訂單、其他仍可填寫的課程')
const ids=key=>Array.from(places.filter(item=>item[key]),item=>item.id)
assert.deepEqual(ids('automatic'),[2],'只有同一學員檔案會自動帶入')
assert.deepEqual(ids('selectable'),[3],'同名不算同一人；已有此學員的課程不可再勾')
assert.deepEqual(Array.from(captured[3].filter(item=>item.automatic)),[],'未連結學員檔案者不會自動配對任何名額')
assert.match(places.find(item=>item.id===3).label,/QA 課程 102｜2026-12-01｜學員 1｜QA 同名/)

for (const rolloutEnabled of [false, true]) {
  const minor = {status:'ineligible',reason:'under_15'}
  const minorForms = [
    place(21,30,301,7,{minor_insurance_rollout_enabled:rolloutEnabled,insurance_eligibility:minor}),
    place(22,30,302,7,{minor_insurance_rollout_enabled:rolloutEnabled,insurance_eligibility:minor}),
    place(23,30,303,null,{minor_insurance_rollout_enabled:rolloutEnabled,insurance_eligibility:minor}),
  ]
  renderToStaticMarkup(React.createElement(memberContext.Forms,{forms:minorForms,participantCourses:[],onSaved(){},
    orders:[{id:30,order_number:'QA-30',reservations:[301,302,303].map(reservation)}]}))
  assert.deepEqual(Array.from(captured[21],item=>[item.id,item.automatic,item.selectable]),
    rolloutEnabled ? [] : [[22,true,false],[23,false,true]])
}

const choices=[{id:3,reservationId:102,selectable:true,label:'名額三'},{id:9,reservationId:102,selectable:true,label:'名額九'},
  {id:2,reservationId:101,automatic:true,label:'名額二'}]
let selected=[]
const tree=()=>memberContext.ApplyInsuranceToOrder({places:choices,selected,onChange:value=>{selected=Array.from(value)}})
assert.equal(checkboxes(tree()).length,2)
assert.ok(checkboxes(tree()).every(box=>box.props.checked===false),'預設不勾選任何未連結名額')
checkboxes(tree())[0].props.onChange({target:{checked:true}});assert.deepEqual(selected,[3])
checkboxes(tree())[1].props.onChange({target:{checked:true}});assert.deepEqual(selected,[9],'同一課程只能選一個名額')
checkboxes(tree())[1].props.onChange({target:{checked:false}});assert.deepEqual(selected,[])
const applyHtml=renderToStaticMarkup(tree())
assert.match(applyHtml,/名額二/);assert.match(applyHtml,/不會覆寫/)
assert.equal(memberContext.ApplyInsuranceToOrder({places:[],selected:[],onChange(){}}),null)
const result=renderToStaticMarkup(React.createElement(memberContext.InsuranceSyncResult,{places:choices,result:{
  applied:[{member_id:3}],unchanged:[],skipped:[{member_id:2,reason:'locked',message:'這個名額已有投保進度或保費紀錄，未變更'}]}}))
assert.match(result,/已套用到：名額三/);assert.match(result,/名額二：這個名額已有投保進度或保費紀錄/)
assert.match(renderToStaticMarkup(React.createElement(memberContext.InsuranceSyncResult,{places:[],result:{source_incomplete:true,applied:[],unchanged:[],skipped:[]}})),/尚未填齊/)
const staffOnly=renderToStaticMarkup(React.createElement(memberContext.InsuranceSyncResult,{places:[],result:{
  applied:[],unchanged:[],skipped:[],needs_staff_count:2}}))
assert.match(staffOnly,/另有 2 個名額需承辦處理/)
assert.match(between('const save = async','const studentNumber'),/apply_to_member_ids: applyTo/)
// 草稿帶著開啟當時的版本送出；被拒時提供重新載入。
assert.match(between('const savedDraft','const [draft'),/insurance_form_version: form\.insurance_form_version/)
assert.match(between('const save = async','const studentNumber'),/insurance_form_version: draft\.insurance_form_version/)
const stale=fs.readFileSync(path.join(root,'../snowland/booking/insurance_order_sync.py'),'utf8').match(/^STALE_FORM = '([^']+)'/m)[1]
const reloadPattern=member.match(/\{\/(課程已變更[^/]+)\/\.test\(message\)/)[1]
assert.match(stale,new RegExp(reloadPattern),'舊草稿被拒時顯示重新載入按鈕')
for(const language of ['en','ja']){
  const locale=require('./helpers/site-locale-harness.cjs')(React,language)
  const owned=[...between('function ApplyInsuranceToOrder(','function PreCourseQuestions(').matchAll(/t\('([^']+)'/g)].map(match=>match[1])
  const server=[...fs.readFileSync(path.join(root,'../snowland/booking/insurance_order_sync.py'),'utf8')
    .matchAll(/^(?:    '\w+': |INVALID_SELECTION = |DUPLICATE_SELECTION = |STALE_FORM = )'([^']+)'/gm)].map(match=>match[1])
  assert.equal(server.length,9)
  for(const message of [...owned,...server])assert.notEqual(locale.translateSiteText(language,message),message,`${language}: ${message}`)
}

// 後台：加保日勾選與顯示。
const calls=[],notices=[]
let invalidated=0
const adminContext=vm.createContext({React,exports:{},require:name=>({
  '@tanstack/react-query':{useQueryClient:()=>({invalidateQueries:()=>invalidated++}),
    useMutation:options=>({isPending:false,mutate:value=>{options.mutationFn(value);options.onSuccess({hasNewMarkers:false})}})},
  '../api/operations':{saveInsuranceExtraDay:value=>calls.push(value),resolveInsuranceSyncPending:(id,seen)=>calls.push({resolved:id,seen})},
  '../context':{useNotification:()=>({success:text=>notices.push(text),error:text=>notices.push(text)})},
}[name])})
vm.runInContext(compile(read('src/admin/components/InsuranceExtraDays.tsx')),adminContext)
const {default:ExtraDays,InsuranceSyncPending}=adminContext.exports
const order={order_id:7,sn:'QA-0007',order_number:'QA-7',campus_name:'QA',order_course_dates:['2026-12-01','2026-12-03'],
  order_pending_count:0,order_cutoff_missing_count:0,order_unbuilt_count:0,order_learner_count:2,
  order_addable_days:['2026-12-02'],order_extra_days:[],order_extra_days_locked:false}
assert.equal(ExtraDays({order,canManage:false}),null,'非保險承辦看不到勾選')
let boxes=checkboxes(ExtraDays({order,canManage:true}))
assert.equal(boxes.length,1);assert.equal(boxes[0].props.checked,false);assert.equal(boxes[0].props.disabled,false)
boxes[0].props.onChange({target:{checked:true}})
assert.deepEqual({...calls.pop()},{order_id:7,date:'2026-12-02',selected:true});assert.equal(invalidated,2)
const added={...order,order_extra_days:[{date:'2026-12-02',note:''}]}
boxes=checkboxes(ExtraDays({order:{...added,order_extra_days_locked:true},canManage:true}))
assert.equal(boxes[0].props.checked,true);assert.equal(boxes[0].props.disabled,true)
assert.match(renderToStaticMarkup(ExtraDays({order:{...added,order_extra_days_locked:true},canManage:true})),/不可新增或取消/)
const flagged=renderToStaticMarkup(ExtraDays({order:{...order,order_course_dates:[],order_addable_days:[],
  order_extra_days:[{date:'2026-12-02',note:'已無有效課日，請核對'}]},canManage:true}))
assert.match(flagged,/2026-12-02（已無有效課日，請核對）/)
assert.match(flagged,/加保日期距今天須多於收件要求的提前天數（台北時間）/)
const pendingRow={id:5,insurance_sync_pending:{reason:'locked',label:'這個名額已有投保進度或保費紀錄，未變更',seen:['9:2026-12-01T00:00:00+00:00']}}
assert.equal(InsuranceSyncPending({row:{id:5},canResolve:true}),null)
assert.doesNotMatch(renderToStaticMarkup(InsuranceSyncPending({row:pendingRow,canResolve:false})),/結束待處理/)
const pending=InsuranceSyncPending({row:pendingRow,canResolve:true})
assert.match(renderToStaticMarkup(pending),/待處理（同訂單跨課程套用）/)
find(pending,item=>item.type==='button')[0].props.onClick()
// 只送出畫面上看到的標記，不是整個待處理清單。
assert.deepEqual({...calls.pop()},{resolved:5,seen:['9:2026-12-01T00:00:00+00:00']})

let month='2026-12'
const calendarContext=vm.createContext({React,exports:{},Date,require:()=>({...React,useState:()=>[month,value=>{month=value}],useMemo:fn=>fn()})})
vm.runInContext(compile(read('src/admin/components/InsuranceCalendar.tsx')),calendarContext)
const {default:Calendar,insuranceDayOrders,InsuranceOrderHeader}=calendarContext.exports
const rows=[{id:1,order_id:7,course_dates:['2026-12-01'],insurance_completed_at:null,insurance_processing_status:'pending',order_extra_days:added.order_extra_days}]
const counts={'2026-12-01':{total:1,missing:1,filled:0,outstanding:1,insured:0,ineligible:0}}
const calendar=renderToStaticMarkup(Calendar({counts,orders:[added],orderCount:1,selectedDate:'2026-12-02',onSelect(){}}))
assert.match(calendar,/2026-12-02，0 位學員[^"]*，加保日訂單 1 張/)
assert.match(calendar,/>加保日 1<\/span>/)
assert.doesNotMatch(calendar,/2026-12-01，[^"]*加保日訂單/,'一般上課日不標加保日')
assert.match(calendar,/0 位學員，1 張訂單/)
assert.equal(insuranceDayOrders([],[added],'2026-12-02').length,1)
assert.equal(insuranceDayOrders([],[order],'2026-12-02').length,0)
assert.equal(insuranceDayOrders([added.order_id],[added],'2026-12-02').length,0,'當天已有學員列的訂單不重複列出')
for(const header of [InsuranceOrderHeader({order:added}),InsuranceOrderHeader({rows})]){
  assert.match(renderToStaticMarkup(header),/加保日：2026-12-02/)
}
assert.match(renderToStaticMarkup(InsuranceOrderHeader({order:{...order,order_extra_days:[{date:'2026-12-09',note:'超出目前上課期間，請核對'}]}})),/2026-12-09（超出目前上課期間，請核對）/)
const hub=read('src/admin/pages/OperationsHubPage.tsx')
assert.match(hub,/<InsuranceExtraDays order=\{order\} canManage=\{data\?\.canManageExtraDays\}/)
assert.match(hub,/<InsuranceSyncPending row=\{row\} canResolve=\{data\?\.canManageExtraDays\}/)
// 已展開的投保作業回報：用真正的 react-query 快取，新增與取消後明細要立即換新。
async function openReportFollowsExtraDays(){
  const {QueryClient,QueryObserver}=req('@tanstack/react-query')
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}})
  let serverDays=[],settled
  const context=vm.createContext({React,exports:{},require:name=>({
    '@tanstack/react-query':{useQueryClient:()=>client,useMutation:options=>({isPending:false,
      mutate:value=>{settled=Promise.resolve(options.mutationFn(value)).then(options.onSuccess)}})},
    '../api/operations':{saveInsuranceExtraDay:async({date,selected})=>{serverDays=selected?[{date,note:''}]:[]}},
    '../context':{useNotification:()=>({success(){},error(){}})},
  }[name])})
  vm.runInContext(compile(read('src/admin/components/InsuranceExtraDays.tsx')),context)
  assert.match(hub,/queryKey: \['admin', 'insurance-detail', id\]/,'回報明細仍使用這組查詢鍵')
  const report=new QueryObserver(client,{queryKey:['admin','insurance-detail',5],queryFn:async()=>({order_extra_days:serverDays})})
  const close=report.subscribe(()=>{})
  await report.refetch()
  const shown=()=>Array.from(report.getCurrentResult().data.order_extra_days,item=>item.date)
  assert.deepEqual(shown(),[])
  const toggle=async(current,selected)=>{
    checkboxes(context.exports.default({order:current,canManage:true}))[0].props.onChange({target:{checked:selected}})
    await settled
  }
  await toggle(order,true)
  assert.deepEqual(shown(),['2026-12-02'],'新增後已展開的回報顯示加保日')
  await toggle(added,false)
  assert.deepEqual(shown(),[],'取消後已展開的回報移除加保日')
  close();client.clear()
}
openReportFollowsExtraDays().then(()=>console.log('PASS open insurance report refreshes after adding and cancelling an extra day'))
  .catch(error=>{console.error(error);process.exit(1)})
console.log('PASS insurance order once: cross-course selection and result, officer extra-day checkboxes, calendar and header marking')
