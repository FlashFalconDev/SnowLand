// Admin insurance and member lists ask the server for one page at a time.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),ts=req('typescript')
const compile=source=>ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
function load(file){
  const calls=[],replies=[]
  const adminApi={get:async(url,config)=>{calls.push({url,params:config?.params});return replies.shift()}}
  const context=vm.createContext({exports:{},require:name=>{if(name==='./axios')return{default:adminApi};throw Error(name)}})
  vm.runInContext(compile(fs.readFileSync(path.join(root,'src/admin/api',file),'utf8')),context)
  return{api:context.exports,calls,replies}
}
;(async()=>{
  const ops=load('operations.ts')
  const query={status:'all',includeIneligible:false,processingStatus:'all',courseDate:'',search:'  ',page:3}
  assert.deepEqual(JSON.parse(JSON.stringify(ops.api.insuranceRecordParams(query))),{status:'all',page:3,page_size:20})
  assert.deepEqual(JSON.parse(JSON.stringify(ops.api.insuranceRecordParams({...query,includeIneligible:true,processingStatus:'insured',courseDate:'2026-12-20',search:' QA '}))),
    {status:'all',include_ineligible:'1',processing_status:'insured',course_date:'2026-12-20',search:'QA',page:3,page_size:20})
  ops.replies.push({data:{list:[{id:1}],total:41,page:3,total_pages:3,base_total:50,calendar:{'2026-12-20':{total:1}},insurance_eligibility_enabled:true}})
  const page=await ops.api.fetchInsuranceRecords(query)
  assert.equal(ops.calls[0].url,'/insurance-records/');assert.equal(ops.calls[0].params.page_size,20)
  assert.deepEqual({total:page.total,page:page.page,totalPages:page.totalPages,baseTotal:page.baseTotal,eligibilityEnabled:page.eligibilityEnabled},
    {total:41,page:3,totalPages:3,baseTotal:50,eligibilityEnabled:true})
  assert.equal(page.calendar['2026-12-20'].total,1)

  const customers=load('customers.ts')
  customers.replies.push({data:{list:[{id:7}],total:45,page:2,total_pages:3}},{data:{list:[{id:9,name:'QA',email:'qa@example.test'}],total:1}})
  const result=await customers.api.fetchCustomers({loyalty:true,search:' qa ',page:2})
  assert.deepEqual(JSON.parse(JSON.stringify(customers.calls[0].params)),{workflow:'loyalty',search:'qa',page:2,page_size:20})
  assert.deepEqual({total:result.total,page:result.page,totalPages:result.totalPages,ids:result.list.map(row=>row.id)},{total:45,page:2,totalPages:3,ids:[7]})
  const targets=await customers.api.fetchCustomerMergeTargets()
  assert.deepEqual(JSON.parse(JSON.stringify(customers.calls[1].params)),{view:'merge_targets'})
  assert.equal(targets[0].id,9)

  // The pages render server results directly instead of slicing a full list in the browser.
  const hub=fs.readFileSync(path.join(root,'src/admin/pages/OperationsHubPage.tsx'),'utf8')
  const panel=hub.slice(hub.indexOf('function InsurancePanel('),hub.indexOf('function PreCourseAnswerSummary('))
  assert.match(panel,/queryKey: \['admin', 'insurance-records', query\]/)
  assert.doesNotMatch(panel,/\.slice\(\(currentPage - 1\) \* pageSize/)
  // A server error message (e.g. paging_required for stale tabs) replaces the generic text.
  assert.match(panel,/role="alert"[^>]*>\{insuranceListError\(error\)\}<button[^>]*onClick=\{\(\) => refetch\(\)\}>重新載入<\/button>/)
  const helper=hub.slice(hub.indexOf('function insuranceListError('),hub.indexOf('function PreCourseAnswerSummary('))
  const describe=vm.runInNewContext(`(${compile(helper).replace(/^\s*function insuranceListError/m,'function')})`)
  assert.equal(describe({response:{status:400,data:{code:400,msg:'系統已更新，請重新整理頁面',error:'paging_required'}}}),'系統已更新，請重新整理頁面')
  assert.equal(describe({message:'timeout of 15000ms exceeded'}),'資料載入失敗，請稍後重試。')
  assert.equal(describe({response:{status:500,data:'<html>'}}),'資料載入失敗，請稍後重試。')
  const members=fs.readFileSync(path.join(root,'src/admin/pages/CustomersPage.tsx'),'utf8')
  assert.match(members,/fetchCustomers\(\{ loyalty, search: appliedSearch, page \}\)/)
  assert.match(members,/fetchCustomerMergeTargets/)
  // These list queries must not add load on their own: no retry, refocus/reconnect refetch or polling.
  const noAuto=/retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, refetchInterval: false,/g
  assert.equal((panel.match(noAuto)||[]).length,1)
  assert.equal((members.match(noAuto)||[]).length,3)
  assert.doesNotMatch(panel+members,/setInterval/)
  // Typing a search on page 2+ sends one request: page resets inside the debounce, not on every keystroke.
  assert.match(panel,/setTimeout\(\(\) => \{ setAppliedSearch\(next\); setPage\(1\); setExpandedId\(null\) \}, 300\)/)
  assert.match(panel,/onChange=\{event => setSearch\(event\.target\.value\)\}/)
  assert.match(members,/setTimeout\(\(\) => \{ setAppliedSearch\(next\); setPage\(1\) \}, 300\)/)
  assert.match(members,/onChange=\{\(e\) => setSearch\(e\.target\.value\)\}/)
  // Merge targets load only when the drawer can offer the merge action.
  assert.match(members,/enabled: canMerge && !!viewing && viewing\.is_active === true && !viewing\.is_manager && !viewing\.is_coach,/)
  console.log('PASS admin list paging: insurance/member requests carry page, page_size and server filters; pages render server pages without auto retry or refetch')
})().catch(error=>{console.error(error);process.exit(1)})
