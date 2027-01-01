const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),ts=req('typescript')
const source=fs.readFileSync(path.join(root,'src/admin/components/OrderAmendmentDialog.tsx'),'utf8'),ast=ts.createSourceFile('OrderAmendmentDialog.tsx',source,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
let confirm
function walk(node){if(ts.isVariableDeclaration(node)&&node.name.getText(ast)==='confirm')confirm=node.initializer;ts.forEachChild(node,walk)}walk(ast);assert.ok(confirm)
const writes=[],invalidations=[],updated={id:1,total:9100}
const ctx=vm.createContext({
  exports:{},draft:{},quote:{quote_token:'qa'},reviewed:true,requiresOperationsReview:false,operationsReviewed:false,notifyCustomer:false,
  reason:'QA改期',busy:{current:false},orderId:1,key:{current:'qa'},reschedule:false,negotiationInvalid:false,
  originalFeeInvalid:false,coverageInvalid:false,withFeeInputs:change=>change,
  confirmOrderAmendment:async()=>({id:1,order:updated}),
  setPending(){},setError(){},setResult(){},setUncertain(){},
  qc:{
    setQueriesData:(filters,updater)=>writes.push([filters.queryKey.join('/'),updater]),
    invalidateQueries:options=>invalidations.push(options),
  },
})
vm.runInContext(ts.transpileModule('exports.confirm='+confirm.getText(ast),{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText,ctx)
;(async()=>{
  ctx.coverageInvalid=true
  await ctx.exports.confirm()
  assert.equal(writes.length+invalidations.length,0)
  ctx.coverageInvalid=false
  await ctx.exports.confirm()
  assert.deepEqual(writes.map(([key])=>key),['admin/orders/detail/1','admin/orders'])
  assert.equal(writes[0][1],updated)
  const page={items:[{id:1,total:9500},{id:2,total:6000}]}
  assert.deepEqual(writes[1][1](page).items.map(order=>order.total),[9100,6000])
  assert.deepEqual(invalidations.map(entry=>entry.queryKey.join('/')),[
    'admin/bookings','admin/group-candidates','admin/my-calendar','admin/my-courses',
  ])
  assert.ok(invalidations.every(entry=>entry.refetchType==='none'))
  writes.length=invalidations.length=0
  ctx.confirmOrderAmendment=async()=>{throw {response:{status:409}}}
  ctx.errorMessage=()=> 'QA衝突'
  ctx.setQuote=()=>{}
  ctx.setReviewed=()=>{}
  ctx.crypto={randomUUID:()=> 'qa-retry'}
  await ctx.exports.confirm()
  assert.equal(writes.length+invalidations.length,0)
  console.log('PASS amendment confirm updates orders from the response without automatic refetch')
})().catch(error=>{console.error(error);process.exitCode=1})
