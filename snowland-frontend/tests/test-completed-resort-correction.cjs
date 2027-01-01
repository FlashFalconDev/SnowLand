// 已完課單組更正實際雪場：只有已完課、有修改權限、非跨訂單團體班才顯示；不自動重試。
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')

const admin = file => fs.readFileSync(path.join(__dirname, '../src/admin', file), 'utf8')
const component = admin('components/CompletedResortCorrection.tsx')
const orders = admin('pages/OrdersPage.tsx')
const api = admin('api/orders.ts')

const compiled = ts.transpileModule(component.slice(component.indexOf('export function applyCorrectedResort'), component.indexOf('const field =')), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const exported = {}
new Function('exports', compiled)(exported)
const { canCorrectCompletedResort, applyCorrectedResort } = exported

// 已完課且有權限才可更正；未完課、無權限、跨訂單團體班都不顯示。
assert.equal(canCorrectCompletedResort(true, 'completed', null), true)
assert.equal(canCorrectCompletedResort(true, 'completed', undefined), true)
assert.equal(canCorrectCompletedResort(false, 'completed', null), false, '無修改權限')
for (const status of ['auto_assigned', 'manually_assigned', 'form_filled', 'cancelled', 'deleted']) {
  assert.equal(canCorrectCompletedResort(true, status, null), false, status)
}
assert.equal(canCorrectCompletedResort(true, 'completed', 12), false, '跨訂單團體班')

// OrdersPage 逐組掛上元件，並綁修改權限、非編輯中。多組時每組各自一個按鈕，用該組的 id。
assert.match(orders, /canCorrectCompletedResort\(canEdit && !editing, r\.status, r\.shared_course_class_id\)/)
assert.match(orders, /<CompletedResortCorrection orderId=\{order\.id\} reservationId=\{r\.id\}/)

// API：選單用 GET、儲存用 POST，只帶這一組與所選雪場、原因。
assert.match(api, /get\(`\/orders\/\$\{orderId\}\/correct-course-resort\/`, \{\s*params: \{ reservation_id: reservationId \}/)
assert.match(api, /post\(`\/orders\/\$\{orderId\}\/correct-course-resort\/`, input\)/)

// 不自動重試／重抓／輪詢：選單由按鈕觸發的 mutation 載入，沒有 useQuery、refetch、interval、reload。
assert.doesNotMatch(component, /invalidateQueries|useQuery|refetch|setInterval|setTimeout|location\.(reload|href|assign)|retry/)
assert.match(component, /onClick=\{\(\) => load\.mutate\(\)\}/)
// 必填原因與雪場，送出前停用按鈕。
assert.match(component, /disabled=\{save\.isPending \|\| !resortId \|\| !reason\.trim\(\)\}/)

// 儲存後只用回應更新已載入的訂單資料（詳情、列表分頁、陣列），其他訂單與其他組維持原樣，不重抓。
const order = { id: 5, reservations: [{ id: 1, resort: 'A' }, { id: 2, resort: 'A' }] }
const patched = applyCorrectedResort(order, 5, 2, 'B')
assert.deepEqual(patched.reservations.map(r => r.resort), ['A', 'B'])
assert.equal(order.reservations[1].resort, 'A', '不改原物件')
const page = { data: { results: [{ id: 9, reservations: [{ id: 2, resort: 'A' }] }, order], count: 2 } }
const patchedPage = applyCorrectedResort(page, 5, 2, 'B')
assert.equal(patchedPage.data.results[0], page.data.results[0], '其他訂單沿用原物件')
assert.equal(patchedPage.data.results[1].reservations[1].resort, 'B')
assert.equal(applyCorrectedResort(page, 77, 2, 'B'), page, '找不到訂單時不變')
assert.equal(applyCorrectedResort(undefined, 5, 2, 'B'), undefined)
assert.match(component, /setQueriesData\(\{ queryKey: \['admin', 'orders'\] \}/)
// 跨校區：選項顯示所屬校區，文案說明訂單校區與收款帳戶不變。
assert.match(component, /option\.campus_names\?\.length/)
assert.match(component, /訂單校區、價格、付款、帳務、薪資、教練與其他組都不會變，客人看到的收款帳戶也維持原單/)
// 外幣單／未付清／有待收款：後端回 blocked_reason，畫面不開表單，只在按鈕下顯示原因。
assert.match(api, /blocked_reason\?: string/)
assert.match(component, /if \(result\.blocked_reason\) \{ setLoadError\(result\.blocked_reason\); return \}/)
assert.match(component, /<p role="alert"[^>]*>\{loadError\}<\/p>/)
assert.match(component, /\{savedResortName && <p role="status"/)
assert.match(component, /如果每日報表已提供給雪場，請自行通知雪場更正/)
console.log('completed resort correction ok')
