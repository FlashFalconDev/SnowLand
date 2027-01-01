const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),ts=req('typescript'),React=req('react'),{renderToStaticMarkup}=req('react-dom/server')
const source=fs.readFileSync(path.join(root,'src/admin/pages/OrdersPage.tsx'),'utf8'),ast=ts.createSourceFile('OrdersPage.tsx',source,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
const drawer=ast.statements.find(node=>ts.isFunctionDeclaration(node)&&node.name?.text==='OrderDetailDrawer')
assert.ok(drawer)
let payment,feedback,canChangeCourse,editable,specifiedCoachHelp,missingCoach,saveButton,retryable,scheduleButton,statusRow,paymentsHref,amendmentDialog
function walk(node){
 if(ts.isVariableDeclaration(node)&&node.name.getText(ast)==='paymentPill')payment=node.initializer
 if(ts.isJsxExpression(node)&&node.expression?.getText(ast).startsWith('saveMutation.isError &&'))feedback=node.expression
 if(ts.isVariableDeclaration(node)&&node.name.getText(ast)==='canChangeCourse')canChangeCourse=node.initializer
 if(ts.isVariableDeclaration(node)&&node.name.getText(ast)==='canEditCourse')editable=node.initializer
 if(ts.isJsxExpression(node)&&node.expression?.getText(ast).startsWith('canChangeCourse && isStudentSpecifiedCoach &&'))specifiedCoachHelp=node.expression
 if(ts.isVariableDeclaration(node)&&node.name.getText(ast)==='canScheduleUnassigned')retryable=node.initializer
 if(ts.isJsxExpression(node)&&node.expression?.getText(ast).startsWith('selectedCoachMissing &&'))missingCoach=node.expression
 if(ts.isJsxElement(node)&&node.openingElement.tagName.getText(ast)==='button'&&node.children.some(child=>ts.isJsxText(child)&&child.text.includes('只儲存')))saveButton=node
 if(ts.isJsxElement(node)&&node.openingElement.tagName.getText(ast)==='button'&&node.children.some(child=>ts.isJsxText(child)&&child.text.includes('儲存並 AI 排課')))scheduleButton=node
 if(ts.isJsxElement(node)&&node.children.some(child=>ts.isJsxElement(child)&&child.children.some(
   part=>ts.isJsxExpression(part)&&part.expression?.getText(ast)==='reservationStatusPill.label')))statusRow=node
 if(ts.isVariableDeclaration(node)&&node.name.getText(ast)==='paymentsHref')paymentsHref=node.initializer
 if(ts.isJsxSelfClosingElement(node)&&node.tagName.getText(ast)==='OrderAmendmentDialog')amendmentDialog=node
 ts.forEachChild(node,walk)
}
walk(drawer)
assert.ok(payment)
const responseMessage=ast.statements.find(node=>ts.isFunctionDeclaration(node)&&node.name?.text==='getOrderResponseMessage')
const ctx=vm.createContext({React,exports:{},order:{payment_status:'pending'},paymentStatus:'paid',getPaymentPill:order=>({label:order.payment_status})})
vm.runInContext(ts.transpileModule(responseMessage.getText(ast),{}).outputText,ctx)
vm.runInContext(ts.transpileModule('exports.payment='+payment.getText(ast),{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText,ctx)
assert.equal(ctx.exports.payment.label,'pending','Header must show saved payment status, not an uncommitted paid draft')
assert.ok(feedback,'Keep a persistent error in the editor after the toast disappears')
vm.runInContext(ts.transpileModule('exports.render=()=>('+feedback.getText(ast)+')',{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS}}).outputText,ctx)
for (const field of ['msg', 'detail', 'message']) {
 ctx.saveMutation={isError:true,error:{response:{data:{[field]:`QA ${field}`}}}}
 const html=renderToStaticMarkup(ctx.exports.render())
 assert.match(html, new RegExp(`role="alert".*尚未儲存.*QA ${field}`))
}
ctx.saveMutation={isError:false}
assert.equal(renderToStaticMarkup(ctx.exports.render()),'')
assert.ok(saveButton.openingElement.attributes.getText(ast).includes('min-h-11'),'Save is at least a 44px touch target')
ctx.editing=true;ctx.canEdit=true
for(const status of ['created','completed','cancelled','deleted']){
 ctx.r={status,shared_course_class_id:null}
 vm.runInContext(`canChangeCourse=${canChangeCourse.getText(ast)};exports.editable=${editable.getText(ast)}`,ctx)
 assert.equal(ctx.exports.editable,status==='created')
}
vm.runInContext(ts.transpileModule('exports.specifiedCoachHelp=()=>('+specifiedCoachHelp.getText(ast)+')',{
 compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS},
}).outputText,ctx)
ctx.isStudentSpecifiedCoach=true;ctx.editing=false;ctx.substitution=undefined
assert.equal(renderToStaticMarkup(ctx.exports.specifiedCoachHelp()),'')
ctx.canChangeCourse=true
assert.match(renderToStaticMarkup(ctx.exports.specifiedCoachHelp()),/修改課程／人數與差額.*不指定.*修改排課.*新教練/)
ctx.editing=true
assert.match(renderToStaticMarkup(ctx.exports.specifiedCoachHelp()),/先結束排課編輯/)
ctx.substitution={allowed:false,reason:'原教練仍在職'}
assert.equal(renderToStaticMarkup(ctx.exports.specifiedCoachHelp()),'')
ctx.selectedCoachMissing=true;ctx.selectedCoachId=5;ctx.r={preferred_coach_id:null,preferred_coach:null}
vm.runInContext(ts.transpileModule('exports.missing=()=>('+missingCoach.getText(ast)+')',{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS}}).outputText,ctx)
assert.ok(renderToStaticMarkup(ctx.exports.missing()).includes('所選教練已不可排，請重新選擇'),'Do not label an unsaved rejected coach as the currently assigned coach')
assert.ok(retryable);assert.ok(scheduleButton)
for(const [status,eligible] of [['created',true],['manual_assignment_needed',true],['auto_assignment_failed',true],['manual_assignment_needed',false],['created',false],['manually_assigned',false],['created',undefined],['manual_assignment_needed',undefined]]){
 ctx.order={can_schedule_unassigned:eligible,reservations:[{status,preferred_coach_id:null,shared_course_class_id:null,bookings:[{id:1}]}]}
 vm.runInContext(ts.transpileModule('exports.retryable='+retryable.getText(ast),{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText,ctx)
 assert.equal(ctx.exports.retryable,eligible ?? (status==='created'))
}
const disabled=scheduleButton.openingElement.attributes.properties.find(prop=>prop.name?.text==='disabled').initializer.expression
ctx.saveMutation={isPending:false};ctx.substitutionMutation={isPending:false};ctx.hasOrderChanges=false;ctx.invalidBooking=null;ctx.canScheduleUnassigned=true
ctx.requiresJpyReceipt=false;ctx.jpyReceiptConfirmed=false
ctx.postingDateError=''
vm.runInContext('exports.disabled='+disabled.getText(ast),ctx);assert.equal(ctx.exports.disabled,false,'An unassigned saved course can be scheduled without a fake edit')
ctx.canScheduleUnassigned=false;vm.runInContext('exports.disabled='+disabled.getText(ast),ctx);assert.equal(ctx.exports.disabled,true)
ctx.canScheduleUnassigned=true;ctx.saveMutation.isPending=true;vm.runInContext('exports.disabled='+disabled.getText(ast),ctx);assert.equal(ctx.exports.disabled,true)
ctx.saveMutation.isPending=false;ctx.requiresJpyReceipt=true;ctx.jpyReceiptConfirmed=false
vm.runInContext('exports.disabled='+disabled.getText(ast),ctx);assert.equal(ctx.exports.disabled,true,'JPY cannot be marked paid without explicit receipt confirmation')
ctx.jpyReceiptConfirmed=true;vm.runInContext('exports.disabled='+disabled.getText(ast),ctx);assert.equal(ctx.exports.disabled,false)
for(const text of ['不指定（等待排課）','不會在背景立即重排','人工排定會保留現有教練。其他訂單自動排課時也會保留這個安排。要重新安排，請用這張訂單的「修改排課」。'])assert.ok(source.includes(text))

assert.ok(statusRow)
vm.runInContext(ts.transpileModule('exports.statusRow=()=>('+statusRow.getText(ast)+')',{
 compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS},
}).outputText,ctx)
ctx.editing=false
ctx.reservationStatusPill={label:'人工排定',cls:''}
ctx.schedulingLock={isPending:false}
ctx.canViewGroupMemberOrigins=false
for (const [locked,label] of [[false,'加鎖，禁止自動重排'],[true,'解除額外鎖定']]) {
 ctx.r={status:'manually_assigned',scheduling_locked:locked}
 const html=renderToStaticMarkup(ctx.exports.statusRow())
 assert.match(html,/人工排定<\/span>\s*<span[^>]*>保留現有教練，要重新安排請用修改排課<\/span>/)
 assert.match(html,new RegExp(`<button[^>]*>${label}</button>`))
}
ctx.r={status:'auto_assigned',scheduling_locked:false}
assert.doesNotMatch(renderToStaticMarkup(ctx.exports.statusRow()),/保留現有教練，要重新安排請用修改排課/)

assert.ok(paymentsHref)
const paymentsProp=amendmentDialog?.attributes.properties.find(prop=>prop.name?.text==='paymentsHref')
assert.equal(paymentsProp?.initializer.expression.getText(ast),'paymentsHref')
ctx.currentClientCode=()=> 'qa'
for (const [allowed,isTest,href] of [
 [true,false,'/qa/console/orders/payments?search=QA%20%2B42'],
 [true,true,'/qa/console/orders/payments?search=QA%20%2B42&include_test=1'],
 [false,true,undefined],
]) {
 ctx.mayReconcile=allowed
 ctx.order={sn:'QA +42',is_test:isTest}
 vm.runInContext('exports.paymentsHref='+paymentsHref.getText(ast),ctx)
 assert.equal(ctx.exports.paymentsHref,href)
}
console.log('PASS actual order drawer: saved payment badge remains authoritative; rejected edits keep a persistent unsaved error')
