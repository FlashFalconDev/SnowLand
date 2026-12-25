const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json'))
const ts=req('typescript')
const read=file=>fs.readFileSync(path.join(root,file),'utf8')
const compile=code=>ts.transpileModule(code,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText

// 頭像白名單：只接受 LINE 圖片 CDN 的純 https 網址，其餘一律回空字串（顯示預設頭像）。
const api=(()=>{const context=vm.createContext({exports:{},require:()=>({default:{}}),URL});vm.runInContext(compile(read('src/admin/api/chatSupport.ts')),context);return context.exports})()
const ok='https://profile.line-scdn.net/synthetic-avatar'
assert.equal(api.safeLineAvatarUrl(ok),ok)
for(const bad of ['',null,undefined,5,'http://profile.line-scdn.net/a','https://evil.example/a','https://line-scdn.net.evil.example/a','https://u:p@profile.line-scdn.net/a','https://profile.line-scdn.net:8443/a','javascript:alert(1)','data:image/png;base64,AAAA','https://profile.line-scdn.net/a b','https://profile.line-scdn.net/a"x','https://profile.line-scdn.net/a#f','x'.repeat(600)])
  assert.equal(api.safeLineAvatarUrl(bad),'',String(bad))

const page=read('src/admin/pages/ChatSupportPage.tsx')
// 圖片只在通過白名單時才渲染；不送 referrer；載入失敗退回預設。
assert.match(page,/safeLineAvatarUrl\(session\.line_profile\?\.avatar_url\)/)
assert.match(page,/referrerPolicy="no-referrer"/)
assert.match(page,/onError=\{\(\) => setFailed\(true\)\}/)
assert.match(page,/data-testid="line-avatar-default"/)
// 三種類型提示與「不保存內容」說明。
for(const text of ['客人傳送了圖片','客人傳送了貼圖','客人傳送了影片','內容不在後台保存'])assert.ok(page.includes(text),text)
// 顯示名稱優先用 LINE 顯示名稱，沒有時沿用原本的顯示規則（不用其他個資補）。
assert.match(page,/const lineName = session\.line_profile\?\.display_name\?\.trim\(\)\s+if \(lineName\) return lineName\s+if \(session\.contact_name\)/)
// 更新 LINE 資料只在使用者按下按鈕時送出，沒有自動觸發。
assert.match(page,/onClick=\{\(\) => profileMutation\.mutate\(\)\}/)
assert.equal((page.match(/profileMutation\.mutate\(/g)||[]).length,1)
assert.doesNotMatch(page,/refetchInterval|setInterval|location\.reload/)
assert.match(read('src/admin/api/chatSupport.ts'),/\/chat-support\/\$\{id\}\/refresh-profile\//)
console.log('chat support LINE inbox checks passed')
