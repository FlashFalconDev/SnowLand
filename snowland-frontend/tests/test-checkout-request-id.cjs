const assert = require('node:assert/strict')
const { webcrypto } = require('node:crypto')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const ts = require('typescript')

const source = readFileSync(path.join(__dirname, '../src/api/booking.ts'), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
})

function loadBookingApiForTab() {
  const storage = new Map()
  const sessionStorage = {
    getItem: key => storage.get(key),
    setItem: (key, value) => storage.set(key, value),
  }
  const axios = { default: { post: (url, body) => ({ url, body }) } }
  return () => {
    const context = vm.createContext({
      exports: {}, require: name => {
        assert.equal(name, './axios')
        return axios
      },
      crypto: webcrypto, TextEncoder, sessionStorage,
    })
    vm.runInContext(outputText, context)
    return context.exports
  }
}

const cart = [{ id: 'qa-cart', coach: 'any', peopleCount: 1, courses: [{ date: '2027-02-12' }] }]
const checkout = { cart, currency: 'TWD', reward_points: 0 }
const quote = { loyalty_revision: 1, loyalty_discount: 0 }

test('changing language before the new price preview returns reuses the same checkout ID', async () => {
  const load = loadBookingApiForTab()
  const bookingApi = load()
  const first = { ...checkout, ...quote, checkout_locale: 'en' }
  const firstId = await bookingApi.checkoutRequestId(first)
  assert.ok(firstId)
  const submitted = await bookingApi.createReservation({ ...first, checkout_request_id: firstId })
  assert.equal(submitted.body.loyalty_revision, quote.loyalty_revision)
  assert.equal(submitted.body.loyalty_discount, quote.loyalty_discount)

  const reopened = load()
  const retry = { ...checkout, checkout_locale: 'ja' }
  const retryId = await reopened.checkoutRequestId(retry)
  assert.equal(retryId, firstId)
  const request = await reopened.createReservation({ ...retry, checkout_request_id: retryId })
  assert.equal(request.body.checkout_locale, 'ja')
})

test('receiving a price preview after sending an order preserves the checkout ID', async () => {
  const { checkoutRequestId } = loadBookingApiForTab()()
  const firstId = await checkoutRequestId(checkout)
  assert.ok(firstId)
  assert.equal(await checkoutRequestId({ ...checkout, ...quote }), firstId)
})

const changedDetails = {
  headcount: { cart: [{ ...cart[0], peopleCount: 2 }] },
  'lesson date': { cart: [{ ...cart[0], courses: [{ date: '2027-02-13' }] }] },
  'reward points': { reward_points: 50 },
}
for (const [detail, change] of Object.entries(changedDetails)) {
  test(`changing ${detail} uses a new checkout ID`, async () => {
    const { checkoutRequestId } = loadBookingApiForTab()()
    const firstId = await checkoutRequestId(checkout)
    const changedId = await checkoutRequestId({ ...checkout, ...change })
    assert.ok(firstId && changedId)
    assert.notEqual(changedId, firstId)
  })
}
