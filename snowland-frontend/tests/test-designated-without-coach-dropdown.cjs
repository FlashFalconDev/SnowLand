// 「客人指定、但沒有教練」時，修改課程視窗的下拉要如實顯示，選「不指定」要真的生效。
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), Module = require('node:module'), vm = require('node:vm')
const crypto = require('node:crypto').webcrypto
const root = path.resolve(__dirname, '..'), localRequire = Module.createRequire(path.join(root, 'package.json'))
const React = localRequire('react'), ts = localRequire('typescript'), server = localRequire('react-dom/server')
const compiled = ts.transpileModule(fs.readFileSync(path.join(root, 'src/admin/components/OrderAmendmentDialog.tsx'), 'utf8'),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 } }).outputText
const coach = { id: 7, name: 'Elma', customer_selectable: true }
const departedCoach = { id: 8, name: 'Yuki', customer_selectable: true, employment_end: '2000-01-01' }
const item = { reservation_id: 1, resort: 'QA', course_type: 'QA課程', number_of_people: 1, members: [{ id: 4, name: '原學員' }],
  templates: [], coaches: [coach, departedCoach], equipment_slots: [], is_preferred_coach: true, preferred_coach_id: null, courses: [], discount_amount: 0, ability_level_counts: {} }
const designated = { reservation_id: 1, number_of_people: 1, ability_level_counts: {}, retained_member_ids: [4], courses: [],
  is_preferred_coach: true, preferred_coach_id: null, discount_amount: 0 }

function harness(initial, splitPurchaseBlock) {
  const state = [...initial], refs = []
  let si = 0, ri = 0
  const hooks = {
    useEffect() {},
    useState(initialValue) { const i = si++; if (!(i in state)) state[i] = typeof initialValue === 'function' ? initialValue() : initialValue
      return [state[i], value => { state[i] = typeof value === 'function' ? value(state[i]) : value }] },
    useRef(value) { const i = ri++; return refs[i] || (refs[i] = { current: value }) },
  }
  const context = vm.createContext({ React, crypto, exports: {}, require(name) {
    if (name === 'react-router-dom') return { Link: ({ to, ...props }) => React.createElement('a', { ...props, href: to }) }
    if (name.includes('settlementPreview')) return require('./helpers/settlement-harness.cjs')
    if (name.includes('AmendmentNoticeStatus')) return { default: () => null }
    if (name === 'react') return hooks
    if (name === '@tanstack/react-query') return { useQuery: () => ({ data: { items: [item], split_purchase_blocked_reason: splitPurchaseBlock }, isLoading: false }), useQueries: () => [], useQueryClient: () => ({ invalidateQueries() {} }) }
    return { fetchOrderAmendmentOptions: async () => ({ items: [item] }) }
  } })
  vm.runInContext(compiled, context)
  const render = () => { si = 0; ri = 0; return context.exports.default({ orderId: 42, onClose() {} }) }
  const find = (node, predicate) => {
    if (!node || typeof node !== 'object') return null
    if (predicate(node)) return node
    for (const child of React.Children.toArray(node.props?.children)) { const found = find(child, predicate); if (found) return found }
    return null
  }
  return { state, render, find, context }
}

const states = [1, designated, null, null, '', false, false, false, '', false]
const ui = harness(states)
const html = server.renderToStaticMarkup(ui.render())
assert.match(html, /<option value="" selected="">客人指定（尚未排定教練）/, '下拉要顯示真實狀態，而不是第一個選項')
assert.match(html, /目前是「客人指定、但還沒有教練」/)
assert.match(html, /Yuki（已離職）/)
const preview = ui.find(ui.render(), node => node.type === 'button' && node.props.children === '預覽差額')
assert.equal(preview.props.disabled, true, '沒有選教練也沒有改成不指定，不能預覽')

const hasNone = node => React.Children.toArray(node.props.children).flat(3).some(child => child?.props?.value === 'none')
const select = ui.find(ui.render(), node => node.type === 'select' && node.props.value === '' && hasNone(node))
assert.ok(select, '要找得到「客人指定（尚未排定）」的下拉')
assert.match(html, /請選擇教練或改為不指定/)
const splitBlock = '這張單拆過組，暫時不能在這裡換指定教練或買退裝備協助。'
const split = harness(states, splitBlock)
const splitTree = split.render()
const splitSelect = split.find(splitTree, node => node.type === 'select' && node.props.value === '' && hasNone(node))
assert.equal(splitSelect.props.disabled, true)
const splitHtml = server.renderToStaticMarkup(splitTree)
assert.match(splitHtml, /Yuki（已離職）/)
assert.doesNotMatch(splitHtml, /改為不指定|改選「不指定」/)
assert.ok(splitHtml.includes(splitBlock))

select.props.onChange({ target: { value: 'none' } })
assert.equal(ui.state[1].is_preferred_coach, false, '選「不指定」要真的把草稿改成不指定')
assert.equal(ui.state[1].preferred_coach_id, null)
const after = server.renderToStaticMarkup(ui.render())
assert.doesNotMatch(after, /客人指定（尚未排定教練）/, '改成不指定後，不再出現「尚未排定」的選項')
assert.doesNotMatch(after, /目前是「客人指定、但還沒有教練」/)
assert.match(after, /另計指定教練費差額|原指定費金額未知/, '草稿真的變了：下方會出現指定費那一行')
const enabled = ui.find(ui.render(), node => node.type === 'button' && node.props.children === '預覽差額')
assert.notEqual(enabled.props.disabled, true)

const { designationChange, designationSelectValue, designatedWithoutCoach } = ui.context.exports
assert.deepEqual(JSON.parse(JSON.stringify(designationChange('7'))), { is_preferred_coach: true, preferred_coach_id: 7, reprice_coach_fee: false })
assert.deepEqual(JSON.parse(JSON.stringify(designationChange(''))), { is_preferred_coach: true, preferred_coach_id: null, reprice_coach_fee: false })
assert.equal(designationSelectValue({ is_preferred_coach: false, preferred_coach_id: null }), 'none')
assert.equal(designatedWithoutCoach({ is_preferred_coach: true, preferred_coach_id: 7 }), false)
console.log('designated without coach dropdown ok')
