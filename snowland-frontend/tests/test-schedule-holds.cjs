process.env.TZ = 'Asia/Taipei'
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), Module = require('node:module'), vm = require('node:vm')
const root = path.resolve(__dirname, '..'), req = Module.createRequire(path.join(root, 'package.json')), ts = req('typescript')
const parse = file => { const source = fs.readFileSync(path.join(root, file), 'utf8'); return { source, ast: ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX) } }
const pick = ({ ast, source }, name) => { const fn = ast.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === name); assert.ok(fn, `need actual ${name}`); return fn.getText(ast) }
const run = (code, ctx) => vm.runInContext(ts.transpileModule(code, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText, ctx)

// 1. schedule.ts: old responses without `holds` must still load as an empty array.
const api = parse('src/admin/api/schedule.ts')
let reply
const ctx = vm.createContext({ exports: {}, adminApi: { get: async () => reply } })
run(pick(api, 'fetchScheduleCalendar') + ';exports.fetch=fetchScheduleCalendar', ctx)
;(async () => {
  reply = { data: { list: [{ id: 1 }], total: 1 } }
  const old = await ctx.exports.fetch()
  assert.deepEqual(JSON.parse(JSON.stringify(old.holds)), [], 'missing holds => []')
  assert.equal(old.bookings.length, 1)
  reply = { data: { list: [], total: 0, holds: [{ id: 7, date: '2026-12-20' }] } }
  assert.equal((await ctx.exports.fetch()).holds[0].id, 7)
  reply = {}
  assert.deepEqual(JSON.parse(JSON.stringify((await ctx.exports.fetch()).holds)), [], 'missing data => []')
  assert.ok(api.source.includes('export interface ScheduleHold') && api.source.includes('holds: ScheduleHold[]'))

  // 2. SchedulingPage: expiry uses the browser's local time and names the zone.
  const page = parse('src/admin/pages/SchedulingPage.tsx')
  const pctx = vm.createContext({ exports: {}, Intl, Date })
  run(pick(page, 'formatHoldExpiry') + ';exports.fmt=formatHoldExpiry', pctx)
  const taipei = pctx.exports.fmt('2026-12-20T10:30:00+09:00')
  assert.match(taipei, /09:30/); assert.match(taipei, /GMT\+8|UTC\+8/)
  assert.equal(pctx.exports.fmt('not-a-date'), 'not-a-date')

  // 3. Badge + day detail are separate from bookings and carry no edit / completion actions.
  const s = page.source
  assert.equal((s.match(/data-testid="hold-badge"/g) || []).length, 2, 'badge in both calendar layouts')
  assert.ok(s.includes('保留中（待建立）{holdsByDate.get(cell.dateStr)?.length}'), 'badge carries the count')
  const detail = s.slice(s.indexOf('data-testid="hold-list"'), s.indexOf('{!selectedDate ? ('))
  for (const text of ['hold.link_title', 'hold.start_time', 'hold.end_time', 'hold.resort.name', 'hold.course_name', 'hold.coaches', '保留至 {formatHoldExpiry(hold.expires_at)}']) assert.ok(detail.includes(text), text)
  assert.ok(!/<button|onClick|<Link/.test(detail), 'holds are display only: no edit / complete / open buttons')
  assert.ok(!/\.\.\.\(?(scheduleData\?\.)?holds\b|holds\)?\.(push|concat)|filteredBookings[^\n]*holds/.test(s), 'holds never merge into bookings')
  assert.ok(s.includes('if (resortFilter && hold.resort.name !== resortFilter) continue'))
  console.log('PASS schedule holds: empty default, badge + detail, local-time expiry with zone, no actions')
})().catch(error => { console.error(error); process.exit(1) })
