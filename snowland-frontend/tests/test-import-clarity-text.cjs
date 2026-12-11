const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const admin = path.resolve(__dirname, '../src/admin')
const read = file => fs.readFileSync(path.join(admin, file), 'utf8')

// Order detail shows the import file's order number only when there is one.
const orders = read('pages/OrdersPage.tsx')
assert.match(orders, /\{order\.source_order_number && <div[^\n]*>原匯入訂單編號<\/span>[^\n]*\{order\.source_order_number\}/)
assert.match(read('api/orders.ts'), /source_order_number\?: string/)

// Scheduling help text matches booking/scheduler.py: season hours (band) before weekly hours, course order and weight.
// Updated for season fairness (PR5): the weekly window is no longer the first load comparison.
const workload = read('components/CoachWorkloadPanel.tsx')
assert.match(workload, /新單、AI 排課和教練拒接後重派都用同一套順序/)
assert.match(workload, /① 同一張單的連續天盡量排同一位教練，只有這位教練的整季時數（調整後）比最少的人多出超過差距帶/)
assert.match(workload, /③ 整季時數[\s\S]*④ 單板占比[\s\S]*⑤ 該堂那一週已排的時數。⑥ 課程接課順序。⑦ 分派權重/)
assert.doesNotMatch(workload, /同順位才比較系統已排時數|再依可直接接課、課程接課順序和分派權重挑選|時數相同才看雪場優先順序/)
const coaches = read('pages/CoachesPage.tsx')
assert.match(coaches, /最後才比分數；系統不會自動調整分數/)
assert.match(coaches, /只在整季時數、單板占比、該週時數和接課順序都相同時才比較/)
