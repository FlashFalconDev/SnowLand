// 小陌規則（team-rules §9）：營業據點（校區）範圍變更時不可自動整頁重新載入。
// 只更新狀態；已顯示的資料以提示＋「重新整理」按鈕由使用者自行更新。
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),ts=req('typescript'),React=req('react'),render=req('react-dom/server').renderToStaticMarkup
const file='src/admin/layout/AdminLayout.tsx',source=fs.readFileSync(path.join(root,file),'utf8')
const ast=ts.createSourceFile(file,source,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX)
const compile=text=>ts.transpileModule(text,{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const fn=name=>{const node=ast.statements.find(n=>ts.isFunctionDeclaration(n)&&n.name?.text===name);assert.ok(node,`${name} must exist`);return node.getText(ast)}
const content=ast.statements.find(n=>ts.isFunctionDeclaration(n)&&n.name?.text==='AdminLayoutContent')
let scopeEffect,changeScope
;(function walk(node){
  if(ts.isCallExpression(node)&&node.expression.getText(ast)==='useEffect'&&node.getText(ast).includes('correctedCampusScope(adminUser'))scopeEffect=node.getText(ast)
  if(ts.isVariableStatement(node)&&node.getText(ast).includes('const changeCampusScope'))changeScope=node.getText(ast)
  ts.forEachChild(node,walk)
})(content)
assert.ok(scopeEffect&&changeScope,'Campus scope effect and changeCampusScope must exist')
assert.doesNotMatch(content.getText(ast),/location\.(reload|replace|assign)\s*\(|location\.href\s*=/,'AdminLayoutContent must not reload or navigate to refresh')
assert.match(content.getText(ast),/\{campusChanged && <CampusChangedBanner \/>\}/,'Stale page data shows the banner')

let checks=0
function setup({adminCheck,scope='all',owner=null,shown=false}){
  const stored=new Map([['snowland:campus',scope]]),log={scope:[],changed:[],reloads:0}
  if(owner!==null)stored.set('snowland:campus:owner',owner)
  const ctx=vm.createContext({exports:{},React,adminCheck,campusScope:scope,pageShown:{current:shown},
    localStorage:{getItem:k=>stored.has(k)?stored.get(k):null,setItem:(k,v)=>stored.set(k,String(v))},
    campusScopeKey:()=>'snowland:campus',currentClientCode:()=>'snowland',
    setCampusScope:v=>log.scope.push(v),setCampusChanged:v=>log.changed.push(v),
    window:{location:{reload:()=>log.reloads++}},useEffect:run=>run()})
  vm.runInContext(compile(fn('correctedCampusScope'))+'\n'+compile(fn('CampusChangedBanner')),ctx)
  ctx.correctedCampusScope=ctx.exports.correctedCampusScope
  vm.runInContext(compile(scopeEffect)+'\n'+compile(changeScope)+'\nthis.changeCampusScope=changeCampusScope',ctx)
  return {ctx,stored,log}
}
const test=(name,run)=>{run();checks++;console.log('PASS '+name)}
const manager={id:236,can_view_all_campuses:false,campuses:[{id:74,name:'A'},{id:75,name:'B'}]}

test('first load fixes a stale stored scope by state only, before the page shows, without a banner',()=>{
  const {ctx,stored,log}=setup({adminCheck:{user:manager},scope:'all',owner:'236'})
  assert.equal(stored.get('snowland:campus'),'74');assert.deepEqual(log.scope,['74']);assert.deepEqual(log.changed,[]);assert.equal(log.reloads,0)
  assert.equal(ctx.pageShown.current,false,'Page stays behind the loading gate until the corrected scope renders')
})
test('a different signed-in user gets their default scope without reloading',()=>{
  const {stored,log}=setup({adminCheck:{user:{...manager,id:999}},scope:'75',owner:'236'})
  assert.equal(stored.get('snowland:campus:owner'),'999');assert.equal(stored.get('snowland:campus'),'74');assert.deepEqual(log.scope,['74']);assert.equal(log.reloads,0)
})
test('allowed campus removed while the page is shown: fall back and show the banner, no reload',()=>{
  const {stored,log}=setup({adminCheck:{user:{...manager,campuses:[{id:74,name:'A'}]}},scope:'75',owner:'236',shown:true})
  assert.equal(stored.get('snowland:campus'),'74');assert.deepEqual(log.scope,['74']);assert.deepEqual(log.changed,[true]);assert.equal(log.reloads,0)
})
test('a valid scope marks the page as shown and changes nothing',()=>{
  const {ctx,stored,log}=setup({adminCheck:{user:manager},scope:'75',owner:'236'})
  assert.equal(stored.get('snowland:campus'),'75');assert.deepEqual(log.scope,[]);assert.deepEqual(log.changed,[]);assert.equal(ctx.pageShown.current,true)
})
test('leaving the page (access recheck) clears the banner',()=>{
  const {ctx,log}=setup({adminCheck:null,scope:'75',owner:'236',shown:true})
  assert.deepEqual(log.changed,[false]);assert.equal(ctx.pageShown.current,false);assert.equal(log.reloads,0)
})
test('choosing another campus stores it and shows the banner instead of reloading',()=>{
  const {ctx,stored,log}=setup({adminCheck:{user:manager},scope:'74',owner:'236',shown:true})
  ctx.changeCampusScope('75')
  assert.equal(stored.get('snowland:campus'),'75');assert.deepEqual(log.scope,['75']);assert.deepEqual(log.changed,[true]);assert.equal(log.reloads,0)
})
test('banner text and 重新整理 button reload only on click',()=>{
  const {ctx,log}=setup({adminCheck:null})
  const tree=ctx.exports.CampusChangedBanner(),html=render(tree)
  assert.ok(html.includes('營業據點已變更，請按「重新整理」更新畫面'));assert.equal(log.reloads,0)
  const button=React.Children.toArray(tree.props.children).find(n=>n.type==='button')
  assert.equal(button.props.children,'重新整理');assert.equal(button.props.type,'button');assert.match(button.props.className,/min-h-11/)
  button.props.onClick();assert.equal(log.reloads,1)
})
test('scope correction rules',()=>{
  const {ctx}=setup({adminCheck:null}),fix=ctx.correctedCampusScope
  assert.equal(fix({id:1,can_view_all_campuses:true,campuses:[{id:74}]},'all','1'),null)
  assert.equal(fix({id:1,can_view_all_campuses:true,campuses:[{id:74}]},'99','1'),'all')
  assert.equal(fix({id:1,can_view_all_campuses:false,campuses:[{id:74}]},'all','1'),'74')
  assert.equal(fix({id:1,can_view_all_campuses:false,campuses:[]},'all','1'),null)
  assert.equal(fix({id:1,can_view_all_campuses:true,campuses:[]},'74','2'),'all')
})
console.log(`PASS ${checks} admin campus scope checks: state-only correction, banner + manual 重新整理, never automatic reload`)
