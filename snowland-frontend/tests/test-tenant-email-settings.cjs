const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const read = name => fs.readFileSync(path.join(__dirname, '../src/admin', name), 'utf8')
function load(source, req) {
  const exports = {}
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  })
  vm.runInNewContext(outputText, { React, exports, require: req })
  return exports
}

const initial = {
  configured: false, enabled: false, tested: false, password_set: false,
  smtp_host: 'smtp.gmail.com', smtp_port: 587, smtp_mode: 'starttls', smtp_user: '',
  from_email: '', from_display_name: '', updated_at: null,
}
const saved = { ...initial, configured: true, password_set: true, smtp_user: 'sender@example.test',
  from_email: 'sender@example.test', updated_at: 'saved-version' }

const permissions = load(read('permissions.ts'))
const { hasAdminPermission } = permissions
const navigation = load(read('consoleNavigation.ts'), name => name === './permissions' ? permissions : require(name))
const { canOpenConsolePage, consoleNavigation } = navigation
const emailPage = consoleNavigation.find(group => group.id === 'settings').pages.find(page => page.path === 'email-settings')
assert.equal(emailPage.label, '寄件信箱設定')
assert.equal(emailPage.access, 'email_settings')

const hq = { is_manager: true, role: 'hq_admin', can_view_all_campuses: true, permissions: ['email_settings'] }
const coach = { is_coach: true, is_manager: false, role: 'coach', can_view_all_campuses: false, permissions: [] }
const superuser = { ...coach, is_superuser: true }
const cases = [
  ['superuser coach without grant', superuser, true],
  ['all-campus HQ with grant', hq, true],
  ['signed out', null, false],
  ['HQ without grant', { ...hq, permissions: [] }, false],
  ['HQ with limited campuses', { ...hq, can_view_all_campuses: false }, false],
  ['campus manager with grant', { ...hq, role: 'campus_manager' }, false],
  ['assistant with grant', { ...hq, role: 'assistant' }, false],
  ['coach', coach, false],
]
const basePath = '/snowland'
let guardUser
const { default: RoleGuard } = load(read('components/RoleGuard.tsx'), name => ({
  react: { ...React, useEffect() {}, useState: () => [guardUser], useContext: () => basePath },
  'react-router-dom': {
    Outlet: () => React.createElement('div', null, 'EmailSettingsPage'),
    useLocation: () => ({ pathname: `${basePath}/console/${emailPage.path}` }),
    useNavigate: () => () => {},
  },
  '@/components/site/SiteLink': {},
  '../api/auth': {},
  '../consoleNavigation': navigation,
  'lucide-react': require('lucide-react'),
})[name])
for (const [label, user, allowed] of cases) {
  assert.equal(hasAdminPermission(user, 'email_settings'), allowed, label)
  assert.equal(canOpenConsolePage(emailPage, user, basePath), allowed, label)
  guardUser = user
  const route = renderToStaticMarkup(React.createElement(RoleGuard, { page: emailPage }))
  assert.match(route, allowed ? /EmailSettingsPage/ : user ? /沒有功能權限/ : /請先登入/, label)
}
assert.equal(hasAdminPermission(superuser, 'insurance_ledger_finance'), false)
assert.match(read('AdminRoutes.tsx'), /'email-settings': <EmailSettingsPage \/>/)
assert.match(read('pages/StaffPermissionsPage.tsx'), /寄件信箱設定需在此手動勾選/)

function setup(status) {
  const state = []
  let cursor = 0
  let responseMessage = ''
  let testPayload
  let patchPayload
  const mocks = {
    react: { ...React, useState(initialValue) {
      const index = cursor++
      if (!(index in state)) state[index] = initialValue
      return [state[index], value => { state[index] = value }]
    } },
    '../api/emailSettings': {
      testEmailSettings: async payload => {
        testPayload = payload
        if (responseMessage) throw new Error(responseMessage)
        return { msg: 'SMTP 已接受，請查收', data: { updated_at: 'tested-version' } }
      },
      saveEmailSettings: async payload => {
        patchPayload = payload
        return { ...saved, enabled: !!payload.enabled, tested: !!payload.enabled,
          password_set: !payload.clear_password, updated_at: 'next-version' }
      },
      emailSettingsError: error => ({ message: error.message }),
    },
  }
  const { EmailSettingsForm } = load(read('pages/EmailSettingsPage.tsx') + '\nexport { EmailSettingsForm }', name => mocks[name])
  const tree = () => { cursor = 0; return EmailSettingsForm({ initial: status, onSaved() {}, reload() {} }) }
  return { tree, failWith: message => { responseMessage = message }, testPayload: () => testPayload, patchPayload: () => patchPayload }
}

