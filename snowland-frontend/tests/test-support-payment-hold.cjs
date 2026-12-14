// 支援教練「需客服確認」訂單：客人可選日期、下單前有提醒、完成頁與會員訂單頁顯示不能付款。
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json'))
const ts=req('typescript')
const read=file=>fs.readFileSync(path.join(root,file),'utf8')
const compile=code=>ts.transpileModule(code,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const load=file=>{const context=vm.createContext({exports:{}});vm.runInContext(compile(read(file)),context);return context.exports}

// 文案：沒有 LINE 的租戶不能寫 LINE，也不寫死任何租戶值。
const notice=load('src/utils/supportFullNotice.ts')
assert.match(notice.supportFullNotice('line'),/仍可下單.*客服確認.*無法付款.*LINE 客服/)
for(const contact of ['service',undefined,'']){
  const text=notice.supportFullNotice(contact)
  assert.match(text,/仍可下單.*客服確認.*無法付款.*請聯繫客服$/)
  assert.doesNotMatch(text,/LINE/)
}
assert.match(notice.supportConfirmDone('line'),/LINE 客服/)
assert.doesNotMatch(notice.supportConfirmDone('service'),/LINE/)
assert.doesNotMatch(read('src/utils/supportFullNotice.ts'),/snowland|雪國|line\.me|@\w{3,}/i,'不寫死租戶或 LINE 連結')

// 頁面：有支援教練的日期與時段可選（要放在函式裡執行，不只比對字串）。
const page=ts.createSourceFile('booking.tsx',read('src/pages/BookingFlowPage.tsx'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
const pick=name=>page.statements.filter(n=>ts.isVariableStatement(n)&&n.declarationList.declarations[0].name.text===name).map(n=>n.getText(page)).join('\n')
const context=vm.createContext({toDateKey:date=>date.toISOString().slice(0,10),Date})
vm.runInContext(compile(['isBookableDateKey','isUsableSession'].map(pick).join('\n')+'\nglobalThis.isBookableDateKey=isBookableDateKey;globalThis.isUsableSession=isUsableSession'),context)
const future='2099-01-13'
const info={month:'2099-01',available_dates:['2099-01-14'],unavailable_dates:{[future]:{code:'full',support_available:true},'2099-01-15':{code:'full'}}}
assert.equal(context.isBookableDateKey('2099-01-14',info),true)
assert.equal(context.isBookableDateKey(future,info),true,'額滿但支援教練有空：可選')
assert.equal(context.isBookableDateKey('2099-01-15',info),false,'額滿且沒有支援教練：仍不可選')
assert.equal(context.isUsableSession({is_active:true,is_full:true,support_available:true}),true)
assert.equal(context.isUsableSession({is_active:true,is_full:true}),false)
assert.equal(context.isUsableSession({is_active:true,is_full:true,support_available:true,is_closed:true}),false,'停售／已開始仍不可選')
assert.equal(context.isUsableSession({is_active:true,is_full:false}),true)

// 提醒、完成頁與會員訂單頁。
const source=read('src/pages/BookingFlowPage.tsx')
assert.match(source,/data-testid="support-confirm-warning"/)
assert.match(source,/support_confirmation_needed \? 'support'/)
assert.match(source,/payableIds/,'混合購物車：需確認的訂單不進付款流程')
assert.match(source,/flow === 'support'/)
assert.match(source,/!available\.has\(dateKey\) && !dateInfo\.unavailable_dates\?\.\[dateKey\]\?\.support_available/,'已選的支援教練日期不算不可預約')
for(const file of ['src/components/booking/steps/CustomCalendar.tsx','src/components/booking/steps/TimeSlotSelector.tsx'])
  assert.match(read(file),/supportLegacyNotice/,'舊版訂課畫面仍不可選，維持舊文案')
const member=read('src/pages/site/MembershipPage.jsx')
assert.match(member,/awaiting_support_confirmation: '訂單待客服確認'/)
assert.match(member,/awaiting_support_confirmation: '訂單需由客服確認後才成立/)
assert.match(member,/canPay = order\.payment_status === 'unpaid' && !order\.payment_hold_status/,'有 hold 狀態就不顯示付款按鈕')
assert.match(read('src/admin/pages/OrdersPage.tsx'),/data-testid="support-confirmation-badge"/)
assert.match(read('src/admin/pages/OrdersPage.tsx'),/reservations\.find\(\(r\) => r\.requires_support_confirmation/,'列表徽章看任一筆，不只第一筆')
assert.doesNotMatch(read('src/admin/pages/OrdersPage.tsx'),/getReservationPill\(order\.reservations\[0\]\)|getReservationPill\(firstR\)/)
assert.match(source,/retryPaymentInfo[\s\S]{0,200}payableReservationIds/,'重試只帶可付款的訂單編號')
assert.doesNotMatch(source,/loadPaymentForCreatedOrder\(createdReservationIds/)
assert.doesNotMatch(source,/supportConfirmDone/,'未使用的 import 已移除')

// 不自動重送：新增的畫面程式不可出現輪詢或自動重試。
for(const file of ['src/pages/BookingFlowPage.tsx','src/utils/supportFullNotice.ts'])
  assert.doesNotMatch(read(file).split('\n').filter(line=>/support/i.test(line)).join('\n'),/setInterval|setTimeout|refetchInterval|location\.reload/)

// 三語翻譯都在。
const locale=read('src/utils/siteLocale.ts')
for(const key of [notice.SUPPORT_FULL_LINE,notice.SUPPORT_FULL_SERVICE,notice.SUPPORT_CONFIRM_DONE_LINE,notice.SUPPORT_CONFIRM_DONE_SERVICE,notice.SUPPORT_FULL_CELL,'訂單待客服確認','訂單已建立，需客服確認','此訂單需由客服確認後才成立，確認前暫不開放付款，請聯繫 LINE 客服。','此訂單需由客服確認後才成立，確認前暫不開放付款，請聯繫客服。'])
  assert.ok(locale.includes(`'${key}': { en:`),`缺少翻譯：${key}`)
console.log('support payment hold frontend ok')
