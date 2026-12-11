// 小陌規則（team-rules §9）：營業據點（校區）範圍變更時不可自動整頁重新載入。
// 只更新狀態；頁面以 <Outlet key={campusScope}> 依新範圍重新掛載，
// 畫面資料與 X-Campus-ID 標頭（讀 localStorage）不會不一致。
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),ts=req('typescript'),React=req('react')
const file='src/admin/layout/AdminLayout.tsx',source=fs.readFileSync(path.join(root,file),'utf8')
const ast=ts.createSourceFile(file,source,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
const compile=text=>ts.transpileModule(text,{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const fn=name=>{const node=ast.statements.find(n=>ts.isFunctionDeclaration(n)&&n.name?.text===name);assert.ok(node,`${name} must exist`);return node.getText(ast)}
const layoutRoots=ast.statements.find(n=>ts.isVariableStatement(n)&&n.getText(ast).includes('LAYOUT_QUERY_ROOTS ='))?.getText(ast)
assert.ok(layoutRoots,'LAYOUT_QUERY_ROOTS must exist')
const content=ast.statements.find(n=>ts.isFunctionDeclaration(n)&&n.name?.text==='AdminLayoutContent')
let scopeEffect,changeScope
;(function walk(node){
  if(ts.isCallExpression(node)&&node.expression.getText(ast)==='useEffect'&&node.getText(ast).includes('correctedCampusScope(adminUser'))scopeEffect=node.getText(ast)
  if(ts.isVariableStatement(node)&&node.getText(ast).includes('const changeCampusScope'))changeScope=node.getText(ast)
  ts.forEachChild(node,walk)
})(content)
assert.ok(scopeEffect&&changeScope,'Campus scope effect and changeCampusScope must exist')
assert.doesNotMatch(content.getText(ast),/location\.(reload|replace|assign)\s*\(|location\.href\s*=/,'AdminLayoutContent must not reload or navigate to refresh')
// 畫面上的資料必須與 X-Campus-ID 同一範圍：Outlet 以目前範圍為 key，換範圍即以新範圍重新掛載。
const outlets=[]
;(function walk(node){
  if((ts.isJsxSelfClosingElement(node)||ts.isJsxOpeningElement(node))&&node.tagName.getText(ast)==='Outlet')outlets.push(node)
  ts.forEachChild(node,walk)
})(content)
assert.equal(outlets.length,1,'AdminLayoutContent renders exactly one <Outlet>')
const outletKey=outlets[0].attributes.properties.find(a=>ts.isJsxAttribute(a)&&a.name.getText(ast)==='key')
assert.ok(outletKey,'<Outlet> must be keyed by the campus scope so pages remount under the new scope')
assert.equal(outletKey.initializer?.expression?.getText(ast),'campusScope','<Outlet key={campusScope}>')
assert.doesNotMatch(source,/CampusChangedBanner|campusChanged/,'No stale-data banner: the page remounts instead')
assert.doesNotMatch(source,/location\.reload\s*\(/,'AdminLayout must not reload the page on the campus path')
// 換校區只可「移除」舊範圍快取；invalidate/refetch/reset 都會讓舊頁面或版面立刻重抓。
assert.doesNotMatch(source,/(invalidateQueries|refetchQueries|resetQueries)\s*\(/,'Campus change must drop the cache with removeQueries, never refetch it')
for(const [name,text] of [['scope fallback effect',scopeEffect],['changeCampusScope',changeScope]]){
  const remove=text.indexOf('queryClient.removeQueries({ predicate: isCampusScopedQuery })'),state=text.indexOf('setCampusScope(')
  assert.ok(remove>=0,`${name} must remove campus-scoped queries`)
  assert.ok(remove<state,`${name} must remove the old scope's cache before setCampusScope remounts the page`)
}

let checks=0
function setup({adminCheck,scope='all',owner=null,shown=false}){
  const stored=new Map([['snowland:campus',scope]]),log={scope:[],reloads:0,order:[],removed:[]}
  const forbidden=name=>()=>{throw new Error(name+' refetches; campus change must only remove queries')}
  if(owner!==null)stored.set('snowland:campus:owner',owner)
  const ctx=vm.createContext({exports:{},React,adminCheck,campusScope:scope,pageShown:{current:shown},
    localStorage:{getItem:k=>stored.has(k)?stored.get(k):null,setItem:(k,v)=>{log.order.push('store:'+k);stored.set(k,String(v))}},
    campusScopeKey:()=>'snowland:campus',currentClientCode:()=>'snowland',
    setCampusScope:v=>{log.order.push('state');log.scope.push(v)},
    queryClient:{removeQueries:f=>{log.order.push('removeQueries');log.removed.push(f)},
      invalidateQueries:forbidden('invalidateQueries'),refetchQueries:forbidden('refetchQueries'),resetQueries:forbidden('resetQueries')},
    window:{location:{reload:()=>log.reloads++}},useEffect:run=>run()})
  vm.runInContext(compile(fn('correctedCampusScope')),ctx)
  ctx.correctedCampusScope=ctx.exports.correctedCampusScope
  vm.runInContext(compile(layoutRoots+'\n'+fn('isCampusScopedQuery')),ctx)
  ctx.isCampusScopedQuery=ctx.exports.isCampusScopedQuery
  vm.runInContext(compile(scopeEffect)+'\n'+compile(changeScope)+'\nthis.changeCampusScope=changeCampusScope',ctx)
  return {ctx,stored,log}
}
const test=(name,run)=>{run();checks++;console.log('PASS '+name)}
const manager={id:236,can_view_all_campuses:false,campuses:[{id:74,name:'A'},{id:75,name:'B'}]}

test('first load fixes a stale stored scope by state only, before the page shows',()=>{
  const {ctx,stored,log}=setup({adminCheck:{user:manager},scope:'all',owner:'236'})
  assert.equal(stored.get('snowland:campus'),'74');assert.deepEqual(log.scope,['74']);assert.equal(log.reloads,0)
  assert.equal(ctx.pageShown.current,false,'Page stays behind the loading gate until the corrected scope renders')
})
test('a different signed-in user gets their default scope without reloading',()=>{
  const {stored,log}=setup({adminCheck:{user:{...manager,id:999}},scope:'75',owner:'236'})
  assert.equal(stored.get('snowland:campus:owner'),'999');assert.equal(stored.get('snowland:campus'),'74');assert.deepEqual(log.scope,['74']);assert.equal(log.reloads,0)
})
test('allowed campus removed while the page is shown: header and Outlet key both move to the fallback, no reload',()=>{
  const {ctx,stored,log}=setup({adminCheck:{user:{...manager,campuses:[{id:74,name:'A'}]}},scope:'75',owner:'236',shown:true})
  assert.equal(stored.get('snowland:campus'),'74');assert.deepEqual(log.scope,['74']);assert.equal(log.reloads,0)
  assert.ok(log.order.lastIndexOf('store:snowland:campus')<log.order.indexOf('state'),'Header source is updated before the page remounts')
  assert.ok(log.order.lastIndexOf('store:snowland:campus')<log.order.indexOf('removeQueries'),'Cache is dropped after the header source is updated')
  assert.ok(log.order.indexOf('removeQueries')<log.order.indexOf('state'),'Old campus cache is removed (not refetched) before the page remounts')
  assert.equal(log.removed.length,1);assert.equal(log.removed[0].predicate,ctx.isCampusScopedQuery)
})
test('a valid scope marks the page as shown and changes nothing',()=>{
  const {ctx,stored,log}=setup({adminCheck:{user:manager},scope:'75',owner:'236'})
  assert.equal(stored.get('snowland:campus'),'75');assert.deepEqual(log.scope,[]);assert.deepEqual(log.removed,[],'No scope change, no cache removal');assert.equal(ctx.pageShown.current,true)
})
test('leaving the page (access recheck) re-arms the first-load scope check',()=>{
  const {ctx,log}=setup({adminCheck:null,scope:'75',owner:'236',shown:true})
  assert.deepEqual(log.scope,[]);assert.equal(ctx.pageShown.current,false);assert.equal(log.reloads,0)
})
test('choosing another campus updates the header source, then the Outlet key, without reloading',()=>{
  const {ctx,stored,log}=setup({adminCheck:{user:manager},scope:'74',owner:'236',shown:true})
  log.order.length=0
  ctx.changeCampusScope('75')
  assert.equal(stored.get('snowland:campus'),'75');assert.deepEqual(log.scope,['75']);assert.equal(log.reloads,0)
  assert.deepEqual(log.order,['store:snowland:campus','removeQueries','state'],'localStorage (X-Campus-ID) is written, then the old campus cache is removed (no refetch), then the state remounts the page')
  assert.equal(log.removed[0].predicate,ctx.isCampusScopedQuery)
})
test('only the layout-owned query roots survive a campus change',()=>{
  const {ctx}=setup({adminCheck:null}),scoped=key=>ctx.isCampusScopedQuery({queryKey:key})
  for(const key of [['admin','orders',{page:1}],['coach','lessons'],['coaches'],['order-import-pending'],['learner-profiles','snowland',1]])assert.equal(scoped(key),true,JSON.stringify(key))
  for(const key of [['auth'],['me'],['tenant','snowland']])assert.equal(scoped(key),false,JSON.stringify(key))
})
test('scope correction rules',()=>{
  const {ctx}=setup({adminCheck:null}),fix=ctx.correctedCampusScope
  assert.equal(fix({id:1,can_view_all_campuses:true,campuses:[{id:74}]},'all','1'),null)
  assert.equal(fix({id:1,can_view_all_campuses:true,campuses:[{id:74}]},'99','1'),'all')
  assert.equal(fix({id:1,can_view_all_campuses:false,campuses:[{id:74}]},'all','1'),'74')
  assert.equal(fix({id:1,can_view_all_campuses:false,campuses:[]},'all','1'),null)
  assert.equal(fix({id:1,can_view_all_campuses:true,campuses:[]},'74','2'),'all')
})
console.log(`PASS ${checks} admin campus scope checks: state-only correction, Outlet remounts on scope change, never automatic reload`)
