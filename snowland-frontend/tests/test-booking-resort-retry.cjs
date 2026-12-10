// The 雪場 step retries the resort list twice, then shows an error with a retry button.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),React=req('react'),ts=req('typescript'),{renderToStaticMarkup}=req('react-dom/server')
const compile=source=>ts.transpileModule(source,{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const retryContext=vm.createContext({exports:{},setTimeout})
vm.runInContext(compile(fs.readFileSync(path.join(root,'src/utils/requestRetry.ts'),'utf8')),retryContext)
const {withRetry,REQUEST_RETRY_DELAYS_MS}=retryContext.exports
const settle=()=>new Promise(resolve=>setImmediate(resolve))
;(async()=>{
  assert.deepEqual([...REQUEST_RETRY_DELAYS_MS],[500,1500])
  let attempts=0;const waits=[]
  assert.equal(await withRetry(async()=>{if(++attempts<3)throw Error('QA timeout');return 'ok'},[500,1500],async ms=>{waits.push(ms)}),'ok')
  assert.equal(attempts,3);assert.deepEqual(waits,[500,1500])
  attempts=0
  await assert.rejects(withRetry(async()=>{attempts++;throw Error('QA down')},[500,1500],async()=>{}),/QA down/)
  assert.equal(attempts,3,'two retries after the first attempt')

  const states=[],requests=[];let cursor=0,effect,previousDeps,cleanup
  const ctx=vm.createContext({exports:{},require:name=>{
    if(name==='react')return{useState:v=>{const i=cursor++;if(!(i in states))states[i]=v;return[states[i],next=>states[i]=typeof next==='function'?next(states[i]):next]},useEffect:(fn,deps)=>{if(!previousDeps||deps.some((d,i)=>d!==previousDeps[i])){cleanup?.();effect=fn;previousDeps=deps}}}
    if(name==='@/api/booking')return{fetchResorts:()=>new Promise((resolve,reject)=>requests.push({resolve,reject}))}
    if(name==='@/utils/requestRetry')return{withRetry:load=>withRetry(load,[500,1500],async()=>{})}
    throw Error(name)
  }})
  vm.runInContext(compile(fs.readFileSync(path.join(root,'src/hooks/useResorts.ts'),'utf8')),ctx)
  function render(enabled){cursor=0;const result=ctx.exports.default(enabled);if(effect){const run=effect;effect=null;cleanup=run()}return result}
  assert.equal(render(false).status,'loading');assert.equal(requests.length,0,'no request before a service is chosen')
  assert.equal(render(true).status,'loading');assert.equal(requests.length,1)
  requests[0].reject(Error('QA 499'));await settle();await settle()
  assert.equal(requests.length,2,'first automatic retry');assert.equal(render(true).status,'loading')
  requests[1].reject(Error('QA 499'));await settle();await settle()
  assert.equal(requests.length,3,'second automatic retry')
  requests[2].reject(Error('QA 499'));await settle();await settle()
  assert.equal(render(true).status,'error');assert.equal(render(true).resorts.length,0)
  render(true).retry();render(true);assert.equal(render(true).status,'loading');assert.equal(requests.length,4,'retry button starts a new request')
  requests[3].resolve([{name:'qa',display_name:'QA 雪場',campuses:[]}]);await settle();await settle()
  const ready=render(true);assert.equal(ready.status,'ready');assert.equal(ready.resorts[0].name,'qa')
  render(true);assert.equal(requests.length,4,'a loaded list is not fetched again')

  const locale=require('./helpers/site-locale-harness.cjs')(React)
  const ui=vm.createContext({React,exports:{},require:name=>name.includes('SiteLocale')?locale:req(name)})
  vm.runInContext(compile(fs.readFileSync(path.join(root,'src/components/booking/ResortLoadState.tsx'),'utf8')),ui)
  const Component=ui.exports.default
  assert.match(renderToStaticMarkup(Component({status:'loading',onRetry(){}})),/載入雪場中/)
  const errorHtml=renderToStaticMarkup(Component({status:'error',onRetry(){}}))
  assert.match(errorHtml,/role="alert"/);assert.match(errorHtml,/雪場資料暫時無法載入/);assert.match(errorHtml,/重新載入雪場/)
  let retried=false;Component({status:'error',onRetry:()=>{retried=true}}).props.children[1].props.onClick();assert.ok(retried)
  const page=fs.readFileSync(path.join(root,'src/pages/BookingFlowPage.tsx'),'utf8')
  assert.match(page,/useResorts\(!!serviceType\)/)
  assert.match(page,/<ResortLoadState status=\{state\.resortStatus === 'error' \? 'error' : 'loading'\} onRetry=\{actions\.retryResorts\} \/>/)
  assert.doesNotMatch(page,/fetchResorts\(\)\.then\(setResorts\)\.catch\(console\.error\)/)
  console.log('PASS booking resort step: two automatic retries with backoff, then error + retry button; categories share the retry helper')
})().catch(error=>{console.error(error);process.exit(1)})
