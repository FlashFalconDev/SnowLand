const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const admin = path.resolve(__dirname, '../src/admin')
const read = file => fs.readFileSync(path.join(admin, file), 'utf8')

// Order detail shows the import file's order number only when there is one.
const orders = read('pages/OrdersPage.tsx')
assert.match(orders, /\{order\.source_order_number && <div[^\n]*>原匯入訂單編號<\/span>[^\n]*\{order\.source_order_number\}/)
assert.match(read('api/orders.ts'), /source_order_number\?: string/)

// Scheduling help text matches booking/scheduler.py: weekly hours before course order and weight.
const workload = read('components/CoachWorkloadPanel.tsx')
assert.match(workload, /同一張單的連續天盡量排同一位教練；可直接接課的優先；再比該堂所在那一週（週一到週日）已排的時數，越少越優先；時數相同時才看課程接課順序，再看分派權重/)
assert.match(workload, /分派權重不會依整季累計時數自動調整，也不分單板／雙板/)
assert.match(workload, /先看接課狀態，再比該堂那一週已排的時數（越少越優先），時數相同才看雪場優先順序及分派權重/)
assert.doesNotMatch(workload, /同順位才比較系統已排時數|再依可直接接課、課程接課順序和分派權重挑選/)
const coaches = read('pages/CoachesPage.tsx')
assert.match(coaches, /時數相同才比分數；系統不會自動調整分數/)
assert.match(coaches, /只在該週已排時數相同時才比較/)
