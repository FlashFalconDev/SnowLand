const assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path'), Module=require('node:module'), vm=require('node:vm')
const root=path.resolve(__dirname,'..'), localRequire=Module.createRequire(path.join(root,'package.json'))
const React=localRequire('react'),ts=localRequire('typescript'),{renderToStaticMarkup}=localRequire('react-dom/server')
let month='2026-10'
const context=vm.createContext({React,exports:{},require:()=>({...React,useState:()=>[month,value=>{month=value}],useMemo:fn=>fn()}),Date})
vm.runInContext(ts.transpileModule(fs.readFileSync(path.join(root,'src/admin/components/InsuranceCalendar.tsx'),'utf8'),{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText,context)
const {insuranceMonthDays,insuranceDayRecords,default:Calendar}=context.exports
assert.equal(insuranceMonthDays('2024-02').filter(Boolean).length,29)
assert.equal(insuranceMonthDays('2026-02').filter(Boolean).length,28)
assert.equal(insuranceMonthDays('2026-11')[0],'2026-11-01')
// Counts come from the server (per learner per day, over every filtered row), not the visible page.
assert.equal(insuranceDayRecords,undefined)
const counts={'2026-10-17':{total:2,missing:1,filled:1,outstanding:1,insured:1,ineligible:0}}
const selected=[]
const tree=Calendar({counts,selectedDate:'2026-10-17',onSelect:date=>selected.push(date)}),html=renderToStaticMarkup(tree)
assert.match(html,/2026-10-17，2 位學員，資料待補 1 位，資料已填 1 位，尚未投保或處理中 1 位，已投保 1 位/)
assert.match(html,/2026-10-17：2 位學員/)
assert.match(html,/2026-10-18，0 位學員/)
assert.match(html,/清除日期篩選/)
assert.match(html,/aria-pressed="true"/)
const flagged={'2026-10-17':{total:3,missing:2,filled:1,outstanding:1,insured:1,ineligible:1}}
const withFlagged=renderToStaticMarkup(Calendar({counts:flagged,selectedDate:'',onSelect(){}}))
assert.match(withFlagged,/2026-10-17，3 位學員，資料待補 2 位，資料已填 1 位，尚未投保或處理中 1 位，已投保 1 位，不符投保資格 1 位/)
assert.match(withFlagged,/>不符<\/span>/)
assert.match(renderToStaticMarkup(Calendar({counts,showIneligible:true,selectedDate:'',onSelect(){}})),/不符投保資格 0 位/)
const buttons=[]
function walk(node){if(!node||typeof node!=='object')return;if(node.type==='button')buttons.push(node);React.Children.forEach(node.props?.children,walk)}
walk(tree)
buttons.find(button=>button.props['aria-label']?.startsWith('2026-10-17，')).props.onClick()
assert.equal(selected.pop(),'')
buttons.find(button=>button.props['aria-label']==='保險月曆下一個月').props.onClick()
assert.equal(month,'2026-11');assert.equal(selected.pop(),'')
console.log('PASS insurance calendar: leap dates, Sunday alignment, server day counts, independent data/insurance counts, selected date and month navigation')
