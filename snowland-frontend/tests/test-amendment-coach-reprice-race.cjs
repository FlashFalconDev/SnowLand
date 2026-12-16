const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const { QueryClient, QueriesObserver } = require('@tanstack/query-core')
const source = fs.readFileSync(path.join(__dirname, '../src/admin/components/OrderAmendmentDialog.tsx'), 'utf8')
const snippet = source.slice(source.indexOf('  const openMenu'), source.indexOf('  const optionPricesFailed'))
const compiled = ts.transpileModule(snippet + '\nreturn {openMenu, priceQueries, startReprice: typeof startReprice === "undefined" ? undefined : startReprice}', {compilerOptions: {target: ts.ScriptTarget.ES2022}}).outputText
// Module-level lines (the run counter) are compiled once so every simulated dialog shares them, like the real module.
const prelude = ts.transpileModule((source.match(/^let repriceSeq.*$/m) || [''])[0], {compilerOptions: {target: ts.ScriptTarget.ES2022}}).outputText
const render = new Function(prelude + '; return function (selected, draft, orderId, openedMenus, setOpenedMenus, repriceRun, setRepriceRun, useQueries, fetchOrderAmendmentOptionPrices) {' + compiled + '}')()
const flush = () => new Promise(resolve => setTimeout(resolve, 20))

function setup() {
  const client = new QueryClient()
  let observer = new QueriesObserver(client, [])
  let unsubscribe = observer.subscribe(() => {})
  let menus = [], run = 0
  const calls = []
  const view = (selected, coachId, ticked) => render(
    selected, {is_preferred_coach: true, preferred_coach_id: coachId, reprice_coach_fee: ticked}, 1,
    menus, next => {menus = next(menus)}, run, next => {run = typeof next === "function" ? next(run) : next},
    ({queries}) => { observer.setQueries(queries); return observer.getCurrentResult() },
    (_order, _res, field, _booking, coach) => new Promise((resolve, reject) => calls.push({field, coach, resolve, reject})))
  return {
    view, calls,
    // Checking the box: bump the request run (fixed code) or open the menu (old code), then render again.
    tick(selected, coachId) {
      const api = view(selected, coachId, false)
      if (api.startReprice) api.startReprice(); else api.openMenu('coach_reprice', undefined, coachId)
      return view(selected, coachId, true)
    },
    // Close the dialog and open a new one: fresh component state, same query cache and same module.
    reopen() {unsubscribe(); observer = new QueriesObserver(client, []); unsubscribe = observer.subscribe(() => {}); menus = []; run = 0},
    close() {unsubscribe(); client.clear()}
  }
}

const repriceData = api => api.priceQueries.find(q => q.data?.coach_reprice)?.data.coach_reprice

const cases = [
  ['uncheck then re-check while the first quote is pending ignores the old response', async c => {
    c.tick(11, 51)
    await flush()
    c.view(11, 51, false)
    await flush()
    c.tick(11, 51)
    await flush()
    assert.equal(c.calls.length, 2)
    c.calls[1].resolve({coach_reprice: {51: 2600}})
    await flush()
    c.calls[0].resolve({coach_reprice: {51: 1400}})
    await flush()
    assert.deepEqual(repriceData(c.view(11, 51, true)), {51: 2600})
  }],
  ['re-checking after a finished quote asks the server again', async c => {
    c.tick(11, 51)
    await flush()
    c.calls[0].resolve({coach_reprice: {51: 1400}})
    await flush()
    c.view(11, 51, false)
    await flush()
    c.tick(11, 51)
    await flush()
    assert.equal(c.calls.length, 2)
    c.calls[1].resolve({coach_reprice: {51: 2600}})
    await flush()
    assert.deepEqual(repriceData(c.view(11, 51, true)), {51: 2600})
  }],
  ['closing and reopening the dialog never reuses an earlier dialog request', async c => {
    c.tick(11, 51)
    await flush()
    c.reopen()
    c.tick(11, 51)
    await flush()
    assert.equal(c.calls.length, 2)
    c.calls[1].resolve({coach_reprice: {51: 2600}})
    await flush()
    c.calls[0].resolve({coach_reprice: {51: 1400}})
    await flush()
    assert.deepEqual(repriceData(c.view(11, 51, true)), {51: 2600})
  }],
  ['an unchecked reservation sends no coach_reprice request', async c => {
    c.view(11, 51, false)
    c.view(22, 51, false)
    await flush()
    assert.equal(c.calls.length, 0)
  }],
  ['switching coach quotes only the new coach and ignores the old coach failure', async c => {
    c.tick(11, 51)
    await flush()
    c.view(11, 52, false)
    await flush()
    c.tick(11, 52)
    await flush()
    assert.deepEqual(c.calls.map(x => x.coach), [51, 52])
    c.calls[0].reject(new Error('old coach failed'))
    c.calls[1].resolve({coach_reprice: {52: 900}})
    await flush()
    const api = c.view(11, 52, true)
    assert.equal(api.priceQueries.some(q => q.isError), false)
    assert.deepEqual(repriceData(api), {52: 900})
  }]
]

async function main() {
  let failures = 0
  for (const [name, run] of cases) {
    const c = setup()
    try { await run(c); console.log('PASS', name) }
    catch (error) { failures++; console.log('FAIL', name, error.message) }
    finally { c.close() }
  }
  process.exitCode = failures ? 1 : 0
}
main()
