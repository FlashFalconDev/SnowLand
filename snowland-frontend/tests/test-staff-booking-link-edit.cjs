const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const compilerOptions = { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS }
const readTsx = name => {
  const source = readFileSync(path.join(__dirname, '..', 'src', name), 'utf8')
  return ts.createSourceFile(name, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
}
const run = (source, globals) => {
  const context = vm.createContext({ React, exports: {}, ...globals })
  vm.runInContext(ts.transpileModule(source, { compilerOptions }).outputText, context)
  return context
}
function findElement(tree, predicate) {
  if (React.isValidElement(tree)) {
    if (predicate(tree)) return tree
    return findElement(tree.props.children, predicate)
  }
  if (Array.isArray(tree)) {
    for (const child of tree) {
      const found = findElement(child, predicate)
      if (found) return found
    }
  }
}

const loadModule = (name, imports = {}) => {
  const context = vm.createContext({ React, exports: {}, require: id => imports[id] ?? require(id) })
  const source = readFileSync(path.join(__dirname, '..', 'src', name), 'utf8')
  vm.runInContext(ts.transpileModule(source, { compilerOptions }).outputText, context)
  return context.exports
}
const disciplineModule = loadModule('admin/components/DisciplineBadge.tsx')
const priceGroupsModule = loadModule('admin/components/StaffPriceGroups.tsx', { './DisciplineBadge': disciplineModule })
const panelFile = readTsx('admin/pages/OperationsHubPage.tsx')
const panel = panelFile.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'BookingLinksPanel')
const cart = [{ id: 'g1', campusId: 1, peopleCount: 2, resortName: '測試雪場', courseCategory: '單板 Snowboard', courses: [{ courseTemplateName: '半天課', date: '2026-12-01' }] }]
const hold = { id: 1, template_name: '半天課', resort_name: '測試雪場', date: '2026-12-01', start_time: '09:00', end_time: '13:00', expires_at: '2026-11-30T10:00:00Z' }
const row = { id: 1, token: 'draft-token', title: '半天課連結', can_edit: true, is_active: true, is_available: true, has_lesson_fee_snapshot: true, campus: 1, snapshot_version: 3, cart_snapshot: cart, capacity_holds: [hold], expires_at: hold.expires_at }
const unavailable = { ...row, id: 2, title: '已使用連結', can_edit: false, is_available: false, capacity_holds: [] }
const price = { groups: [
  { id: 'g1', resort_name: '測試雪場', course_category: '單板 Snowboard',
    old: { lessons: 1, course_fee: 8000, coach_fee: 2000, language_fee: null, equipment_fee: null, subtotal: 10000 },
    new: { lessons: 1, course_fee: 9000, coach_fee: 2000, language_fee: 0, equipment_fee: 1000, subtotal: 12000 } },
  { id: 'g2', resort_name: '新增雪場', course_category: '雙板', old: null,
    new: { lessons: 2, course_fee: 0, coach_fee: 0, language_fee: 0, equipment_fee: 0, subtotal: 0 } },
], previous_subtotal: 10000, subtotal: 12000, subtotal_difference: 2000, discount_total: 1000, total: 11000, previous_total: 9000, total_difference: 2000 }

