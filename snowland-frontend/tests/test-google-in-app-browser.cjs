const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const source = fs.readFileSync(path.join(__dirname, '../src/components/auth/inAppBrowser.ts'), 'utf8')
const scope = { exports: {}, URL }
vm.runInNewContext(ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText, scope)
const { detectInAppBrowser, lineExternalBrowserUrl, withoutPasswordResetParams } = scope.exports

const ios = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)'
const android = 'Mozilla/5.0 (Linux; Android 15; Pixel 9'
const line = ios + ' Mobile/15E148 Safari/604.1 Line/15.10.0'
const cases = [
  [line, 'line'],
  [android + '; wv) Version/4.0 Chrome/138.0.0.0 Mobile Safari/537.36 LINE/15.10.0', 'line'],
  [ios + ' Mobile/15E148 [FBAN/FBIOS;FBAV/520.0;]', 'facebook'],
  [android + '; wv) Version/4.0 Chrome/138.0.0.0 [FB_IAB/FB4A;FBAV/520.0;]', 'facebook'],
  [ios + ' Mobile/15E148 Instagram 390.0.0.0', 'instagram'],
  [android + '; wv) Version/4.0 Chrome/138.0.0.0 Mobile Safari/537.36', 'webview'],
  [ios + ' Version/18.5 Mobile/15E148 Safari/604.1', null],
  [ios + ' CriOS/138.0.0.0 Mobile/15E148 Safari/604.1', null],
  [ios + ' FxiOS/140.0 Mobile/15E148 Safari/605.1.15', null],
  [android + ') AppleWebKit/537.36 Chrome/138.0.0.0 Mobile Safari/537.36', null],
  [android + '; Mobile; rv:140.0) Gecko/140.0 Firefox/140.0', null],
  ['Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/138.0.0.0 Safari/537.36', null],
  ['', null],
]
for (const [ua, expected] of cases) {
  assert.equal(detectInAppBrowser(ua), expected, ua)
}

const url = 'https://www.example.test/team-a/membership/orders?return_to=booking&next=%2Fteam-a%2Fbooking%3Fx%3D1&tag=one%20two&tag=~#details'
const externalUrl = url.replace('#details', '&openExternalBrowser=1#details')
assert.equal(lineExternalBrowserUrl(url, line), externalUrl)
assert.equal(lineExternalBrowserUrl('https://example.test/team-a/booking#top', line), 'https://example.test/team-a/booking?openExternalBrowser=1#top')
assert.equal(lineExternalBrowserUrl(externalUrl, line), null)
assert.equal(lineExternalBrowserUrl(externalUrl.replace('Browser=1', 'Browser=0'), line), null)
for (const [ua, expected] of cases) {
  if (expected !== 'line') assert.equal(lineExternalBrowserUrl(url, ua), null)
}
assert.equal(withoutPasswordResetParams(url), url)
const resetPage = new URL(withoutPasswordResetParams('https://www.example.test/team-a/membership?reset_uid=qa&lang=ja&reset_token=fixture#details'))
assert.equal(resetPage.href, 'https://www.example.test/team-a/membership?lang=ja#details')
console.log('PASS in-app browser classification and LINE URL handoff with query, hash, tenant path and loop guard')
