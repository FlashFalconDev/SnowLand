process.env.TZ = 'Asia/Taipei'
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), Module = require('node:module'), vm = require('node:vm')
const root = path.resolve(__dirname, '..'), req = Module.createRequire(path.join(root, 'package.json'))
const React = req('react'), ts = req('typescript'), { renderToStaticMarkup } = req('react-dom/server')
const read = file => fs.readFileSync(path.join(root, file), 'utf8')
const parse = file => { const source = read(file); return { source, ast: ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX) } }
const compile = code => ts.transpileModule(code, { compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText
const pick = ({ ast }, name) => { const fn = ast.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === name); assert.ok(fn, `need actual ${name}`); return fn.getText(ast) }
const fresh = obj => JSON.parse(JSON.stringify(obj))

// 1. schedule.ts: old responses without `holds` must still load as an empty array.
const api = parse('src/admin/api/schedule.ts')
let reply
const actx = vm.createContext({ exports: {}, adminApi: { get: async () => reply } })
vm.runInContext(compile(pick(api, 'fetchScheduleCalendar') + ';exports.fetch=fetchScheduleCalendar'), actx)

// 2. Real scheduleHolds.tsx module, rendered.
const load = () => {
  const context = vm.createContext({ React, exports: {}, require: () => React, Intl, Date, Map })
  vm.runInContext(compile(read('src/admin/pages/scheduleHolds.tsx')), context)
  return context.exports
}
const holds = load()
const page = parse('src/admin/pages/SchedulingPage.tsx')
const mctx = vm.createContext({ exports: {} })
vm.runInContext(compile(pick(page, 'scheduleTimeRangeError') + ';' + pick(page, 'matchesScheduleStartTime') + ';exports.m=matchesScheduleStartTime'), mctx)
const matches = mctx.exports.m

const hold = (id, over = {}) => ({
  id, staff_link_id: id + 100, link_title: `連結${id}`, campus_id: 1, date: '2026-12-20', start_time: '09:00', end_time: '13:00',
  resort: { id: 1, name: '白馬' }, course_template_id: 1, course_name: '半天課', expires_at: '2026-12-20T10:30:00+09:00',
  created_by: '小陌', coaches: [{ id: 5, name: '王教練' }], ...over,
})
const all = [
  hold(1),
  hold(2, { start_time: '14:00', end_time: '17:00', coaches: [{ id: 6, name: '李教練' }] }),
  hold(3, { date: '2026-12-21', resort: { id: 2, name: '野澤' }, coaches: [] }),
  hold(4, { date: '2026-12-21', link_title: '', created_by: '', coaches: [] }),
]
const none = { resort: '', coach: '', timeFrom: '', timeTo: '' }
const ids = (map, date) => fresh((map.get(date) || []).map(h => h.id))
const group = filters => holds.groupHoldsByDate(all, { ...none, ...filters }, matches)

;(async () => {
  reply = { data: { list: [{ id: 1 }], total: 1 } }
  const old = await actx.exports.fetch()
  assert.deepEqual(fresh(old.holds), [], 'missing holds => []')
  assert.equal(old.bookings.length, 1)
  reply = { data: { list: [], total: 0, holds: [{ id: 7, date: '2026-12-20' }] } }
  assert.equal((await actx.exports.fetch()).holds[0].id, 7)
  reply = {}
  assert.deepEqual(fresh((await actx.exports.fetch()).holds), [], 'missing data => []')

  // grouping and filters (resort / coach / start time)
  let g = group({})
  assert.deepEqual([ids(g, '2026-12-20'), ids(g, '2026-12-21')], [[1, 2], [3, 4]])
  assert.deepEqual(ids(group({ resort: '野澤' }), '2026-12-21'), [3])
  assert.deepEqual(ids(group({ resort: '野澤' }), '2026-12-20'), [])
  g = group({ coach: '王教練' })
  assert.deepEqual([ids(g, '2026-12-20'), ids(g, '2026-12-21')], [[1], []], 'coach filter hides other / unassigned coaches')
  assert.deepEqual(ids(group({ timeFrom: '12:00' }), '2026-12-20'), [2])
  assert.deepEqual(ids(group({ timeTo: '10:00' }), '2026-12-20'), [1])
  assert.deepEqual(ids(group({ timeFrom: '12:00', coach: '王教練' }), '2026-12-20'), [])

  // badges
  const badge = (count, layout) => renderToStaticMarkup(React.createElement(holds.HoldBadge, { count, layout }))
  assert.equal(badge(0, 'month'), '')
  const month = badge(2, 'month')
  assert.match(month, /data-testid="hold-badge"/)
  assert.match(month, /<span class="sm:hidden">保留 <\/span><span class="hidden sm:inline">保留中（待建立）<\/span>2</)
  assert.match(badge(3, 'day'), /保留中（待建立）3 堂/)
  assert.equal(holds.holdAriaSuffix(0), '')
  assert.equal(holds.holdAriaSuffix(2), '，保留中（待建立）2 堂')
  assert.ok(page.source.includes('holdAriaSuffix(holdsByDate.get(cell.dateStr)'), 'month aria-label carries the hold count')

  // day detail: real rendering, empty title / coaches, display only
  const list = renderToStaticMarkup(React.createElement(holds.HoldList, { holds: group({}).get('2026-12-21') }))
  assert.match(list, /data-testid="hold-list"/)
  assert.match(list, /09:00–13:00 · 野澤 · 半天課/)
  assert.match(list, /連結：連結3 · 建立者：小陌/)
  assert.match(list, /連結：#104 · 建立者：—/, 'empty title falls back to #id, empty creator to dash')
  assert.doesNotMatch(list, /教練：/, 'no coaches => no coach text')
  const withCoach = renderToStaticMarkup(React.createElement(holds.HoldList, { holds: [hold(1, { coaches: [{ id: 5, name: '王教練' }, { id: 6, name: '教練 #6' }] })] }))
  assert.match(withCoach, /教練：王教練、教練 #6/)
  assert.match(withCoach, /保留至 2026\/12\/20.09:30.{0,3}(GMT|UTC)\+8/)
  const replacementHold = hold(1, { kind: 'coach_transfer', staff_link_id: null, date: '2026-12-21',
    coaches: [{ id: 6, name: '接手教練乙' }] })
  const replacementDate = holds.groupHoldsByDate([hold(1), replacementHold], { ...none, coach: '接手教練乙' }, matches)
  assert.deepEqual(ids(replacementDate, '2026-12-20'), [])
  assert.deepEqual(ids(replacementDate, '2026-12-21'), [1])
  const replacementList = renderToStaticMarkup(React.createElement(holds.HoldList, { holds: [replacementHold] }))
  assert.match(replacementList, /接手保留 · 教練：接手教練乙/)
  assert.doesNotMatch(replacementList, /連結：|建立者：/)
  assert.doesNotMatch(list + withCoach, /<button|<a |onClick|href=/, 'holds are display only')
  assert.equal(renderToStaticMarkup(React.createElement(holds.HoldList, { holds: [] })), '')

  // expiry formatting: browser time zone, zone name shown, midnight is 00 not 24
  assert.equal(holds.formatHoldExpiry('not-a-date'), 'not-a-date')
  assert.match(holds.formatHoldExpiry('2026-12-20T10:30:00+09:00'), /09:30.*(GMT|UTC)\+8/)
  assert.match(holds.formatHoldExpiry('2026-12-20T00:05:00+08:00'), /00:05/)
  assert.doesNotMatch(holds.formatHoldExpiry('2026-12-20T00:05:00+08:00'), /24:/)
  const tokyo = spawn => require('node:child_process').spawnSync(process.execPath, ['-e', spawn], { env: { ...process.env, TZ: 'Asia/Tokyo' }, encoding: 'utf8' })
  const out = tokyo(`const ts=require(${JSON.stringify(require.resolve('typescript', { paths: [root] }))});const vm=require('vm');const c=vm.createContext({exports:{},Intl,Date,Map,require:()=>({})});vm.runInContext(ts.transpileModule(require('fs').readFileSync(${JSON.stringify(path.join(root, 'src/admin/pages/scheduleHolds.tsx'))},'utf8'),{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText,c);console.log(c.exports.formatHoldExpiry('2026-12-20T10:30:00+09:00'));console.log(c.exports.formatHoldExpiry('2026-12-20T00:05:00+09:00'))`)
  assert.equal(out.status, 0, out.stderr)
  const [t1, t2] = out.stdout.trim().split('\n')
  assert.match(t1, /10:30.*(GMT|UTC)\+9/, 'Asia/Tokyo browser shows its own zone'); assert.match(t2, /00:05/); assert.doesNotMatch(t2, /24:/)
  assert.ok(read('src/admin/pages/scheduleHolds.tsx').includes("hourCycle: 'h23'"))

  // SchedulingPage wiring: holds never merge into bookings; resort dropdown includes hold-only resorts; filters shared
  const s = page.source
  assert.ok(s.includes('...(scheduleData?.holds || []).map((hold) => hold.resort.name)'), 'resort dropdown includes hold-only resorts')
  assert.ok(s.includes('{ resort: resortFilter, coach: coachFilter, timeFrom, timeTo }'), 'holds use resort + coach + start-time filters')
  assert.ok(s.includes('const bookings = scheduleData?.bookings || []'), 'bookings come only from list')
  assert.ok(!/holds\)?\.(push|concat)|filteredBookings.*holds/.test(s), 'holds never merge into bookings')

  // Invalidation: after create / update / release the calendar cache is refreshed
  const calls = []
  holds.invalidateAfterHoldChange({ invalidateQueries: f => calls.push(fresh(f.queryKey)) }, ['admin', 'staff-booking-links'])
  assert.deepEqual(calls, [['admin', 'staff-booking-links'], ['admin', 'bookings']])
  const ops = parse('src/admin/pages/OperationsHubPage.tsx')
  const hubSource = ops.source
  for (const name of ['create', 'update', 'release']) {
    const start = hubSource.indexOf(`const ${name} = useMutation(`)
    assert.ok(start > 0, name)
    const body = hubSource.slice(start, hubSource.indexOf('onError', start))
    assert.ok(/onSuccess:[\s\S]*invalidateAfterHoldChange\(qc, linksKey\)/.test(body), `${name}.onSuccess invalidates the calendar`)
  }
  assert.ok(/import \{ invalidateAfterHoldChange \} from '.\/scheduleHolds'/.test(hubSource))
  console.log('PASS schedule holds: rendering, filters, Tokyo/Taipei expiry, no actions, invalidate after create/update/release')
})().catch(error => { console.error(error); process.exit(1) })
