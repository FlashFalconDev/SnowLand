const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json'))
const React=req('react'),ts=req('typescript'),{renderToStaticMarkup}=req('react-dom/server')
const read=file=>fs.readFileSync(path.join(root,file),'utf8')
const compile=code=>ts.transpileModule(code,{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const load=file=>{const context=vm.createContext({React,exports:{},require:()=>React,Date});vm.runInContext(compile(read(file)),context);return context.exports}

// 前台：圖例只解釋日期格顯示的那個阻擋原因，不對整日下結論。
const dateStatus=load('src/components/booking/DateStatusLegend.tsx'),Legend=dateStatus.default
const fill=(key,values={})=>key.replace(/\{(\w+)\}/g,(_,name)=>values[name])
const legend=reasons=>renderToStaticMarkup(React.createElement(Legend,{reasons,t:fill}))
const full={'2026-12-13':{code:'full'}},closed={'2026-12-14':{code:'closed'}}
assert.match(legend(full),/已滿.*所選方案這天的可預約名額已滿，或團體班剩餘位數不足這次預約人數；與停售不同（部分時段可能是其他原因不開放）/)
assert.doesNotMatch(legend(full),/<dt[^>]*>停售/)
assert.match(legend(closed),/停售.*這天不開放預約此方案/)
assert.doesNotMatch(legend(closed),/已滿/)
assert.match(legend({...full,...closed}),/已滿.*停售/)
assert.equal(legend({'2026-12-07':{code:'started'}}),'')
assert.equal(legend(undefined),'')
assert.equal(legend({'2026-12-15':{code:'full',support_available:true}}),'','只有支援滿額（格內寫「洽客服」）時圖例不解釋「已滿」')
assert.match(legend({...full,'2026-12-15':{code:'full',support_available:true}}),/已滿/)
assert.doesNotMatch(legend({...full,...closed}),/名額賣完|當天名額已滿/,'首個阻擋原因不代表整日')
assert.match(read('src/pages/BookingFlowPage.tsx'),/<DateStatusLegend reasons=\{dateInfo\?\.unavailable_dates\} t=\{t\} \/>/)
const locale=read('src/utils/siteLocale.ts')
for(const key of ['日期標示說明','所選方案這天的可預約名額已滿','{full}，或團體班剩餘位數不足這次預約人數；與停售不同（部分時段可能是其他原因不開放）。','這天不開放預約此方案。','有時段已暫停接單，這天無法預約此方案。','有時段的團體班已取消，這天無法預約此方案。','有時段的團體班已完課，這天無法預約此方案。','所選方案這天的名額不足這次預約人數','此時段已開始上課，請改選其他日期或時段。','所選教練在此時段無法安排'])
  assert.ok(locale.includes(`'${key}': { en:`),`缺少翻譯：${key}`)

// 實際日期格：title 與 aria-label 依原因碼和方案類型產生，三語都不沿用後端中文訊息。
const page=ts.createSourceFile('booking.tsx',read('src/pages/BookingFlowPage.tsx'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
const declarations=page.statements.filter(n=>ts.isVariableStatement(n)||ts.isFunctionDeclaration(n)&&n.name?.text==='Step2SkiConfiguration').map(n=>n.getText(page)).join('\n')
const day='2099-01-13'
function dateCell(language,{code='full',shared=false,people=2,remaining=[],message='後端原始訊息：此團體班名額已滿'}={}){
  const site=require('./helpers/site-locale-harness.cjs')(React,language)
  const context=vm.createContext({React,useSiteLocale:site.useSiteLocale,useEffect(){},ChevronLeft:()=>null,ChevronRight:()=>null,
    DateStatusLegend:Legend,dateStatusExplanation:dateStatus.dateStatusExplanation})
  vm.runInContext(compile(declarations),context)
  const tree=context.Step2SkiConfiguration({field:'date',courseCategories:[],courseTypes:[],resorts:[],coaches:[],sessions:[],
    templates:[{id:1,shared_class_enabled:shared}],actions:{},
    state:{calendarMonth:new Date(2099,0,1),peopleCount:people,selectedCourseTemplate:1},
    dateInfo:{month:'2099-01',available_dates:[],unavailable_dates:{[day]:{code,message_zh:message}},
      shared_class_dates:{[day]:remaining.map(count=>({remaining_capacity:count,status:'collecting',registered_students:6-count,minimum_students:4}))}}})
  const html=renderToStaticMarkup(tree)
  const button=html.match(new RegExp(`<button[^>]*aria-label="${day}[^"]*"[^>]*>`))[0]
  return {html,label:button.match(/aria-label="([^"]*)"/)[1],title:button.match(/title="([^"]*)"/)[1]}
}
const cases=[
  [{},{'zh-Hant':'所選方案這天的可預約名額已滿',en:'No bookable places are left for your selected plan on this day',ja:'選択中のプランは、この日の予約枠が満席です'}],
  // 團體班不論剩位多少都不帶數字（剩 1 查 2；剩 1 另有未開班時段、查 3）。
  [{shared:true,remaining:[1]},{'zh-Hant':'所選方案這天的名額不足這次預約人數',en:'Not enough places for this booking on your selected plan that day',ja:'選択中のプランは、この日の残席が今回の予約人数に足りません'}],
  [{shared:true,people:3,remaining:[1]},{'zh-Hant':'所選方案這天的名額不足這次預約人數',en:'Not enough places for this booking on your selected plan that day',ja:'選択中のプランは、この日の残席が今回の予約人数に足りません'}],
  [{shared:true},{'zh-Hant':'所選方案這天的名額不足這次預約人數'}],
  // 具體停售原因三語顯示；沒有或不認得的訊息才用固定句。
  [{code:'closed',message:'2099-01-13 該時段已暫停接單'},{'zh-Hant':'有時段已暫停接單，這天無法預約此方案。',en:'Bookings are paused for a time slot. This plan cannot be booked on that day.',ja:'受付停止中の時間帯があります。この日は当プランをご予約いただけません。'}],
  [{code:'closed',shared:true,message:'此團體班已取消，請選其他時段'},{'zh-Hant':'有時段的團體班已取消，這天無法預約此方案。',en:'A group class time slot was cancelled. This plan cannot be booked on that day.',ja:'キャンセルされたグループレッスンの時間帯があります。この日は当プランをご予約いただけません。'}],
  [{code:'closed',shared:true,message:'此團體班已完課，請選其他時段'},{'zh-Hant':'有時段的團體班已完課，這天無法預約此方案。',en:'A group class time slot has already been completed. This plan cannot be booked on that day.',ja:'終了したグループレッスンの時間帯があります。この日は当プランをご予約いただけません。'}],
  [{code:'closed',message:''},{'zh-Hant':'這天不開放預約此方案。'}],
  [{code:'closed'},{'zh-Hant':'這天不開放預約此方案。',en:'This plan cannot be booked on that day.'}],
  [{code:'started'},{'zh-Hant':'此時段已開始上課，請改選其他日期或時段。'}],
  // 休假與已有預約的教練共用此原因碼，三語都只說無法安排。
  [{code:'coach_occupied',message:'後端原始訊息：所選教練已被占用'},{'zh-Hant':'所選教練在此時段無法安排',en:'The selected coach is unavailable for this time slot',ja:'選択したコーチはこの時間帯は対応できません'}],
  [{code:'unknown'},{'zh-Hant':'不可預約'}],
]
for(const [options,expected] of cases)for(const [language,text] of Object.entries(expected)){
  const cell=dateCell(language,options)
  assert.equal(cell.title,text,`${language} ${JSON.stringify(options)}`)
  assert.equal(cell.label,`${day} · ${text}`)
  assert.doesNotMatch(cell.html,/後端原始訊息/)
  if(options.code==='coach_occupied')assert.doesNotMatch(cell.title+cell.label,/預約|占用|booked|予約/i)
  if(options.shared&&!options.code)assert.doesNotMatch(cell.title+cell.label.replace(day,''),/[0-9０-９]/)
}
// 圖例與一般方案日期格共用同一句。
for(const language of ['zh-Hant','en','ja']){const cell=dateCell(language);assert.ok(cell.html.split('<dd')[1].includes(cell.title))}

// 後台排課：綠紫兩個數字的口徑。
const ScheduleLegend=load('src/admin/components/ScheduleCountLegend.tsx').default
const scheduleHtml=renderToStaticMarkup(React.createElement(ScheduleLegend))
assert.match(scheduleHtml,/綠色數字<\/span>＝校區整日未排且未休教練數（目前授權校區範圍，不受雪場篩選影響）/)
assert.match(scheduleHtml,/紫色數字<\/span>＝符合篩選的事件數/)
assert.match(scheduleHtml,/都不是前台可販售的課程名額/)
assert.doesNotMatch(scheduleHtml,/sm:hidden/,'桌機也要看得到圖例')
const scheduling=read('src/admin/pages/SchedulingPage.tsx')
assert.ok(scheduling.includes('<ScheduleCountLegend />'))
assert.doesNotMatch(scheduling,/可排 |可排教練/)

// 保險：同組兩人，第 1、3 天上課。
const calendar=load('src/admin/components/InsuranceCalendar.tsx')
const {groupInsuranceRows,insuranceGapRanges,InsuranceOrderHeader}=calendar
const row=(id,extra={})=>({id,member_name:`QA 學員 ${id}`,order_id:7,sn:'QA-0007',order_number:'QA-ORDER-7',campus_name:'QA 校區',
  course_dates:['2026-12-13','2026-12-15'],order_course_dates:['2026-12-13','2026-12-15'],order_pending_count:1,
  insurance_completed_at:id===1?'2026-12-01':null,insurance_processing_status:'pending',insurance_premium_amount:null,insurance_premium_currency:'',
  waiver_completed_at:null,waiver_requires_resign:false,can_remind:false,can_mark_complete:false,...extra})
const other=row(2,{order_id:8,sn:'QA-0008',course_dates:['2026-12-13'],order_course_dates:['2026-12-13']})
const rows=[row(1),other,row(3)]
const plain=value=>JSON.parse(JSON.stringify(value))
assert.deepEqual(plain(groupInsuranceRows(rows).map(group=>group.rows.map(item=>item.id))),[[1,3],[2]])
assert.deepEqual(plain(insuranceGapRanges(['2026-12-15','2026-12-13','2026-12-13'])),['2026-12-14'])
assert.deepEqual(plain(insuranceGapRanges(['2026-12-30','2027-01-03'])),['2026-12-31 至 2027-01-02'])
assert.deepEqual(plain(insuranceGapRanges(['2026-12-13','2026-12-14'])),[])
const header=items=>renderToStaticMarkup(React.createElement(InsuranceOrderHeader,{rows:items}))
const html=header([row(1),row(3)])
assert.match(html,/訂單 QA-0007/)
assert.match(html,/整單上課日：2026-12-13、2026-12-15/)
assert.match(html,/中間沒課：2026-12-14/)
assert.match(html,/已建學員資料的待填人數：1/)
assert.doesNotMatch(html,/尚未建立學員資料/)
assert.match(header([row(1,{order_pending_count:0,order_unbuilt_count:2})]),/已建學員資料的待填人數：0<\/p>.*尚未建立學員資料的名額：2/)
// 深色模式的整圈灰框不可蓋掉左側訂單色。
for(const key of [0,1,2,3,4,5]){const [light,dark]=calendar.insuranceOrderColor(key).split(' ');assert.match(light,/^border-l-/);assert.equal(dark,`dark:${light}`)}
assert.doesNotMatch(html,/已截止欠件/)
assert.match(header([row(1,{order_cutoff_missing_count:2})]),/待填人數：1<\/p>.*已截止欠件人數：2/)
// 舊版 API 沒有整單欄位時，不推斷空檔或待填數。
const legacy=header([row(1,{order_course_dates:undefined,order_pending_count:undefined})])
assert.match(legacy,/名單內上課日/);assert.doesNotMatch(legacy,/中間沒課|待填人數/)

// 選到只有未建名額的上課日、或整單零學員列：依整單日期列出訂單。
// 名單逐頁向伺服器取，哪些訂單有學員列（全部頁）由伺服器以 listed_order_ids／day_order_ids 提供。
const {insuranceDayOrders,insuranceVisibleOrders,default:Calendar}=calendar
const summary=(id,extra={})=>({order_id:id,sn:`QA-000${id}`,order_number:`QA-ORDER-${id}`,campus_name:'QA 校區',
  order_course_dates:['2026-12-13','2026-12-14'],order_pending_count:0,order_cutoff_missing_count:0,order_unbuilt_count:2,order_learner_count:1,...extra})
const orders=[summary(7),summary(9,{order_course_dates:['2026-12-14'],order_learner_count:0}),
  summary(8,{order_course_dates:['2026-12-13'],order_unbuilt_count:0})]
const dayRows=[row(1,{course_dates:['2026-12-13']}),other]
const all={status:'all',processingStatus:'all',search:''}
const ids=items=>plain(items.map(item=>item.order_id))
assert.deepEqual(ids(insuranceVisibleOrders(orders,[7,8],all)),[7,9,8])
assert.deepEqual(ids(insuranceDayOrders([],orders,'2026-12-14')),[7,9])
assert.deepEqual(ids(insuranceDayOrders([7,8],orders,'2026-12-13')),[],'當日已有學員列的訂單不重複列')
assert.deepEqual(ids(insuranceVisibleOrders(orders,[],{...all,status:'missing'})),[7,9])
assert.deepEqual(ids(insuranceVisibleOrders(orders,[],{...all,search:'qa-0009'})),[9])
assert.deepEqual(ids(insuranceVisibleOrders(orders,[],{...all,status:'completed'})),[])
assert.deepEqual(ids(insuranceVisibleOrders(orders,[],{...all,processingStatus:'insured'})),[])
assert.deepEqual(ids(insuranceVisibleOrders(orders,[7,8],{...all,status:'completed'})),[7,8])
assert.deepEqual(ids(insuranceVisibleOrders([summary(5,{order_unbuilt_count:0,order_learner_count:0})],[],all)),[5])
const calendarContext=vm.createContext({React,exports:{},require:()=>({...React,useState:()=>['2026-12',()=>{}],useMemo:run=>run()}),Date})
vm.runInContext(compile(read('src/admin/components/InsuranceCalendar.tsx')),calendarContext)
const dayCounts={'2026-12-13':{total:2,missing:1,filled:1,outstanding:2,insured:0,ineligible:0}}
const status=date=>renderToStaticMarkup(calendarContext.exports.default({counts:dayCounts,orderCount:2,selectedDate:date,onSelect(){}}))
assert.match(status('2026-12-14'),/2026-12-14：0 位學員，2 張訂單/)
assert.match(status('2026-12-13'),/2026-12-13：2 位學員，2 張訂單/)

// 實際保險名單：交錯的資料會依訂單相鄰並各有一個標題。
const hub=read('src/admin/pages/OperationsHubPage.tsx')
let cursor=0,orderData=[];const states=[]
const context=vm.createContext({React,exports:{},cardClass:'',inputClass:'',...calendar,InsuranceCalendar:()=>null,
  useQueryClient:()=>({invalidateQueries(){}}),useNotification:()=>({success(){},error(){}}),
  useState:initial=>{const slot=cursor++;if(!(slot in states))states[slot]=initial;return[states[slot],value=>states[slot]=value]},
  useMemo:callback=>callback(),useEffect(){},keepPreviousData:undefined,INSURANCE_PAGE_SIZE:20,fetchInsuranceRecords(){},useQuery:()=>({data:{rows:states.rows??rows,orders:orderData,listedOrderIds:states.listed??[],dayOrderIds:states.day??[]},isLoading:false,isError:false,refetch(){}}),
  useMutation:()=>({isPending:false,mutate(){}}),fetchAdminMe(){},useSiteLink:value=>value,hasAdminPermission:()=>false,
  InsuranceDetail:()=>null,InsuranceReminderDialog:()=>null,InsuranceExtraDays:()=>null,InsuranceSyncPending:()=>null,Empty:()=>null,Loader2:()=>null})
vm.runInContext(compile(hub.slice(hub.indexOf('const insuranceStatuses ='),hub.indexOf('function InsuranceDetail('))),context)
const panel=renderToStaticMarkup(context.InsurancePanel())
assert.equal(panel.match(/訂單 QA-0007<\/h4>/g).length,1)
assert.equal(panel.match(/訂單 QA-0008<\/h4>/g).length,1)
const position=text=>panel.indexOf(text)
assert.ok(position('QA 學員 1')<position('QA 學員 3')&&position('QA 學員 3')<position('訂單 QA-0008</h4>'))
// 實際畫面：選 12/14 只有未建名額與零學員列的訂單，仍列出摘要，不顯示空白提示。
const stateful=date=>{cursor=0;states[2]=date;return renderToStaticMarkup(context.InsurancePanel())}
context.Empty=({text})=>React.createElement('p',null,text)
// 伺服器已依日期篩選：12/14 本頁沒有學員列，全部頁有學員列的訂單為 7、8，當天沒有。
states.rows=[];states.listed=[7,8];states.day=[];orderData=orders
const unbuiltDay=stateful('2026-12-14')
assert.match(unbuiltDay,/訂單 QA-0007<\/h4>.*尚未建立學員資料的名額：2/)
assert.match(unbuiltDay,/訂單 QA-0009<\/h4>/)
assert.doesNotMatch(unbuiltDay,/QA 學員|訂單 QA-0008|找不到符合條件/)
states.listed=[]
orderData=[orders[1]]
assert.match(stateful('2026-12-14'),/訂單 QA-0009<\/h4>/)
assert.doesNotMatch(stateful(''),/訂單 QA-0009/,'未選日期時維持學員名單')
console.log('PASS line 1207 labels: plan-full vs closed, calendar count legend, insurance order grouping with skipped day and pending count')
