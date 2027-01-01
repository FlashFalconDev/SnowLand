const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const vm = require('node:vm')
const root = path.resolve(__dirname, '..')
const localRequire = Module.createRequire(path.join(root, 'package.json'))
const React = localRequire('react'), ts = localRequire('typescript')
const { renderToStaticMarkup } = localRequire('react-dom/server')
const source = fs.readFileSync(path.join(root, 'src/admin/pages/OperationsHubPage.tsx'), 'utf8')
const compile = code => ts.transpileModule(code, { fileName:'insurance.tsx', compilerOptions:{ jsx:ts.JsxEmit.React, module:ts.ModuleKind.CommonJS, target:ts.ScriptTarget.ES2020 } }).outputText
const row = { id:95, can_mark_complete:true, insurance_processing_status:'pending', insurance_premium_amount:null,
  insurance_premium_currency:'', insurance_processing_updated_at:null, insurance_data:{full_name:'QA原學員'}, member_email:'', waiver_signature:'QA原簽名', waiver_requires_resign:true,
  course_dates:['2027-01-05','2027-01-08'] }
function render(states, editable=true, processing, overrides={}) {
  let index=0, mutation
  const calls=[]
  const record={...row,can_mark_complete:editable,...(processing===undefined?{}:{can_process_insurance:processing}),...overrides}
  const context=vm.createContext({ React, Date, Number, Object, inputClass:'', insuranceIdTypes:{}, insuranceIdLocked:'QA locked',
    useQueryClient:()=>({invalidateQueries(){}}), useNotification:()=>({success(){},error(){}}),
    useQuery:()=>({data:record,isLoading:false,isError:false}),
    useState:initial=>[states ? states[index++] : initial,()=>{}],
    useMutation:options=>{mutation=options;return {isPending:false,mutate(){}}},
    useInsuranceRequestKey:()=>({forPayload:()=>'qa-request-key'}),
    saveInsuranceProcessing:async (...args)=>calls.push(args),
    Field:({label,children})=>React.createElement('label',null,label,children),
    insuranceIdHints:[],
  })
  vm.runInContext(compile(source.slice(source.indexOf('const insuranceStatuses ='),source.indexOf('function InsurancePanel'))),context)
  vm.runInContext(compile(source.slice(source.indexOf('function PreCourseAnswerSummary('),source.indexOf('function Empty('))),context)
  const tree=states ? context.InsuranceProcessingForm({row:record}) : React.createElement(context.InsuranceDetail,{id:95})
  const html=renderToStaticMarkup(tree)
  return {html,calls,save:()=>mutation.mutationFn()}
}
async function main(){
  const readonly=render(null,false)
  assert.doesNotMatch(readonly.html,/投保作業回報|儲存投保進度/)
  assert.match(readonly.html,/QA原學員/)
  assert.match(readonly.html,/課程或聲明書已更新，請會員重新簽署/)
  assert.match(readonly.html,/舊簽名不代表已同意新版課程/)
  const assistant=render(null,false,true)
  assert.match(assistant.html,/投保作業回報|儲存投保進度/)
  assert.match(assistant.html,/適用上課日：2027-01-05、2027-01-08/)
  assert.match(assistant.html,/同一筆學員紀錄的各個上課日共用這個進度，其他課程組各自回報/)
  assert.match(render(null,false,true,{course_dates:[]}).html,/適用上課日：無上課日/)
  assert.doesNotMatch(assistant.html,/加保日/)
  const insuredDays=render(null,false,true,{order_extra_days:[{date:'2027-01-06',note:''},{date:'2027-01-08',note:'與目前上課日重疊，請核對'}]})
  assert.match(insuredDays.html,/加保日：2027-01-06、2027-01-08（與目前上課日重疊，請核對）/)
  assert.match(assistant.html,/QA原學員/)
  assert.doesNotMatch(assistant.html,/<option value="ineligible"/)
  assert.doesNotMatch(render(null,true,false).html,/投保作業回報|儲存投保進度/)
  const retained=render(['checking','','',false,''],true,true,{
    premium_policy:{enabled:true,can_edit:false,retained_deduction:true},
  })
  assert.match(retained.html,/帳本仍有此學員未沖正的扣款/)
  assert.match(retained.html,/<input[^>]*type="number"[^>]*disabled=""/)
  assert.doesNotMatch(retained.html,/<button[^>]* disabled=""/)
  const valid=render(['processing','350.50','JPY',false])
  assert.doesNotMatch(valid.html,/<button[^>]* disabled=""/)
  await valid.save()
  assert.deepEqual(Object.keys(valid.calls[0][1]).sort(),['confirm_insured','currency','expected_updated_at','premium_amount','status'])
  assert.equal(valid.calls[0][1].premium_amount,'350.50')
  assert.equal(valid.calls[0][1].currency,'JPY')
  for(const states of [['insured','','',false],['checking','0','',false],['checking','','A',false],['checking','-1','TWD',false],['pending','','',false]]){
    assert.match(render(states).html,/<button[^>]* disabled=""/)
  }
  const confirmed=render(['insured','','',true])
  assert.doesNotMatch(confirmed.html,/<button[^>]* disabled=""/)
  assert.match(confirmed.html,/我已在保險公司完成投保/)
  await confirmed.save()
  assert.equal(confirmed.calls[0][1].premium_amount,null)
  assert.equal(confirmed.calls[0][1].confirm_insured,true)
  const [savedId, savedReport] = confirmed.calls[0]
  assert.equal(savedId, row.id)
  const reopened = render(null, false, true, {
    id: savedId,
    insurance_processing_status: savedReport.status,
    insurance_processing_updated_at: '2027-01-01T00:00:00Z',
  })
  assert.match(reopened.html, /<option value="insured" selected="">已投保完成/)
  assert.match(reopened.html, /適用上課日：2027-01-05、2027-01-08/)
  assert.doesNotMatch(reopened.html, /我已在保險公司完成投保，本次僅記錄結果/)
  assert.deepEqual(reopened.calls, [])
  const marking=render(['ineligible','99','TWD',false],true,true,{
    insurance_eligibility:{can_mark:true,can_restore:false},
    insurance_premium_amount:'15.50', insurance_premium_currency:'JPY',
    premium_policy:{enabled:true,can_edit:true,currency:'JPY',correction_required:true},
  })
  assert.match(marking.html,/<option value="ineligible" selected="">不符投保資格/)
  assert.match(marking.html,/<input[^>]* type="number"[^>]* disabled=""[^>]* value="15.50"/)
  assert.doesNotMatch(marking.html,/<button[^>]* disabled=""/)
  await marking.save()
  assert.equal(marking.calls[0][1].status,'ineligible')
  assert.equal(marking.calls[0][1].premium_amount,null)
  assert.equal(marking.calls[0][1].currency,'')
  assert.equal(marking.calls[0][1].idempotency_key,undefined)
  assert.doesNotMatch(marking.html,/更正原因|儲存後將/)
  assert.doesNotMatch(render(null,true,true,{insurance_processing_status:'insured',
    insurance_eligibility:{can_mark:false,can_restore:false}}).html,/<option value="ineligible"/)
  const ineligible={insurance_processing_status:'ineligible',insurance_eligibility:{can_mark:false,can_restore:true}}
  const chargedIneligible={...ineligible,insurance_premium_amount:'15.50',insurance_premium_currency:'JPY',
    premium_policy:{enabled:true,can_edit:true,currency:'JPY',has_unreversed_deduction:true,correction_required:true}}
  const restoring=render(['checking','99','JPY',false,''],true,true,chargedIneligible)
  assert.match(restoring.html,/<option value="checking" selected="">對資料中/)
  assert.doesNotMatch(restoring.html,/<option value="(?:pending|processing|insured)"/)
  assert.match(restoring.html,/<input[^>]* type="number"[^>]* disabled=""[^>]* value="15.50"/)
  assert.doesNotMatch(restoring.html,/<button[^>]* disabled=""/)
  await restoring.save()
  assert.equal(restoring.calls[0][1].status,'checking')
  assert.equal(restoring.calls[0][1].premium_amount,'15.50')
  assert.equal(restoring.calls[0][1].idempotency_key,undefined)
  assert.match(render(null,false,false,chargedIneligible).html,/需由財務確認是否沖正/)
  assert.doesNotMatch(render(null,true,true,ineligible).html,/需由財務確認是否沖正/)
  assert.doesNotMatch(render(null,false,true,{...ineligible,insurance_eligibility:{can_mark:false,can_restore:false}})
    .html,/儲存投保進度/)
  assert.match(render(null,true,true,{insurance_processing_status:'unknown'}).html,/待行政確認/)
  const legacy={insurance_premium_amount:'15.50',insurance_premium_currency:'JPY',
    premium_policy:{enabled:true,can_edit:true,currency:'JPY',legacy_premium:true}}
  const fullCharge=/將以新金額全額扣款，不會只扣差額/
  const changedLegacy=render(['checking','20','JPY',false,''],true,true,legacy)
  assert.match(changedLegacy.html,fullCharge)
  await changedLegacy.save()
  assert.equal(changedLegacy.calls[0][1].premium_amount,'20')
  assert.equal(changedLegacy.calls[0][1].idempotency_key,'qa-request-key')
  assert.doesNotMatch(render(['checking','15.5','JPY',false,''],true,true,legacy).html,fullCharge)
  assert.doesNotMatch(render(['checking','0','JPY',false,''],true,true,legacy).html,fullCharge)
  const ruleExcluded = {
    insurance_qualification: {status:'ineligible', reason:'non_resident', label:'不投保：非台灣居民'},
    insurance_document: {version:1, can_correct:false, locked:false},
  }
  const excluded = render(null,true,true,ruleExcluded).html
  assert.match(excluded,/投保資格：不投保：非台灣居民/)
  assert.match(excluded,/<button[^>]*disabled=""[^>]*title="不投保：非台灣居民"[^>]*>複製證件號碼/)
  assert.match(excluded,/<input[^>]*type="number"[^>]*disabled=""/)
  assert.match(excluded,/<button[^>]*type="submit"[^>]*disabled=""[^>]*>儲存投保進度/)
  assert.doesNotMatch(excluded,/<option value="insured"/)
  assert.match(source,/insuranceBlocked\(row\) && <button disabled title=\{row\.insurance_qualification\?\.label\}[^>]*>標記學員投保資料已確認/)
  const review = render(null,true,true,{insurance_qualification:{status:'review',reason:'missing_lesson_date',label:'待核對'}}).html
  assert.match(review,/投保資格：待核對/)
  assert.doesNotMatch(review,/<option value="insured"/)
  // 2B：已投保完成／保費不能操作時，畫面要直接寫出原因（沿用既有旗標與優先序）
  const reason = overrides => render(null,true,true,overrides).html
  assert.match(excluded,/無法選「已投保完成」：不符投保資格（非台灣居民）/)
  assert.match(reason({insurance_qualification:{status:'ineligible',reason:'under_15',label:'不投保：未滿 15 歲'}}),/不符投保資格（未滿 15 歲）/)
  assert.match(reason({insurance_qualification:{status:'review',reason:'needs_manual_review',label:'資格需人工核對（已有投保紀錄）'}}),/無法選「已投保完成」：資格待核對：已有投保紀錄/)
  const cutoff = reason({insurance_cutoff_error:'已超過加保截止時間，無法新增保險。',insurance_id_needs_review:true})
  assert.match(cutoff,/無法選「已投保完成」：已過加保截止/)
  assert.doesNotMatch(cutoff,/證件待核對：請先補齊/)
  const idReview = reason({insurance_id_needs_review:true,insurance_qualification:{status:'review',reason:'residency_unknown',label:'待核對'}})
  assert.match(idReview,/無法選「已投保完成」：證件待核對/)
  assert.doesNotMatch(idReview,/資格待核對：缺少出生日期/)
  assert.match(review,/無法選「已投保完成」：資格待核對：缺少出生日期或上課日/)
  const noPermission = reason({premium_policy:{enabled:true,can_edit:false,currency:'TWD'}})
  assert.match(noPermission,/無法登錄投保金額：無保費扣款權限/)
  assert.doesNotMatch(noPermission,/無法選「已投保完成」/)
  assert.match(reason({premium_policy:{enabled:false,can_edit:false,currency:'TWD'}}),/無法登錄投保金額：保費帳本已停用/)
  assert.doesNotMatch(reason({premium_policy:{enabled:true,can_edit:true,currency:'TWD'}}),/無法登錄投保金額|無法選「已投保完成」/)
  assert.doesNotMatch(reason({insurance_processing_status:'insured'}),/無法選「已投保完成」/)
  console.log('PASS insurance form: permissions, legal status options, preservation of saved premiums, restore and fallback')
}
main().catch(error=>{console.error(error);process.exitCode=1})
