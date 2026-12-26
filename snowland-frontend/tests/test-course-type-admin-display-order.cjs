const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')

function find(element, matches) {
  if (!React.isValidElement(element)) return undefined
  if (matches(element)) return element
  for (const child of React.Children.toArray(element.props.children)) {
    const match = find(child, matches)
    if (match) return match
  }
}

function text(element) {
  if (!React.isValidElement(element)) return typeof element === 'string' || typeof element === 'number' ? String(element) : ''
  return React.Children.toArray(element.props.children).map(text).join(' ')
}

const category = {
  id: 1, name: '單板', service_type: 'ski', available_resort_names: [],
  types: [
    { id: 7, name: '舊資料甲', display_order: -1, admin_display_order: null },
    { id: 5, name: '同序甲', display_order: 0, admin_display_order: 2 },
    { id: 6, name: '同序乙', display_order: 0, admin_display_order: 2 },
    { id: 8, name: '舊資料乙', display_order: 0 },
    { id: 9, name: '序號四', display_order: 1, admin_display_order: 4 },
    { id: 4, name: '序號一', display_order: 2, admin_display_order: 1 },
  ],
}
const skiCategory = {
  id: 2, name: '雙板', service_type: 'ski', available_resort_names: [],
  types: [{ id: 10, name: '雙板類型', admin_display_order: 1 }],
}
for (const type of category.types) Object.freeze(type)
Object.freeze(category.types)

function setup(canManage) {
  const state = []
  const writes = []
  const errors = []
  let cursor = 0
  let rejectWrite = false
  const PromptModal = () => null
  const context = {
    React, exports: {}, localStorage: { getItem: () => 'all' },
    require(name) {
      if (name === 'react') return {
        useEffect() {}, useMemo: calculate => calculate(), useRef: value => ({ current: value }),
        useState(initial) {
          const index = cursor++
          if (!(index in state)) state[index] = initial
          return [state[index], next => { state[index] = next }]
        },
      }
      if (name === '@tanstack/react-query') return {
        useQueryClient: () => ({ invalidateQueries() {} }),
        useQuery: ({ queryKey }) => ({ data: {
          'me': { user: { can_view_all_campuses: canManage } },
          'course-categories': [category, skiCategory],
        }[queryKey[1]] }),
      }
      if (name === '@/utils/tenant') return { currentClientCode: () => 'snowland', campusScopeKey: () => 'campus' }
      if (name === '../api/courses') return {
        async updateType(id, payload) {
          writes.push({ id, payload: { ...payload } })
          if (rejectWrite) throw new Error('QA simulated failure')
        },
      }
      if (name === '../context') return { useNotification: () => ({ success() {}, error: value => errors.push(value) }) }
      if (name === '../components/PromptModal') return PromptModal
      if (name === '../api/auth' || name === '../permissions') return {}
      return require(name)
    },
  }
  const source = fs.readFileSync(path.resolve(__dirname, '../src/admin/pages/CourseTypesPage.tsx'), 'utf8')
  vm.runInNewContext(ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, esModuleInterop: true },
  }).outputText, context)
  const render = () => { cursor = 0; return context.exports.default() }
  return { render, writes, errors, PromptModal, reject: () => { rejectWrite = true } }
}

async function run() {
  const app = setup(true)
  const typeSection = () => find(app.render(), node => node.type === 'section' && text(node).includes('2. 課程類型'))
  let cards = text(typeSection())
  let previous = -1
  for (const name of ['序號一', '同序甲', '同序乙', '序號四', '舊資料甲', '舊資料乙']) {
    const index = cards.indexOf(name)
    assert.ok(index > previous, `${name} appeared out of order`)
    previous = index
  }
  assert.match(cards, /序號四\s+顯示序號\s+4/)
  assert.doesNotMatch(cards, /舊資料甲\s+顯示序號/)
  assert.deepEqual(category.types.map(type => type.id), [7, 5, 6, 8, 9, 4])

  const card = find(typeSection(), node => node.props.className === 'group flex items-start gap-2' && text(node).includes('序號四'))
  find(card, node => node.props.title === '編輯類型').props.onClick()
  const modal = () => find(app.render(), node => node.type === app.PromptModal)
  const edit = modal().props
  assert.equal(edit.fields[1].defaultValue, '4')
  const values = rank => ({ name: '序號四', admin_display_order: rank })
  for (const invalid of ['0', '-1', '1.5', '1e2', '2147483648']) assert.ok(edit.validate(values(invalid)))
  assert.equal(edit.validate(values('')), undefined)
  assert.equal(edit.validate(values('5')), undefined)

  app.reject()
  await edit.onSubmit(values('5'))
  assert.deepEqual(app.writes.pop(), { id: 9, payload: { name: '序號四', admin_display_order: 5 } })
  assert.deepEqual(app.errors, ['更新失敗'])
  assert.equal(modal().props.open, true)
  await edit.onSubmit(values(''))
  assert.deepEqual(app.writes.pop(), { id: 9, payload: { name: '序號四', admin_display_order: null } })
  await edit.onSubmit(values('4'))
  assert.deepEqual(app.writes.pop(), { id: 9, payload: { name: '序號四' } })

  find(app.render(), node => node.type === 'button' && text(node).includes('雙板')).props.onClick()
  cards = text(typeSection())
  assert.match(cards, /雙板類型\s+顯示序號\s+1/)
  assert.doesNotMatch(cards, /序號四/)
  assert.equal(find(setup(false).render(), node => node.props.title === '編輯類型'), undefined)
  console.log('PASS course type cards, stable per-category order, edit validation, clear and failed save')
}

run().catch(error => { console.error(error); process.exitCode = 1 })