async function checkConsole() {
  let preload
  let previewData
  let saved
  let released
  let deactivated
  let confirmed = false
  let conflicts = []
  let saveError
  const render = (editKey, canManage = true) => {
    let mutationIndex = 0
    let stateIndex = 0
    const context = run(panel.getText(panelFile), {
      datetimeLocalAfterHours: () => '2026-12-11T10:10', useQueryClient: () => ({ invalidateQueries() {} }),
      useNotification: () => ({ success() {}, error() {} }),
      currentClientCode: () => 'snowland',
      useSearchParams: () => [new URLSearchParams(editKey ? { staff_edit: editKey } : {}), () => {}],
      useBookingStore: () => ({ cart: [], clearCart() {} }),
      getStaffBookingDraftStore: (tenant, key) => Object.assign(() => ({ cart, clearCart() {} }), {
        setState: next => { preload = { tenant, key, ...next } },
      }),
      useScopedCampuses: () => ({ campuses: [], selectedCampus: '' }),
      useQuery: () => ({ data: { list: [row, unavailable], can_create_hold: canManage, can_release_hold: canManage } }),
      useMemo: factory => factory(),
      useState: value => stateIndex++ === 2 ? [conflicts, value => { conflicts = value }] : [value, () => {}],
      useEffect() {},
      useMutation: options => {
        const index = mutationIndex++
        if (index === 3) saveError = options.onError
        return {
          data: index === 2 ? previewData : undefined,
          mutate: async (...args) => {
            const result = await options.mutationFn(...args)
            if (index === 2) previewData = result
          },
          reset() {},
        }
      },
      fetchStaffBookingLinks() {},
      previewStaffBookingLink: async (id, data) => {
        assert.equal(id, row.id)
        assert.equal(data.snapshot_version, 3)
        assert.equal(data.cart_snapshot, cart)
        return price
      },
      updateStaffBookingLink: async (id, data, quote) => { saved = { id, data, quote } },
      releaseStaffBookingLinkHold: async id => { released = id },
      deactivateStaffBookingLink: async id => { deactivated = id },
      window: { confirm: () => confirmed },
      Link: ({ children }) => React.createElement('a', {}, children),
      Field: ({ children }) => React.createElement('label', {}, children),
      Plus: () => null,
      DisciplineBadge: disciplineModule.DisciplineBadge,
      disciplineFromText: disciplineModule.disciplineFromText,
      StaffPriceGroups: priceGroupsModule.StaffPriceGroups,
      cardClass: 'card',
      inputClass: 'input',
      PRIMARY: '#123456',
    })
    return context.BookingLinksPanel()
  }
  const label = (tree, children) => findElement(tree, element => element.props.children === children)
  const list = render()
  assert.match(renderToStaticMarkup(list), /已保留名額/)
  assert.match(renderToStaticMarkup(list), /2026-12-01 09:00–13:00/)
  assert.match(renderToStaticMarkup(list), /保留至/)
  // 連結清單每列顯示課程摘要與單板／雙板標籤。
  assert.match(renderToStaticMarkup(list), /title="單板"[^>]*>單板<\/span><span>測試雪場 · 半天課 2026-12-01 · 2 人/)
  assert.equal(findElement(list, element => element.props.type === 'checkbox').props.checked, true)
  assert.match(renderToStaticMarkup(list), /含逐堂指定費快照/)
  assert.equal((renderToStaticMarkup(list).match(/>停用連結<\/button>/g) || []).length, 1)
  const deactivate = label(list, '停用連結')
  deactivate.props.onClick()
  assert.equal(deactivated, undefined)
  const release = label(list, '釋放保留')
  await release.props.onClick()
  assert.equal(released, undefined)
  confirmed = true
  deactivate.props.onClick()
  assert.equal(deactivated, row.id)
  await release.props.onClick()
  assert.equal(released, row.id)
  const scoped = render(undefined, false)
  assert.equal(findElement(scoped, element => element.props.type === 'checkbox'), undefined)
  assert.equal(label(scoped, '釋放保留'), undefined)
  const edit = label(list, '修改')
  assert.equal(edit.props.href, '/snowland/booking?staff_prepare=1&staff_edit=1%3A3')
  edit.props.onClick()
  assert.equal(preload.tenant, 'snowland')
  assert.equal(preload.key, '1:3')
  assert.equal(preload.staffLinkToken, row.token)
  assert.equal(preload.cart[0].courses[0].courseTemplateName, '半天課')
  assert.doesNotMatch(renderToStaticMarkup(list), /staff_edit=2/)
  const before = render('1:3')
  assert.equal(label(before, '儲存修改').props.disabled, true)
  assert.equal(findElement(before, element => element.props.type === 'checkbox').props.checked, true)
  await label(before, '試算金額').props.onClick()
  const after = render('1:3')
  const html = renderToStaticMarkup(after)
  assert.match(html, /原試算金額 NT\$ 9,000/)
  // 試算顯示每組新舊費用：堂數、課程費、教練費、裝備／語言、小計。
  assert.match(html, />裝備／語言<\/th>/)
  assert.match(html, /第 1 組.*單板.*測試雪場/)
  assert.match(html, />原<\/th><td[^>]*>1 堂<\/td><td[^>]*>NT\$ 8,000<\/td><td[^>]*>NT\$ 2,000<\/td><td[^>]*>—<\/td><td[^>]*>NT\$ 10,000</)
  assert.match(html, />新<\/th><td[^>]*>1 堂<\/td><td[^>]*>NT\$ 9,000<\/td><td[^>]*>NT\$ 2,000<\/td><td[^>]*>NT\$ 1,000<\/td><td[^>]*>NT\$ 12,000</)
  assert.match(html, /第 2 組.*雙板.*新增雪場.*新增的組/)
  assert.match(html, /修改代客訂課連結.*title="單板"/)
  assert.match(html, /新試算金額 NT\$ 11,000.*差額 \+2,000/)
  await label(after, '儲存修改').props.onClick()
  assert.equal(saved.id, row.id)
  assert.equal(saved.data.cart_snapshot, cart)
  assert.equal(saved.data.hold_capacity, true)
  assert.equal(saved.quote, price)
  saveError({ response: { data: { conflicts: [
    { template_name: '半天課', message_zh: '2026-12-01 09:00–13:00 已額滿' },
    { template_name: '半天課', message_zh: '2026-12-02 09:00–13:00 已額滿' },
  ] } } })
  const conflictHtml = renderToStaticMarkup(render('1:3'))
  assert.match(conflictHtml, /以下堂次無法保留/)
  assert.match(conflictHtml, /2026-12-01 09:00–13:00 已額滿/)
  assert.match(conflictHtml, /2026-12-02 09:00–13:00 已額滿/)
}

