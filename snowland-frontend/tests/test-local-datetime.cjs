const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const frontend = path.resolve(__dirname, '..')
const ts = Module.createRequire(path.join(frontend, 'package.json'))('typescript')
const source = fs.readFileSync(path.join(frontend, 'src/utils/localDateTime.ts'), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText
const moduleResult = { exports: {} }
new Function('exports', 'module', compiled)(moduleResult.exports, moduleResult)
const originalTimezone = process.env.TZ
const now = Date.UTC(2026, 11, 10, 2, 10) // 2026-12-10 02:10 UTC
const expected = { 'Asia/Taipei': '2026-12-11T10:10', 'Asia/Tokyo': '2026-12-11T11:10' }
try {
  for (const [zone, wall] of Object.entries(expected)) {
    process.env.TZ = zone
    assert.equal(moduleResult.exports.datetimeLocalAfterHours(24, now), wall, zone)
    // Round-trip: the input value read back as local time is exactly now + 24h.
    assert.equal(new Date(wall).getTime(), now + 86400000, zone)
  }
} finally {
  if (originalTimezone === undefined) delete process.env.TZ
  else process.env.TZ = originalTimezone
}
console.log('Local datetime default: Taipei and Tokyo wall clocks passed')
