const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),ts=req('typescript'),React=req('react'),{renderToStaticMarkup}=req('react-dom/server')
const source=fs.readFileSync(path.join(root,'src/admin/pages/OrdersPage.tsx'),'utf8'),ast=ts.createSourceFile('OrdersPage.tsx',source,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
let notice, waiting
function walk(n){if(ts.isJsxExpression(n)&&n.expression?.getText(ast).startsWith('isSchedulingFailed &&'))notice=n.expression;if(ts.isJsxExpression(n)&&n.expression?.getText(ast).startsWith('r.customer_notice_waiting &&'))waiting=n.expression;ts.forEachChild(n,walk)}
walk(ast);assert.ok(notice);assert.ok(waiting)
const ctx=vm.createContext({React,exports:{},isSchedulingFailed:true,order:{payment_status:'paid'},r:{},canEdit:false,restoreDesignatedCoach:{},DesignatedCoachCheck:()=>null})
vm.runInContext(ts.transpileModule('exports.render=()=>('+notice.getText(ast)+')',{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS}}).outputText,ctx)
const paid=renderToStaticMarkup(ctx.exports.render())
assert.match(paid,/已付款/);assert.match(paid,/重新指派/);assert.doesNotMatch(paid,/自動取消|重新下單|30 分鐘/)
ctx.order={payment_status:'unpaid'};const unpaid=renderToStaticMarkup(ctx.exports.render())
assert.doesNotMatch(unpaid,/已付款|30 分鐘/);assert.match(unpaid,/排課/)
ctx.isSchedulingFailed=false;assert.equal(renderToStaticMarkup(ctx.exports.render()),'')
vm.runInContext(ts.transpileModule('exports.renderWaiting=()=>('+waiting.getText(ast)+')',{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS}}).outputText,ctx)
assert.equal(renderToStaticMarkup(ctx.exports.renderWaiting()),'')
ctx.r={customer_notice_waiting:true};assert.match(renderToStaticMarkup(ctx.exports.renderWaiting()),/等教練確認後才寄/)

const operations=fs.readFileSync(path.join(root,'src/admin/pages/OperationsHubPage.tsx'),'utf8')
const operationsAst=ts.createSourceFile('OperationsHubPage.tsx',operations,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
let deliveryLabel
function findDeliveryLabel(n){if(ts.isConditionalExpression(n)&&n.condition.getText(operationsAst)==='d.waiting_for_coach')deliveryLabel=n;ts.forEachChild(n,findDeliveryLabel)}
findDeliveryLabel(operationsAst);assert.ok(deliveryLabel)
vm.runInContext('exports.deliveryLabel=(d,deliveryStatuses)=>('+deliveryLabel.getText(operationsAst)+')',ctx)
assert.equal(ctx.exports.deliveryLabel({status:'sending',waiting_for_coach:true},{sending:'發送中'}),'等教練確認後才寄')
assert.equal(ctx.exports.deliveryLabel({status:'sending',waiting_for_coach:false},{sending:'發送中'}),'發送中')
console.log('PASS saved paid/unpaid reassignment notices; no hardcoded timeout or duplicate-order advice')
