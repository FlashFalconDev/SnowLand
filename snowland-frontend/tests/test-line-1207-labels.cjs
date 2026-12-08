const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json'))
const React=req('react'),ts=req('typescript'),{renderToStaticMarkup}=req('react-dom/server')
const read=file=>fs.readFileSync(path.join(root,file),'utf8')
const compile=code=>ts.transpileModule(code,{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const load=file=>{const context=vm.createContext({React,exports:{},require:()=>React,Date});vm.runInContext(compile(read(file)),context);return context.exports}

// 前台：圖例只解釋日期格顯示的那個阻擋原因，不對整日下結論。
const Legend=load('src/components/booking/DateStatusLegend.tsx').default
const legend=reasons=>renderToStaticMarkup(React.createElement(Legend,{reasons,t:key=>key}))
const full={'2026-12-13':{code:'full'}},closed={'2026-12-14':{code:'closed'}}
assert.match(legend(full),/已滿.*所選方案這天可預約的時段，名額不足以接受這次預約的人數（部分時段可能是其他原因不開放）/)
assert.doesNotMatch(legend(full),/停售/)
assert.match(legend(closed),/停售.*這天不開放預約此方案/)
assert.doesNotMatch(legend(closed),/已滿/)
assert.match(legend({...full,...closed}),/已滿.*停售/)
assert.equal(legend({'2026-12-07':{code:'started'}}),'')
assert.equal(legend(undefined),'')
assert.doesNotMatch(legend({...full,...closed}),/名額賣完|當天名額已滿/,'首個阻擋原因不代表整日')
assert.match(read('src/pages/BookingFlowPage.tsx'),/<DateStatusLegend reasons=\{dateInfo\?\.unavailable_dates\} t=\{t\} \/>/)
const locale=read('src/utils/siteLocale.ts')
for(const key of ['日期標示說明','所選方案這天可預約的時段，名額不足以接受這次預約的人數（部分時段可能是其他原因不開放）。','這天不開放預約此方案。'])
  assert.ok(locale.includes(`'${key}': { en:`),`缺少翻譯：${key}`)
assert.match(locale,/do not have enough places for the number of people in this booking/)
assert.match(locale,/残席が今回の予約人数に足りません/)
assert.match(locale,/some slots may be unavailable for other reasons/)
assert.match(locale,/一部の時間帯は別の理由で受け付けていない場合があります/)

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
const {groupInsuranceRows,insuranceGapRanges,InsuranceOrderHeader,insuranceDayRecords}=calendar
const row=(id,extra={})=>({id,member_name:`QA 學員 ${id}`,order_id:7,sn:'QA-0007',order_number:'QA-ORDER-7',campus_name:'QA 校區',
  course_dates:['2026-12-13','2026-12-15'],order_course_dates:['2026-12-13','2026-12-15'],order_pending_count:1,
  insurance_completed_at:id===1?'2026-12-01':null,insurance_processing_status:'pending',insurance_premium_amount:null,insurance_premium_currency:'',
  waiver_completed_at:null,waiver_requires_resign:false,can_remind:false,can_mark_complete:false,...extra})
const other=row(2,{order_id:8,sn:'QA-0008',course_dates:['2026-12-13'],order_course_dates:['2026-12-13']})
const rows=[row(1),other,row(3)]
const plain=value=>JSON.parse(JSON.stringify(value))
assert.deepEqual(plain(groupInsuranceRows(rows).map(group=>group.rows.map(item=>item.id))),[[1,3],[2]])
assert.equal(insuranceDayRecords(rows,'2026-12-14').length,0)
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

// 實際保險名單：交錯的資料會依訂單相鄰並各有一個標題。
const hub=read('src/admin/pages/OperationsHubPage.tsx')
let cursor=0;const states=[]
const context=vm.createContext({React,exports:{},cardClass:'',inputClass:'',...calendar,InsuranceCalendar:()=>null,
  useQueryClient:()=>({invalidateQueries(){}}),useNotification:()=>({success(){},error(){}}),
  useState:initial=>{const slot=cursor++;if(!(slot in states))states[slot]=initial;return[states[slot],value=>states[slot]=value]},
  useMemo:callback=>callback(),useQuery:()=>({data:{rows},isLoading:false,isError:false,refetch(){}}),
  useMutation:()=>({isPending:false,mutate(){}}),fetchAdminMe(){},useSiteLink:value=>value,hasAdminPermission:()=>false,
  InsuranceDetail:()=>null,InsuranceReminderDialog:()=>null,Empty:()=>null,Loader2:()=>null})
vm.runInContext(compile(hub.slice(hub.indexOf('const insuranceStatuses ='),hub.indexOf('function InsuranceDetail('))),context)
const panel=renderToStaticMarkup(context.InsurancePanel())
assert.equal(panel.match(/訂單 QA-0007<\/h4>/g).length,1)
assert.equal(panel.match(/訂單 QA-0008<\/h4>/g).length,1)
const position=text=>panel.indexOf(text)
assert.ok(position('QA 學員 1')<position('QA 學員 3')&&position('QA 學員 3')<position('訂單 QA-0008</h4>'))
console.log('PASS line 1207 labels: plan-full vs closed, calendar count legend, insurance order grouping with skipped day and pending count')