async function checkCustomerRefresh() {
  const file = readTsx('pages/BookingFlowPage.tsx')
  let conflict, load, submit, checkoutPayload
  const walk = node => {
    if (ts.isIfStatement(node) && node.expression.getText(file).includes("'staff_link_updated'")) conflict = node
    if (ts.isCallExpression(node) && node.expression.getText(file) === 'useEffect' &&
        node.arguments[0]?.getText(file).includes('resolveStaffBookingLink')) load = node
    if (ts.isCallExpression(node) && node.expression.getText(file) === 'createReservation') submit = node
    if (ts.isVariableDeclaration(node) && node.name.getText(file) === 'data' &&
        node.initializer?.getText(file).includes('staff_link_version:')) checkoutPayload = node.initializer
    ts.forEachChild(node, walk)
  }
  walk(file)
  assert.match(checkoutPayload.getText(file), /staff_link_version: staffLinkInfo\?\.snapshot_version/)
  assert.match(submit.getText(file), /\.\.\.data, checkout_request_id: requestId/)
  let status, learnerChoices, pricePreview, revision = 0, loadedCart
  const token = 'synthetic-staff-link'
  const globals = {
    staffLinkToken: token,
    e: { response: { status: 409, data: { error: 'staff_link_updated' } } },
    setStaffLinkStatus(value) { status = value },
    setLearnerChoices(value) { learnerChoices = value },
    setDiscountPreviewResult(value) { pricePreview = value },
    setStaffLinkReloadKey(update) { revision = update(revision) },
  }
  run(`if (${conflict.expression.getText(file)}) ${conflict.thenStatement.getText(file)}`, globals)
  assert.equal(status, 'loading')
  assert.equal(Object.keys(learnerChoices).length, 0)
  assert.equal(pricePreview, null)
  assert.equal(revision, 1)
  const refreshed = [{ ...cart[0], totalPrice: 12000 }]
  run(load.getText(file), {
    ...globals,
    staffLinkReloadKey: revision,
    useEffect(effect, dependencies) {
      assert.ok(dependencies.includes(revision))
      effect()
    },
    setStaffLinkInfo() {},
    setCurrentStep(step) { assert.equal(step, 3) },
    resolveStaffBookingLink: async requestedToken => {
      assert.equal(requestedToken, token)
      return { snapshot_version: 4, cart_snapshot: refreshed }
    },
    replaceCart(next) { loadedCart = next },
  })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(loadedCart, refreshed)
  assert.equal(status, 'valid')
  assert.match(file.text, /內容已更新，請重新確認金額/)
}

Promise.all([checkConsole(), checkCustomerRefresh()]).then(() => {
  console.log('PASS staff edit previews and saves the scoped draft; stale customer cart reloads and retains the new version')
}).catch(error => { console.error(error); process.exitCode = 1 })
