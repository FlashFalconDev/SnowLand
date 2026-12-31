const assert = require('node:assert/strict')
const { webcrypto } = require('node:crypto')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const source = readFileSync(path.join(__dirname, '../src/api/booking.ts'), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
})

async function testCheckoutLocaleRetry() {
  const storage = new Map()
  const sessionStorage = {
    getItem: key => storage.get(key),
    setItem: (key, value) => storage.set(key, value),
  }
  const axios = { default: { post: (url, body) => ({ url, body }) } }
  const loadBookingApi = () => {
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

  const cart = [{ id: 'qa-cart', peopleCount: 1 }]
  const firstId = await loadBookingApi().checkoutRequestId({ cart, checkout_locale: 'en' })
  assert.ok(firstId)

  const bookingApi = loadBookingApi()
  const retry = { cart, checkout_locale: 'ja' }
  const retryId = await bookingApi.checkoutRequestId(retry)
  assert.equal(retryId, firstId, 'Changing the display language after a reload must reuse the checkout ID')
  const request = await bookingApi.createReservation({ ...retry, checkout_request_id: retryId })
  assert.equal(request.body.checkout_locale, 'ja', 'The actual request still carries the selected locale')
  assert.notEqual(await bookingApi.checkoutRequestId({ cart: [{ ...cart[0], peopleCount: 2 }] }), firstId)
}

testCheckoutLocaleRetry().catch(error => { console.error(error); process.exitCode = 1 })
