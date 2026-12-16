const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const { QueryClient, QueriesObserver } = require('@tanstack/query-core')
const source = fs.readFileSync(path.join(__dirname, '../src/admin/components/OrderAmendmentDialog.tsx'), 'utf8')
const snippet = source.slice(source.indexOf('  const openMenu'), source.indexOf('  const optionPricesFailed'))
const compiled = ts.transpileModule(snippet + '\nreturn {openMenu, priceQueries}', {compilerOptions: {target: ts.ScriptTarget.ES2022}}).outputText
const render = new Function('selected', 'draft', 'orderId', 'openedMenus', 'setOpenedMenus', 'useQueries', 'fetchOrderAmendmentOptionPrices', compiled)
const flush = () => new Promise(resolve => setTimeout(resolve, 20))

function setup() {
  const client = new QueryClient()
  const observer = new QueriesObserver(client, [])
  const unsubscribe = observer.subscribe(() => {})
  let menus = [], fee = 1400, calls = 0
  return {
    // ticked: whether the reservation's "reprice coach fee" box is checked
    state(selected, ticked) {
      return render(selected, {reprice_coach_fee: ticked}, 1, menus, next => {menus = next(menus)}, ({queries}) => {
        observer.setQueries(queries)
        return observer.getCurrentResult()
      }, async () => {
        calls++
        return {coach_reprice: {51: fee}}
      })
    },
    changeFee() {fee = 2600},
    calls() {return calls},
    close() {unsubscribe(); client.clear()}
  }
}

const cases = [
  ['unticking then re-ticking quotes the designation fee again', async current => {
    current.state(11, false)
    await flush()
    current.changeFee()
    current.state(11, true).openMenu('coach_reprice', undefined, 51)
    current.state(11, true)
    await flush()
    assert.equal(current.state(11, true).priceQueries[0].data.coach_reprice[51], 2600)
    assert.equal(current.calls(), 2)
  }],
  ['returning to an unchecked reservation sends no coach_reprice request', async current => {
    current.state(22, false)
    await flush()
    current.state(11, false)
    await flush()
    assert.equal(current.calls(), 1)
  }]
]

async function main() {
  let failures = 0
  for (const [name, run] of cases) {
    const current = setup()
    try {
      current.state(11, true).openMenu('coach_reprice', undefined, 51)
      current.state(11, true)
      await flush()
      assert.equal(current.calls(), 1)
      await run(current)
      console.log('PASS', name)
    } catch (error) {
      failures++
      console.log('FAIL', name, error.message)
    } finally {current.close()}
  }
  process.exitCode = failures ? 1 : 0
}
main()
