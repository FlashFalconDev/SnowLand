const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')

const read = file => fs.readFileSync(path.join(__dirname, '..', 'src', file), 'utf8')
const source = read('utils/insuranceIdentity.ts')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText
const moduleResult = { exports: {} }
new Function('exports', 'module', compiled)(moduleResult.exports, moduleResult)
const { inferInsuranceIdType, isValidInsuranceId, insuranceIdTypes, normalizeInsuranceId } = moduleResult.exports

// Synthetic fixture bodies use check digits calculated independently of the validator.
for (const [type, number] of [
  ['national_id', 'I234567895'],
  ['resident_certificate', 'W912345673'],
  ['resident_certificate', 'OD12345674'],
]) {
  assert.equal(normalizeInsuranceId(` ${number.toLowerCase()} `), number)
  assert.ok(isValidInsuranceId(type, number))
  assert.equal(inferInsuranceIdType(number.toLowerCase()), type)
  assert.equal(inferInsuranceIdType(number.slice(0, -1) + '0'), undefined)
  assert.equal(isValidInsuranceId(type, number.slice(0, -1) + '0'), false)
  assert.equal(isValidInsuranceId('passport', number), false)
}
assert.deepEqual(Object.keys(insuranceIdTypes), ['national_id', 'resident_certificate'])
for (const bad of ['QA-PASSPORT', '1234567', 'Ｉ234567895', 'I2345 67895']) {
  assert.equal(isValidInsuranceId('national_id', bad), false)
  assert.equal(inferInsuranceIdType(bad), undefined)
}

const member = read('pages/site/MembershipPage.jsx')
const consolePage = read('admin/pages/OperationsHubPage.tsx')
for (const form of [member, consolePage]) {
  assert.match(form, /Object\.entries\(insuranceIdTypes\)\.map/)
  assert.match(form, /type="password" autoComplete="off"/)
}
assert.match(member, /insuranceType = draft\.id_type \|\| \(hasInsuranceNumber \? inferInsuranceIdType\(draft\.id_number\)/)
assert.match(member, /isValidInsuranceId\(insuranceType, draft\.id_number\)/)
assert.match(consolePage, /isValidInsuranceId\(draft\.id_type, draft\.id_number\)/)
assert.match(member, /if \(insuranceIdInvalid\) return/)
assert.match(member, /insurance_id_version: draft\.insurance_id_version/)
assert.match(consolePage, /document\.can_correct && !document\.locked/)
assert.match(consolePage, /!row\.insurance_id_needs_review && <button/)
assert.match(consolePage, /row\.insurance_id_needs_review && premiumChanged && Number\(amount\) > 0/)