function find(element, predicate) {
  if (!React.isValidElement(element)) return undefined
  if (predicate(element)) return element
  return React.Children.toArray(element.props.children).map(child => find(child, predicate)).find(Boolean)
}
const control = (tree, key, value) => find(tree, element => element.props[key] === value)
const button = (tree, label) => find(tree, element => element.type === 'button' && element.props.children === label)
const tick = () => new Promise(resolve => setImmediate(resolve))

;(async () => {
  const empty = setup(initial).tree()
  assert.equal(control(empty, 'role', 'switch').props.disabled, true)
  assert.equal(button(empty, '測試寄送').props.disabled, true)
  assert.match(renderToStaticMarkup(empty), /尚未設定.*smtp\.gmail\.com/)
  assert.doesNotMatch(renderToStaticMarkup(empty), /寄件服務設定尚未就緒/)

  const active = setup({ ...saved, enabled: true, tested: true })
  const disableWarning = /儲存後將停用寄件/
  assert.doesNotMatch(renderToStaticMarkup(active.tree()), disableWarning)
  control(active.tree(), 'type', 'password').props.onChange({ target: { value: '\u00a0' } })
  assert.match(renderToStaticMarkup(active.tree()), /儲存後將停用寄件，需重新測試才能再啟用/)
  assert.equal(control(active.tree(), 'role', 'switch').props.checked, false)
  button(active.tree(), '測試寄送').props.onClick()
  await tick()
  assert.equal(active.testPayload().smtp_password, '\u00a0')
  assert.match(renderToStaticMarkup(active.tree()), disableWarning)
  control(active.tree(), 'role', 'switch').props.onChange({ target: { checked: true } })
  assert.doesNotMatch(renderToStaticMarkup(active.tree()), disableWarning)

  const form = setup(saved)
  const initialPassword = control(form.tree(), 'type', 'password')
  assert.equal(initialPassword.props.value, '')
  assert.equal(initialPassword.props.placeholder, '已設定')
  assert.match(renderToStaticMarkup(form.tree()), /已停用.*16 碼應用程式密碼/)
  assert.match(renderToStaticMarkup(form.tree()), /測試信收件對象.*sender@example\.test/)
  form.failWith('SMTP 驗證失敗')
  button(form.tree(), '測試寄送').props.onClick()
  await tick()
  assert.match(renderToStaticMarkup(form.tree()), /SMTP 驗證失敗/)
  assert.equal(control(form.tree(), 'role', 'switch').props.disabled, true)

  form.failWith('')
  button(form.tree(), '測試寄送').props.onClick()
  await tick()
  assert.equal('smtp_password' in form.testPayload(), false)
  assert.match(renderToStaticMarkup(form.tree()), /SMTP 已接受，請查收/)
  assert.equal(control(form.tree(), 'role', 'switch').props.disabled, false)
  control(form.tree(), 'type', 'password').props.onChange({ target: { value: 'synthetic-only' } })
  assert.equal(control(form.tree(), 'role', 'switch').props.disabled, true)
  button(form.tree(), '測試寄送').props.onClick()
  await tick()
  control(form.tree(), 'role', 'switch').props.onChange({ target: { checked: true } })
  form.tree().props.onSubmit({ preventDefault() {} })
  await tick()
  assert.equal(form.patchPayload().enabled, true)
  assert.equal(form.patchPayload().updated_at, 'tested-version')
  assert.equal(control(form.tree(), 'type', 'password').props.value, '')

  button(form.tree(), '清除密碼').props.onClick()
  button(form.tree(), '確認清除').props.onClick()
  await tick()
  assert.equal(form.patchPayload().clear_password, true)
  assert.match(renderToStaticMarkup(form.tree()), /密碼已清除，寄件已停用/)
  assert.equal(control(form.tree(), 'role', 'switch').props.disabled, true)
})().catch(error => { console.error(error); process.exit(1) })
