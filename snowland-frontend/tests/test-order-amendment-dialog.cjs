const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm'),crypto=require('node:crypto').webcrypto
const root=path.resolve(__dirname,'..'),localRequire=Module.createRequire(path.join(root,'package.json'))
const React=localRequire('react'),ts=localRequire('typescript')
const compiled=ts.transpileModule(fs.readFileSync(path.join(root,'src/admin/components/OrderAmendmentDialog.tsx'),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React,target:ts.ScriptTarget.ES2020}}).outputText
const coverageExports={}
vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(root,'src/admin/components/OriginalEquipmentCoverageFields.tsx'),'utf8'),
  {compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText,{React,exports:coverageExports})
const item={reservation_id:1,resort:'QA',course_type:'QA課程',number_of_people:1,members:[{id:4,name:'原學員'}],templates:[],coaches:[],equipment_slots:[]}
const quote={quote_token:'signed',previous_total:9500,new_total:11500,difference_amount:2000,items:[{waiver_resign_count:2,insurance_recheck_count:1}]}
const draft={reservation_id:1,number_of_people:2,ability_level_counts:{no_exp:2},retained_member_ids:[4],courses:[]}
function harness(initial,items=[item],paymentsHref,{canNegotiate=false,eligible=false,splitPurchaseBlock}={}){
  const state=[...initial],refs=[],calls=[],seenQueries=[];let si=0,ri=0,fail,nextQuote=quote
  const api={fetchOrderAmendmentOptions:async()=>({items:[item]}),previewOrderAmendment:async(...args)=>{calls.push(['preview',...args]);return nextQuote},confirmOrderAmendment:async(...args)=>{calls.push(['confirm',...args]);if(fail)throw fail;return {version:2,new_total:11500,balance_amount:2000,notice:'尚未收退款'}}}
  api.previewPartialCancellation = async (id, input) => {
    calls.push(['partial-quote', id, input])
    const refund = input.refund_amount ?? 9500
    return {quote_token:'partial-signed',lesson_count:1,target_amount:9500,default_refund_amount:9500,refund_amount:refund,
      max_refund_amount:9500,native_refund_amount:refund,original_received:15500,new_total:6000,currency:'TWD',
      remaining_groups:[{id:2,amount:6000}],insurance_review_required:true,refund_allowed:true}
  }
  api.confirmPartialCancellation = async (id, input) => {
    calls.push(['partial-confirm', id, input]);return {version:3,new_total:6000,balance_amount:-input.refund_amount,notice:'QA'}
  }
  const hooks={useEffect(){},useState(initialValue){const i=si++;if(!(i in state))state[i]=typeof initialValue==='function'?initialValue():initialValue;return [state[i],value=>state[i]=typeof value==='function'?value(state[i]):value]},useRef(value){const i=ri++;return refs[i]||(refs[i]={current:value})}}
  const context=vm.createContext({React,crypto,exports:{},require(name){
    if (name==='react-router-dom') return {Link:({to,...props})=>React.createElement('a',{...props,href:to})}
    if (name.includes('settlementPreview')) return require('./helpers/settlement-harness.cjs')
    if (name.includes('AmendmentNoticeStatus')) return {default:()=>null}
    if (name.includes('AmendmentPriceBreakdown')) return {default:()=>null,signedMoney:amount=>`${amount>0?'+':''}${amount}`}
    if (name.includes('OriginalEquipmentCoverageFields')) return coverageExports
    if (name==='react') return hooks
    if (name==='@tanstack/react-query') return {useQuery:()=>({data:{items,negotiated_difference_available:eligible,split_purchase_blocked_reason:splitPurchaseBlock},isLoading:false}),useQueries:({queries})=>{seenQueries.length=0;seenQueries.push(...queries);return []},useQueryClient:()=>({invalidateQueries(){}})}
    return api
  }})
  vm.runInContext(compiled,context)
  function render(){si=0;ri=0;return context.exports.default({orderId:42,onClose(){},paymentsHref,canNegotiate})}
  function find(node,predicate){if(!node||typeof node!=='object')return null;if(predicate(node))return node;for(const child of React.Children.toArray(node.props?.children)){const found=find(child,predicate);if(found)return found}return null}
  const button=name=>find(render(),node=>node.type==='button'&&node.props.children===name)
  return {state,calls,refs,seenQueries,render,find,button,setFailure(value){fail=value},setQuote(value){nextQuote=value}}
}
async function main(){
  const blocked=harness([],[{...item,blocked_reason:'此課程已結束或取消，不能直接修改'}])
  assert.match(localRequire('react-dom/server').renderToStaticMarkup(blocked.render()),/目前沒有可直接修改的課程/,'Explain the blocked reason visibly, not only inside an unselectable option')
  assert.equal(blocked.find(blocked.render(),node=>node.type==='select').props.disabled,true)
  const discount = harness([1, {...draft, discount_amount:0}])
  const discountInput = () => discount.find(discount.render(), node => node.type==='input' && node.props.inputMode==='numeric')
  assert.equal(discountInput().props.value, '')
  discountInput().props.onChange({target:{value:'01360'}})
  assert.equal(discountInput().props.value, '1360')
  assert.equal(discount.state[1].discount_amount, 1360)
  discountInput().props.onChange({target:{value:'13.60'}})
  assert.equal(discount.state[1].discount_amount, 1360)
  discountInput().props.onChange({target:{value:''}})
  assert.equal(discount.state[1].discount_amount, 0)
  assert.equal(discountInput().props.value, '')

  const states=[1,draft,quote,null,'QA原因',true,false,false,'',false]
  const course={booking_id:9,template_id:5,date:'2027-01-20',start_time:'09:00',end_time:'12:00',can_remove:true}
  const coverageItem={...item, courses:[course], discount_amount:0, addon_fee:1200,
    equipment_slots:[{id:7,name:'QA 協助'}], original_equipment_coverage_option:{blocked_reason:''}}
  const coverageState=[1,{...draft,number_of_people:1,ability_level_counts:{no_exp:1},courses:[course],discount_amount:0},null,null,'',false,false,false,'',false]
  const unauthorised=harness(coverageState,[coverageItem])
  assert.equal(unauthorised.find(unauthorised.render(),node=>node.type===coverageExports.default),null)
  const authorised=harness(coverageState,[coverageItem],undefined,{canNegotiate:true})
  const coveragePanel=()=>authorised.find(authorised.render(),node=>node.type===coverageExports.default)
  coveragePanel().props.onToggle(true)
  assert.equal(authorised.state[1].equipment,'purchaseAssistanceTime')
  assert.equal(authorised.button('預覽差額').props.disabled,true)
  assert.match(localRequire('react-dom/server').renderToStaticMarkup(authorised.render()),/請核對原折扣、原堂次、協助時段、憑據與原因/)
  coveragePanel().props.onChange({reference:' QA-原單 ',reason:' 已含這個時段 '})
  const slot=authorised.find(authorised.render(),node=>node.type==='select' &&
    React.Children.toArray(node.props.children).some(option=>option.props?.children==='QA 協助'))
  slot.props.onChange({target:{value:'7'}})
  await authorised.button('預覽差額').props.onClick()
  const sent=authorised.calls[0][2][0].original_equipment_coverage
  assert.deepEqual(JSON.parse(JSON.stringify(sent)),{booking_id:9,slot_id:7,reference:'QA-原單',reason:'已含這個時段'})
  coveragePanel().props.onChange({reason:'重新核對'})
  assert.equal(authorised.state[2],null)
  const splitPurchaseBlock='這張單拆過組，暫時不能在這裡換指定教練或買退裝備協助。已有裝備協助時段的拆組單也暫時不能更換雪場。請聯絡系統人員處理，其他修改可以照做。'
  const splitCoverage=harness(coverageState,[coverageItem],undefined,{canNegotiate:true,splitPurchaseBlock})
  assert.equal(splitCoverage.find(splitCoverage.render(),node=>node.type===coverageExports.default),null)
  const paidEquipment = {...draft, courses:[course], is_preferred_coach:true, preferred_coach_id:2,
    equipment:'purchaseAssistanceTime', equipment_assistance_time_slot_id:77}
  const paidUi = harness([1,paidEquipment], [{...item,courses:[course],equipment_purchase_locked:true}], undefined, {splitPurchaseBlock})
  const paidTree = paidUi.render()
  for (const value of ['2', 77, 'purchaseAssistanceTime']) {
    assert.equal(paidUi.find(paidTree, node=>node.type==='select'&&node.props.value===value).props.disabled,true)
  }
  assert.ok(paidUi.find(paidTree, node=>node.type==='p'&&node.props.children===splitPurchaseBlock))
  assert.equal(paidUi.button('新增一堂課').props.disabled,false)
  const freeUi = harness([1,{...draft,courses:[course]}], [{...item,courses:[course]}], undefined, {splitPurchaseBlock})
  assert.equal(freeUi.find(freeUi.render(),node=>node.type==='option'&&node.props.value==='purchaseAssistanceTime').props.disabled,true)
  assert.equal(freeUi.find(freeUi.render(),node=>node.type==='option'&&node.props.value==='ownWithoutAssistance').props.disabled,undefined)
  const days=harness([1,{...draft,courses:[course]},null,null,'',false,false,false,'',false],[{...item,courses:[course]}])
  days.button('新增一堂課').props.onClick()
  assert.equal(days.state[1].courses[1].booking_id,null)
  assert.equal(days.state[1].courses[1].date,'')
  // A lesson added in the editor has no booking id yet. Opening its template menu must not ask the server for prices
  // (it answers 400 and every loaded price tag would turn into "依試算").
  const selects=[]
  ;(function walk(node){if(!node||typeof node!=='object')return;if(node.type==='select'&&node.props.onFocus)selects.push(node);for(const child of React.Children.toArray(node.props?.children))walk(child)})(days.render())
  const templateSelects=selects.filter(node=>node.props.value===''||node.props.value===9||node.props.value===5)
  for(const node of templateSelects){node.props.onFocus();node.props.onMouseDown()}
  days.render()
  assert.ok(days.seenQueries.every(query=>!/\|templates\|$/.test(query.queryKey.at(-1))),'No price request for a lesson without a booking id: '+JSON.stringify(days.seenQueries.map(query=>query.queryKey.at(-1))))
  await days.button('預覽差額').props.onClick()
  assert.equal(days.calls.length,0)
  assert.match(days.state[8],/請填完每堂課/)
  days.button('移除這堂課').props.onClick()
  assert.equal(days.state[1].removed_booking_ids[0],9)
  assert.equal(days.button('移除這堂課').props.disabled,true,'At least one lesson must remain')
  const sourceItem = {...item, number_of_people:2, ability_level_counts:{no_exp:2}, courses:[course],
    members:[{id:4,name:'同名學員'},{id:5,name:'同名學員'}], lesson_source_token:'source-review',
    lesson_sources:[
      {logical_member_id:4,name:'同名學員',options:[{id:11, date:'2027-01-20', booking_id:9, original_reservation_id:1, original_member_id:4, name:'同名學員', masked_number:'••••••01'}]},
      {logical_member_id:5,name:'同名學員',options:[{id:12, date:'2027-01-21', booking_id:10, original_reservation_id:2, original_member_id:6, name:'同名學員', masked_number:'••••••02'}]},
    ]}
  const sourceUi = harness([1,{...draft,number_of_people:2,retained_member_ids:[4,5],courses:[course]},null,null,'',false,false,false,'',false],[sourceItem])
  sourceUi.button('新增一堂課').props.onClick()
  sourceUi.find(sourceUi.render(), node=>node.type==='input'&&node.props.type==='date'&&node.props.value==='').props.onChange({target:{value:'2027-01-22'}})
  assert.equal(sourceUi.button('預覽差額').props.disabled,true)
  assert.match(localRequire('react-dom/server').renderToStaticMarkup(sourceUi.render()),/尚待核對 2 位學員/)
  const sourceSelect = id=>sourceUi.find(sourceUi.render(), node=>node.type==='input'&&node.props.type==='radio'&&node.props.value===id)
  sourceSelect(11).props.onChange()
  assert.equal(sourceUi.button('預覽差額').props.disabled,true)
  assert.match(localRequire('react-dom/server').renderToStaticMarkup(sourceUi.render()),/尚待核對 1 位學員/)
  sourceSelect(12).props.onChange()
  assert.equal(sourceUi.button('預覽差額').props.disabled,false)
  await sourceUi.button('預覽差額').props.onClick()
  assert.deepEqual(Array.from(sourceUi.calls[0][2][0].courses[1].source_origin_ids),[11,12])
  assert.equal(sourceUi.calls[0][2][0].lesson_source_token,'source-review')
  assert.match(localRequire('react-dom/server').renderToStaticMarkup(sourceUi.render()),/原組 #2.*學員 #6 同名學員 ••••••02/)
  const paymentsHref='/qa/console/orders/payments?search=QA-42&include_test=1'
  const originalZero = {...item, is_preferred_coach:true, preferred_coach_id:7,
    can_charge_original_zero_coach_fee:true, coach_fee_known:true, courses:[course]}
  const zeroDraft = {...draft, is_preferred_coach:true, preferred_coach_id:7, courses:[course]}
  const zeroUi = harness([1,zeroDraft,null,null,'QA',false,false,false,'',false],[originalZero])
  const choice = () => zeroUi.find(zeroUi.render(), node => node.type==='label'
    && React.Children.toArray(node.props.children).some(child => child.props?.children==='這組原本沒有收指定教練費，這次要加收嗎？'))
  const chargeCheckbox = () => React.Children.toArray(choice().props.children)[0]
  assert.equal(chargeCheckbox().props.checked,false)
  await zeroUi.button('預覽差額').props.onClick()
  assert.equal(zeroUi.calls.at(-1)[2][0].charge_original_zero_coach_fee,undefined)
  chargeCheckbox().props.onChange({target:{checked:true}})
  assert.equal(zeroUi.button('確認保存修改').props.disabled,true)
  await zeroUi.button('預覽差額').props.onClick()
  assert.equal(zeroUi.calls.at(-1)[2][0].charge_original_zero_coach_fee,true)
  const staleSplitZeroUi = harness([1,{...zeroDraft,charge_original_zero_coach_fee:true}], [originalZero], undefined, {
    splitPurchaseBlock: '這張單拆過組，不能另收指定費。',
  })
  assert.doesNotMatch(localRequire('react-dom/server').renderToStaticMarkup(staleSplitZeroUi.render()),/這次要加收嗎/)
  await staleSplitZeroUi.button('預覽差額').props.onClick()
  assert.equal(staleSplitZeroUi.calls.at(-1)[2][0].charge_original_zero_coach_fee,undefined)
  const waivedUi = harness([1,zeroDraft,null,null,'',false,false,false,'',false],[
    {...originalZero, waived_coach_fee_template_ids:[5]},
  ])
  assert.doesNotMatch(localRequire('react-dom/server').renderToStaticMarkup(waivedUi.render()),/這次要加收嗎/)
  const paymentsLink=/<a [^>]*href="\/qa\/console\/orders\/payments\?search=QA-42&amp;include_test=1"[^>]*>前往對帳與差額<\/a>/
  let ui=harness(states,[item],paymentsHref)
  const previewHtml=localRequire('react-dom/server').renderToStaticMarkup(ui.render())
  assert.match(previewHtml,/<h2 id="amendment-title"[^>]*>修改課程與試算差額<\/h2>/)
  assert.match(previewHtml,/舊簽署留底/)
  assert.match(previewHtml,/本次須重新簽署：2 位；投保重新核對：1 位/)
  const nativeQuote={...quote,settlement:{currency:'JPY',rate:'4.50000000',previous_total:42750,new_total:51750,difference_amount:9000,balance_amount:9000}}
  const nativeUi=harness([1,draft,nativeQuote,null,'QA原因',true,false,false,'',false])
  const nativeHtml=localRequire('react-dom/server').renderToStaticMarkup(nativeUi.render())
  assert.match(nativeHtml,/JPY ¥ 51,750/)
  assert.match(nativeHtml,/JPY ¥ 9,000/)
  assert.match(nativeHtml,/台幣計價基準/)

  const renderMarkup=localRequire('react-dom/server').renderToStaticMarkup
  const half = {id: 5, name: '雙板原半天', is_active: true, duration_hours: 3, course_type_id: 30,
    course_type_name: '半天3H', course_category_name: '雙板', sessions: []}
  const full = {id: 6, name: '全天方案', is_active: true, duration_hours: 5, course_type_id: 20,
    course_type_name: '全天5H', course_category_name: '雙板',
    sessions: [{start_time: '08:30', end_time: '14:30'}]}
  const flexible = {...full, id: 7, sessions: [], duration_hours: 6, course_category_name: undefined}
  const original = {...course, template_id: 5, template_name: half.name, template_duration_hours: 3, course_category_name: '雙板'}
  const upgradeItem = {...item, courses: [original], templates: [full, flexible, half,
    {...full, id: 8}, {...full, id: 9, course_category_name: '單板'},
    {...flexible, id: 10, is_active: false}], course_type_id: 30, ability_level_counts: {no_exp: 1}}
  const upgrade = harness([], [upgradeItem])
  upgrade.find(upgrade.render(), node => node.type === 'select').props.onChange({target: {value: '1'}})
  const templates = () => upgrade.find(upgrade.render(), node => node.type === 'select' && typeof node.props.value === 'number' && node.props.value !== 1)
  const rendered = renderMarkup(upgrade.render())
  assert.ok(rendered.indexOf('<optgroup label="半天3H">') < rendered.indexOf('<optgroup label="全天5H">'))
  assert.match(rendered, /原課程模板：雙板原半天・3小時/)
  assert.match(rendered, /<option value="5" selected="">雙板原半天・3小時<\/option>/)
  assert.match(rendered, /<option value="6">雙板・全天方案・5小時 #6<\/option>/)
  assert.match(rendered, /<option value="8">雙板・全天方案・5小時 #8<\/option>/)
  assert.match(rendered, /<option value="9">單板・全天方案・5小時<\/option>/)
  assert.match(rendered, /<option value="7">板類待核對・全天方案・6小時<\/option>/)
  templates().props.onChange({target: {value: '7'}})
  assert.equal(upgrade.state[1].courses[0].end_time, '15:00')
  templates().props.onChange({target: {value: '6'}})
  assert.equal(upgrade.state[1].courses[0].date, course.date)
  assert.equal(upgrade.state[1].courses[0].start_time, '08:30')
  assert.equal(upgrade.state[1].courses[0].end_time, '14:30')
  upgrade.find(upgrade.render(), node => node.type === 'input' && node.props.value === '14:30').props.onChange({target: {value: '15:30'}})
  assert.equal(upgrade.state[1].courses[0].end_time, '15:30')

  const conflictDetails = [{lesson_number: 2, date: '2027-01-20', start_time: '09:00:00', end_time: '12:00:00',
    reason_codes: ['other_booking', 'staff_link_hold']}]
  const clash = {message: '原教練與其他課程衝突', blocked: true, candidates: [{id: 22, name: '可排教練'}],
    coach_conflicts: conflictDetails}
  const quoteWithCoach = coach_availability => ({...quote, items: [{...quote.items[0], coach_availability}]})
  upgrade.setQuote(quoteWithCoach(clash))
  await upgrade.button('預覽差額').props.onClick()
  upgrade.state[4] = 'QA改全天'
  upgrade.state[5] = true
  const clashMarkup = renderMarkup(upgrade.render())
  assert.match(clashMarkup, /原教練與其他課程衝突[\s\S]*可排候補教練.*可排教練/)
  assert.match(clashMarkup, /第 2 堂｜2027-01-20 09:00–12:00｜教練已有其他課程、代客保留時段/)
  const confirmClash = harness(states)
  confirmClash.setFailure({response: {status: 409, data: {
    detail: '時段已被占用', coach_conflicts: conflictDetails,
  }}})
  await confirmClash.button('確認保存修改').props.onClick()
  assert.match(renderMarkup(confirmClash.render()), /第 2 堂｜2027-01-20 09:00–12:00｜教練已有其他課程、代客保留時段/)
  assert.equal(confirmClash.button('確認保存修改').props.disabled, true)
  assert.equal(upgrade.button('確認保存修改').props.disabled, true)
  await upgrade.button('確認保存修改').props.onClick()
  assert.equal(upgrade.calls.length, 1)
  upgrade.setQuote(quoteWithCoach({message: '已選候補教練', blocked: false, candidates: [], selected_coach_id: 22}))
  const replacement = upgrade.find(upgrade.render(), node => node.type === 'select' &&
    React.Children.toArray(node.props.children).some(child => child.props?.value === 22))
  await replacement.props.onChange({target: {value: '22'}})
  assert.equal(upgrade.calls[1][2][0].replacement_coach_id, 22)
  assert.match(renderMarkup(upgrade.render()), /已選候補教練/)
  const zeroReplacement = harness(
    [1,{...zeroDraft,charge_original_zero_coach_fee:true},quoteWithCoach(clash)],
    [originalZero],
  )
  const chooseZeroReplacement = zeroReplacement.find(zeroReplacement.render(), node => node.type === 'select' &&
    React.Children.toArray(node.props.children).some(child => child.props?.value === 22))
  await chooseZeroReplacement.props.onChange({target: {value: '22'}})
  assert.equal(zeroReplacement.calls.length, 1)
  const firstReplacementDraft = zeroReplacement.calls[0][2][0]
  assert.equal(firstReplacementDraft.replacement_coach_id, 22)
  assert.equal(firstReplacementDraft.charge_original_zero_coach_fee, undefined)
  upgrade.state[5] = true
  assert.equal(upgrade.button('確認保存修改').props.disabled, false)
  upgrade.setQuote(quoteWithCoach({message: '該時段無教練可排', blocked: true, candidates: []}))
  await upgrade.button('預覽差額').props.onClick()
  upgrade.state[5] = true
  assert.match(renderMarkup(upgrade.render()), /該時段無教練可排/)
  assert.equal(upgrade.button('確認保存修改').props.disabled, true)

  const coachItem={...item,courses:[course],is_preferred_coach:false,preferred_coach_id:null,
    ability_level_counts:{no_exp:1},coaches:[{id:7,name:'QA教練',customer_selectable:true}]}
  const coachUi=harness([], [coachItem])
  coachUi.find(coachUi.render(),node=>node.type==='select').props.onChange({target:{value:'1'}})
  const coachSelect=coachUi.find(coachUi.render(),node=>node.type==='select'&&node.props.value==='none')
  coachSelect.props.onChange({target:{value:'7'}})
  const feeCheckbox=()=>coachUi.find(coachUi.render(),node=>node.type==='label'&&node.props.children?.[1]?.props?.children?.[0]==='另計指定教練費差額 ').props.children[0]
  assert.equal(feeCheckbox().props.checked,false)
  const preserve={...quote,previous_total:21915,new_total:21915,difference_amount:0,
    preserved_balances:[{amount:-1000,currency:'TWD'}],items:[{...quote.items[0],price_mode:'preserve'}]}
  coachUi.setQuote(preserve)
  await coachUi.button('預覽差額').props.onClick()
  assert.equal(coachUi.calls[0][2][0].reprice_coach_fee,false)
  assert.match(renderMarkup(coachUi.render()),/沿用原應收，本次價差 NT\$0/)
  assert.match(renderMarkup(coachUi.render()),/原有差額仍待處理.*待退款 NT\$ 1,000/)
  feeCheckbox().props.onChange({target:{checked:true}})
  assert.equal(coachUi.state[2],null)
  coachUi.setQuote({...preserve,quote_token:'new-signed',new_total:23315,difference_amount:1400,preserved_balances:undefined,
    items:[{...preserve.items[0],price_mode:'coach_fee',coach_fee_change:{previous_fee:0,new_fee:1400,difference_amount:1400}}]})
  await coachUi.button('預覽差額').props.onClick()
  assert.equal(coachUi.calls[1][2][0].reprice_coach_fee,true)
  assert.match(renderMarkup(coachUi.render()),/原指定教練費.*NT\$ 0.*新指定教練費.*NT\$ 1,400.*指定教練費差額.*\+NT\$ 1,400/)
  coachUi.state[4]='QA原因'
  coachUi.state[5]=true
  await coachUi.button('確認保存修改').props.onClick()
  assert.equal(coachUi.calls[2][2].changes[0].reprice_coach_fee,true)
  assert.equal(coachUi.calls[2][2].quote_token,'new-signed')

  const includedQuote=addon_already_included=>({...quote,items:[{...quote.items[0],addon_fee:1200,addon_already_included}]})
  const includedUi=harness([1,draft,includedQuote(true),null,'QA原因',false,false,false,'',false])
  assert.match(renderMarkup(includedUi.render()),/此單匯入時已含加購協助 NT\$ 1,200，本次不重複收費/)
  const normalUi=harness([1,draft,includedQuote(false),null,'QA原因',false,false,false,'',false])
  assert.doesNotMatch(renderMarkup(normalUi.render()),/本次不重複收費/)
  assert.match(renderMarkup(normalUi.render()),/隨單加購 NT\$ 1,200/)

  const resortTemplate={id:5,name:'QA 模板',duration_hours:3,is_active:true}
  const targetTemplate={...resortTemplate,id:6,name:'QA 目標模板'}
  const resortItem={...coachItem,resort_id:11,templates:[resortTemplate],discount_amount:500,
    resort_options:[{id:12,name:'QA 新雪場',templates:[targetTemplate],coaches:[],equipment_slots:[]}]}
  for (const reason of ['請先核對付款、退款或結清原有差額，再更換雪場','已送出刷卡付款表單，請先從訂單對帳確認付款結果']) {
    const paymentBlockedItem={...resortItem,resort_options:[],resort_blocked_reason:reason}
    const blockedState=[1,{...draft,courses:[course]}]
    const blockedHtml=renderMarkup(harness(blockedState,[paymentBlockedItem],paymentsHref).render())
    assert.match(blockedHtml,/原有待結差額.*本次改課的試算差額/)
    assert.match(blockedHtml,paymentsLink)
    assert.doesNotMatch(blockedHtml,/上課雪場<select/)
    const restrictedHtml=renderMarkup(harness(blockedState,[paymentBlockedItem]).render())
    assert.match(restrictedHtml,/原有待結差額.*請由具對帳權限的人員處理/)
    assert.doesNotMatch(restrictedHtml,/前往對帳與差額/)
  }
  const unavailableItem={...resortItem,resort_options:[],resort_blocked_reason:'沒有可定價模板'}
  const unavailableHtml=renderMarkup(harness([1,{...draft,courses:[course]}],[unavailableItem],paymentsHref).render())
  assert.match(unavailableHtml,/更換雪場：沒有可定價模板/)
  assert.doesNotMatch(unavailableHtml,/原有待結差額|前往對帳與差額/)
  const resortUi=harness([], [resortItem])
  resortUi.find(resortUi.render(),node=>node.type==='select').props.onChange({target:{value:'1'}})
  const resortPicker=resortUi.find(resortUi.render(),node=>node.type==='select'&&React.Children.toArray(node.props.children).some(child=>child.props?.value===12))
  resortPicker.props.onChange({target:{value:'12'}})
  const resortMove={previous_id:11,previous_name:'QA',new_id:12,new_name:'QA 新雪場',reprice:false,
    standard_amount:13000,standard_difference:3000,coach_name:'QA 目標教練',
    vehicle:{review_required:true,target_needs_vehicle:true,trips:[],shared_occupancy:1}}
  resortUi.setQuote({...preserve,payment_review_required:true,items:[{...preserve.items[0],resort_change:resortMove}]})
  await resortUi.button('預覽差額').props.onClick()
  assert.equal(resortUi.calls[0][2][0].resort_id,12)
  assert.equal(resortUi.calls[0][2][0].courses[0].template_id,6)
  assert.equal(resortUi.calls[0][2][0].reprice_resort,false)
  assert.match(renderMarkup(resortUi.render()),/QA 新雪場.*目標雪場標準價.*排車、集合與通知待核對.*原付款連結可能已送出/)
  resortUi.state[4]='QA更換雪場'
  resortUi.state[5]=true
  assert.equal(resortUi.button('確認保存修改').props.disabled,true)
  resortUi.find(resortUi.render(),node=>node.type==='label'&&node.props.children?.[1]==='已核對並處理上述適用事項')
    .props.children[0].props.onChange({target:{checked:true}})
  await resortUi.button('確認保存修改').props.onClick()
  assert.equal(resortUi.calls[1][2].resort_operations_reviewed,true)

  const moveDraft = { ...resortUi.state[1] }
  const invoiceState = [1,moveDraft,null,null,'QA更換雪場']
  for(const capabilities of [{canNegotiate:false,eligible:true},{canNegotiate:true,eligible:false}]){
    const restricted = harness(invoiceState,[resortItem],paymentsHref,capabilities)
    assert.doesNotMatch(renderMarkup(restricted.render()),/手動協商差額|協商金額|協商原因/)
    assert.match(renderMarkup(restricted.render()),/依目標雪場另計差額/)
  }
  const eligible = {canNegotiate:true,eligible:true}
  const manual = harness(invoiceState,[resortItem],paymentsHref,eligible)
  const mode = name=>manual.find(manual.render(),node=>node.type==='input'&&node.props.type==='radio'&&node.props.value===name)
  assert.match(renderMarkup(manual.render()),/沿用原價.*依目標雪場另計差額.*手動協商差額/)
  assert.equal(mode('preserve').props.checked,true)
  mode('negotiate').props.onChange()
  assert.equal(mode('negotiate').props.checked,true)
  assert.equal(mode('reprice').props.checked,false)
  const fill = (type,value)=>manual.find(manual.render(),node=>node.type===type&&node.props.required).props.onChange({target:{value}})
  assert.equal(manual.button('預覽差額').props.disabled,true)
  fill('input','0')
  fill('textarea','   ')
  assert.equal(manual.button('預覽差額').props.disabled,true)
  fill('textarea','  QA 協商原因  ')
  for(const amount of ['','2.5','2147483648']){
    fill('input',amount)
    assert.equal(manual.button('預覽差額').props.disabled,true)
  }
  fill('input','0')
  const negotiatedQuote = {
    ...preserve, preserved_balances:undefined, negotiated_difference:{system_amount:0,amount:0}, balance_amount:0,
    items:[{...preserve.items[0],resort_change:resortMove}],
  }
  manual.setQuote(negotiatedQuote)
  await manual.button('預覽差額').props.onClick()
  const quotedChange = manual.calls[0][2][0]
  assert.equal(quotedChange.reprice_resort,false)
  assert.deepEqual({...quotedChange.negotiated_difference},{amount:0,reason:'QA 協商原因'})
  assert.match(renderMarkup(manual.render()),/系統預設差額.*本次協商不收退.*目標雪場標準價/)

  const review = text=>manual.find(manual.render(),node=>node.type==='label'&&node.props.children?.[1]===text)
    .props.children[0].props.onChange({target:{checked:true}})
  review('已核對課程、學員、原價、新價及差額')
  review('已核對並處理上述適用事項')
  fill('input','-500')
  assert.equal(manual.state[2],null)
  assert.equal(manual.state[5],false)
  assert.equal(manual.state[10],false)
  assert.equal(manual.button('確認保存修改').props.disabled,true)
  manual.setQuote({...negotiatedQuote,negotiated_difference:{system_amount:0,amount:-500},balance_amount:-500})
  await manual.button('預覽差額').props.onClick()
  review('已核對課程、學員、原價、新價及差額')
  fill('textarea','QA 新協商原因')
  assert.equal(manual.state[2],null)
  assert.equal(manual.state[5],false)
  await manual.button('預覽差額').props.onClick()
  const changeDate = value=>manual.find(manual.render(),node=>node.type==='input'&&node.props.type==='date')
    .props.onChange({target:{value}})
  changeDate('2027-01-21')
  assert.equal(manual.state[2],null)
  assert.equal(mode('negotiate'),null)
  assert.match(renderMarkup(manual.render()),/僅適用單純換雪場/)
  assert.equal(manual.button('預覽差額').props.disabled,true)
  changeDate(course.date)
  mode('reprice').props.onChange()
  await manual.button('預覽差額').props.onClick()
  const repricedChange = manual.calls.at(-1)[2][0]
  assert.equal(repricedChange.reprice_resort,true)
  assert.equal('negotiated_difference' in repricedChange,false)
  mode('negotiate').props.onChange()
  fill('input','-500')
  fill('textarea','QA 新協商原因')
  await manual.button('預覽差額').props.onClick()
  review('已核對課程、學員、原價、新價及差額')
  assert.equal(manual.button('確認保存修改').props.disabled,true)
  review('已核對並處理上述適用事項')
  await manual.button('確認保存修改').props.onClick()
  const confirmation = manual.calls.at(-1)[2]
  assert.deepEqual(confirmation.changes[0],manual.calls.at(-2)[2][0])
  assert.equal(confirmation.resort_operations_reviewed,true)

  const addedCourse = { ...moveDraft.courses[0], booking_id:null, date:'2027-01-21' }
  for (const changes of [
    {number_of_people:2, ability_level_counts:{no_exp:2}},
    {courses:[...moveDraft.courses, addedCourse]},
  ]) {
    const mixed = harness([1, {...moveDraft, ...changes}], [resortItem])
    const message = '保價換雪場時不可同時變更計價條件。請拆成兩次改單，或勾選「依目標雪場另計差額」。'
    assert.equal(mixed.find(mixed.render(),node=>node.props?.role==='alert').props.children,message)
    assert.equal(mixed.button('預覽差額').props.disabled,true)
    await mixed.button('預覽差額').props.onClick()
    assert.equal(mixed.calls.length,0)

    mixed.find(mixed.render(),node=>node.type==='input'&&node.props.type==='checkbox')
      .props.onChange({target:{checked:true}})
    assert.equal(mixed.find(mixed.render(),node=>node.props?.role==='alert'),null)
    assert.equal(mixed.button('預覽差額').props.disabled,false)
    await mixed.button('預覽差額').props.onClick()
    assert.equal(mixed.calls[0][2][0].reprice_resort,true)
  }

  assert.equal(ui.button('確認保存修改').props.disabled,false)
  await ui.button('確認保存修改').props.onClick()
  assert.equal(ui.calls[0][1],42);assert.equal(ui.calls[0][2].changes[0],draft)
  assert.equal(ui.calls[0][2].confirmed,true);assert.equal(ui.state[3].version,2)
  assert.equal(ui.calls[0][2].notify_customer,false)
  assert.match(renderMarkup(ui.render()),paymentsLink)
  const savedWithoutHref=renderMarkup(harness(ui.state).render())
  assert.match(savedWithoutHref,/已保存第 2 版.*請由具對帳權限的人員處理/)
  assert.doesNotMatch(savedWithoutHref,/前往對帳與差額/)
  for(const [reason,reviewed] of [['',true],['QA',false]]){ui=harness([1,draft,quote,null,reason,reviewed,false,false,'',false]);assert.equal(ui.button('確認保存修改').props.disabled,true)}
  ui=harness([1,{...draft,ability_level_counts:{no_exp:1}},null,null,'QA',false,false,false,'',false])
  await ui.button('預覽差額').props.onClick();assert.match(ui.state[8],/加總/);assert.equal(ui.calls.length,0)
  ui=harness(states);ui.setFailure({response:{status:503,data:{msg:'暫時無法確認'}}})
  await ui.button('確認保存修改').props.onClick()
  assert.equal(ui.state[9],true);assert.equal(ui.state[2],quote)
  assert.equal(ui.button('關閉').props.disabled,true)
  const originalKey=ui.calls[0][2].request_key
  ui.setFailure(null);await ui.button('以相同識別碼查詢／重試').props.onClick()
  assert.equal(ui.calls[1][2].request_key,originalKey)
  ui=harness(states);ui.setFailure({response:{status:409,data:{msg:'價格已變更'}}})
  await ui.button('確認保存修改').props.onClick()
  assert.equal(ui.state[9],false);assert.equal(ui.state[2],null);assert.equal(ui.state[5],false)
  assert.equal(ui.button('確認保存修改').props.disabled,true)
  const notifyUi=harness(states)
  const notifyInput=()=>notifyUi.find(notifyUi.render(),node=>node.type==='label'&&String(node.props.children?.[1]||'').startsWith('通知客人')).props.children[0]
  assert.equal(notifyInput().props.checked,false)
  notifyInput().props.onChange({target:{checked:true}})
  await notifyUi.button('確認保存修改').props.onClick()
  assert.equal(notifyUi.calls[0][2].notify_customer,true)
  const partial = harness([1,{...draft,courses:[course]}],[{...item,courses:[course]},{...item,reservation_id:2}])
  assert.equal(partial.button('移除這堂課').props.disabled,true)
  await partial.button('取消此組，保留其他課程').props.onClick()
  assert.match(renderMarkup(partial.render()),/<h2 id="amendment-title"[^>]*>取消此組，保留其他課程<\/h2>/)
  assert.match(renderMarkup(partial.render()),/核對保險預付帳本/)
  assert.match(renderMarkup(partial.render()),/保留課程 #2/)
  assert.equal(partial.button('確認只取消此組').props.disabled,true)
  partial.find(partial.render(),node=>node.type==='input'&&node.props.inputMode==='numeric').props.onChange({target:{value:'3200'}})
  await partial.button('重新試算退費').props.onClick()
  partial.find(partial.render(),node=>node.type==='textarea').props.onChange({target:{value:'QA 部分取消'}})
  partial.find(partial.render(),node=>node.type==='label'&&node.props.children?.[1]==='已核對取消組、保留課程與待退差額').props.children[0].props.onChange({target:{checked:true}})
  const notifyLabel=()=>partial.find(partial.render(),node=>node.type==='label'&&String(node.props.children?.[1]||'').startsWith('通知客人'))
  assert.equal(notifyLabel().props.children[0].props.checked,false)
  notifyLabel().props.children[0].props.onChange({target:{checked:true}})
  await partial.button('確認只取消此組').props.onClick()
  assert.equal(partial.calls[2][0],'partial-confirm')
  assert.equal(partial.calls[2][2].refund_amount,3200)
  assert.equal(partial.calls[2][2].reason,'QA 部分取消')
  assert.equal(partial.calls[2][2].notify_customer,true)
  assert.match(renderMarkup(partial.render()),/待退款 NT\$ 3,200/)
  console.log('PASS actual amendment dialog: resort preservation guard, confirmation gates, counts validation, immutable payload, 503 keeps retry key, 409 requires new preview')
}
main().catch(error=>{console.error(error);process.exitCode=1})
