const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const read = file => fs.readFileSync(path.resolve(__dirname, '../src/admin', file), 'utf8')
const context = vm.createContext({ exports: {} })
vm.runInContext(ts.transpileModule(read('orderListStudentName.ts'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText, context)
const { orderListStudentName } = context.exports

assert.equal(orderListStudentName({ display_name: '王小明', user_name: 'Google使用者' }), '王小明')
assert.equal(orderListStudentName({ display_name: '', user_name: 'Google使用者' }), 'Google使用者')
assert.equal(orderListStudentName({ user_name: '舊 API 會員' }), '舊 API 會員')
assert.equal(orderListStudentName({}), '')

const page = read('pages/OrdersPage.tsx')
assert.ok(page.includes("from '../orderListStudentName'"), 'OrdersPage 要使用共用函式')
assert.ok(page.includes('orderListStudentName(order)'), '學員欄要呼叫 orderListStudentName')
assert.ok(!page.includes('order.display_name'), 'OrdersPage 不再直接拼 display_name')
assert.ok(page.includes("{order.user_name || '訪客'}"), '詳情「訂購會員」維持 user_name')
console.log('PASS order list student name helper and OrdersPage wiring')
