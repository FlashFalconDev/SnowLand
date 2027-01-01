const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')

const admin = path.join(__dirname, '../src/admin')
function load(file, resolve = require) {
  const code = fs.readFileSync(path.join(admin, file), 'utf8')
  const { outputText } = ts.transpileModule(code, { compilerOptions: { module: ts.ModuleKind.CommonJS } })
  const exports = {}
  new Function('exports', 'require', outputText)(exports, resolve)
  return exports
}

const permissions = load('permissions.ts')
const { consoleNavigation, canOpenConsolePage } = load('consoleNavigation.ts', specifier => {
  if (specifier === './permissions') return permissions
  if (specifier === 'lucide-react') return {}
  return require(specifier)
})
const workload = consoleNavigation.flatMap(group => group.pages).find(page => page.path === 'coach-workload')
assert.ok(workload)
const campus = { id: 14, name: 'QA 校區', code: 'qa', is_active: true }
const manager = { is_manager: true, permissions: ['scheduling'], assigned_campus_ids: [campus.id], campuses: [campus] }
const hq = { ...manager, role: 'hq_admin', can_view_all_campuses: true }

for (const [role, actor, basePath, expected] of [
  ['總部', hq, '/snowland', true],
  ['單校區主管', { ...manager, role: 'campus_manager' }, '/snowland', false],
  ['單校區校長', { ...manager, role: 'campus_principal' }, '/snowland', false],
  ['單校區總部', { ...hq, can_view_all_campuses: false }, '/snowland', true],
  ['未分派有效校區的總部', { ...hq, can_view_all_campuses: false, campuses: [] }, '/snowland', false],
  ['純教練', { role: 'coach', is_coach: true }, '/snowland', false],
  ['持排課權限的助理', { ...manager, role: 'assistant' }, '/snowland', false],
  ['缺排課權限的總部', { ...hq, permissions: ['analytics'] }, '/snowland', false],
  ['他校總部本校入口', hq, '/qa-other-school', true],
  ['他校總部跨校入口（該租戶未回傳管理者身分）', null, '/snowland', false],
  ['超級使用者', { is_superuser: true }, '/snowland', true],
]) {
  assert.equal(canOpenConsolePage(workload, actor, basePath), expected, role)
}
console.log('PASS coach workload navigation permission matrix')
