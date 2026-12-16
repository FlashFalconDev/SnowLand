const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path')
const root = path.resolve(__dirname, '..')
const read = file => fs.readFileSync(path.join(root, file), 'utf8')
const booking = read('src/pages/BookingFlowPage.tsx')
const hub = read('src/admin/pages/OperationsHubPage.tsx')
const locale = read('src/utils/siteLocale.ts')
const notice = '此教練在這個時段已有人工排課。送出後該課會回到員工待排，原費用與付款不變。'

// The coach card only explains the yield when the server marked it (staff view); it never hides or retries anything.
assert.match(booking, /coach\.coach_yield && \(/)
assert.ok(booking.includes(`t("${notice}")`), 'coach card needs the yield notice')
assert.ok(locale.includes(`"${notice}": { en:`) && locale.includes('ja:'), 'notice needs English and Japanese text')

// The staff link list shows whether the tenant turned yielding on, and where the moved lesson goes.
assert.match(read('src/admin/api/operations.ts'), /coach_yield_enabled\?: boolean/)
assert.match(hub, /data-testid="coach-yield-note"/)
assert.match(hub, /data\?\.coach_yield_enabled/)
assert.match(hub, /排課表待排/)
assert.ok(hub.split('{yieldNote}').length === 3, 'both link dialogs show the note')
console.log('coach yield controls ok')
