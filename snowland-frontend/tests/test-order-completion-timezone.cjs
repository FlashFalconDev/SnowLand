const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const filename = 'OrdersPage.tsx'
const source = fs.readFileSync(path.join(__dirname, '../src/admin/pages', filename), 'utf8')
const ast = ts.createSourceFile(filename, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
let completion
function visit(node) {
  if (ts.isVariableDeclaration(node) && node.name.getText(ast) === 'canComplete') {
    completion = node.initializer.getText(ast)
  }
  ts.forEachChild(node, visit)
}
visit(ast)
assert.ok(completion, 'the order detail completion gate must be exercised')

const regions = ['Asia/Taipei', 'Asia/Tokyo', 'America/Vancouver']
const cases = [
  { name: 'Japan winter', date: '2030-01-15', end: '15:00:00', instant: '2030-01-15T06:00:00Z' },
  { name: 'next day in Japan', date: '2030-01-16', end: '00:30:00', instant: '2030-01-15T15:30:00Z' },
  { name: 'Alberta daylight saving', date: '2024-07-15', end: '15:00:00', instant: '2024-07-15T21:00:00Z' },
]

const priorTimezone = process.env.TZ
try {
  for (const zone of regions) {
    process.env.TZ = zone
    assert.equal(Intl.DateTimeFormat().resolvedOptions().timeZone, zone)
    for (const { name, date, end, instant } of cases) {
      for (const offset of [-60000, 0, 60000]) {
        const completionNow = Date.parse(instant) + offset
        const base = {
          canEdit: true, editing: false, completionNow, order: { payment_status: 'paid' },
          r: { status: 'manually_assigned', preferred_coach_id: 1, completion_available_at: instant,
                bookings: [{ date, end_time: end }] },
          formatTime: time => time.slice(0, 5),
          Date: class extends Date { static now() { return completionNow } },
        }
        assert.equal(vm.runInNewContext(completion, base), offset >= 0, [zone, name, offset].join(' / '))
        if (offset === 0) {
          assert.equal(vm.runInNewContext(completion, { ...base, canEdit: false }), false)
          assert.equal(vm.runInNewContext(completion, { ...base, editing: true }), false)
          assert.equal(vm.runInNewContext(completion, {
            ...base, r: { ...base.r, completion_available_at: null },
          }), false)
        }
      }
    }
  }
} finally {
  if (priorTimezone === undefined) delete process.env.TZ
  else process.env.TZ = priorTimezone
}
console.log('Completion visibility checked across 3 browser zones and 3 lesson boundaries')
