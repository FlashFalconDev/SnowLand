const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {join} = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')

const source = readFileSync(join(__dirname, '../src/admin/components/LearnerCourseTools.tsx'), 'utf8')
const {outputText} = ts.transpileModule(source, {
  compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020},
})

function walk(node, matches) {
  if (!node || typeof node !== 'object') return []
  return [...(matches(node) ? [node] : []), ...React.Children.toArray(node.props?.children).flatMap(child => walk(child, matches))]
}
const text = node => typeof node === 'string' || typeof node === 'number' ? String(node)
  : node?.props ? React.Children.toArray(node.props.children).map(text).join('') : ''

async function run() {
  let server = {profiles: [{id: 7, name: '測試學員'}], current_id: null, link_version: 'version-a'}
  let data = server
  let failure = null
  const state = []
  const patched = []
  const mutation = {isError: false, isSuccess: false, error: null}
  let index, pending
  const modules = {
    react: {
      useState: initial => {
        const at = index++
        if (!(at in state)) state[at] = initial
        return [state[at], value => { state[at] = value }]
      },
      useEffect: () => {},
      useRef: () => ({}),
    },
    'react/jsx-runtime': require('react/jsx-runtime'),
    '@tanstack/react-query': {
      useQuery: () => ({data, isSuccess: true, refetch: async () => { data = server }}),
      useQueryClient: () => ({}),
      useMutation: options => ({
        ...mutation,
        reset: () => Object.assign(mutation, {isError: false, isSuccess: false, error: null}),
        mutate: variables => {
          pending = options.mutationFn(variables).then(
            () => { mutation.isSuccess = true; return options.onSuccess() },
            error => Object.assign(mutation, {isError: true, error}),
          )
        },
      }),
    },
    '@/utils/tenant': {currentClientCode: () => 'snowland'},
    '../api/axios': {default: {patch: async (path, body) => {
      patched.push([path, {...body}])
      if (failure) throw failure
    }}},
  }
  const exports = {}
  vm.runInNewContext(outputText, {exports, require: name => modules[name]})

  const render = () => { index = 0; return exports.EvaluationLearnerLink({evaluationId: 31}) }
  const find = (type, label) => walk(render(), node => node.type === type && (!label || text(node) === label))[0]
  const checkbox = () => walk(render(), node => node.props?.type === 'checkbox')[0]
  const alerts = () => walk(render(), node => node.props?.role === 'alert').map(text).join('')
  const choose = () => {
    find('select').props.onChange({target: {value: '7'}})
    checkbox().props.onChange({target: {checked: true}})
  }
  const save = async () => { find('button', '儲存學員連結').props.onClick(); await pending }

  find('button', '核對並連結學員歷程').props.onClick()
  choose()
  await save()
  assert.deepEqual(patched.pop(), ['/evaluations/31/learner-profile/',
    {profile_id: 7, verified: true, link_version: 'version-a'}])

  // A background reload with another version clears the tick instead of adopting it silently.
  choose()
  data = server = {...server, link_version: 'version-b'}
  assert.equal(checkbox().props.checked, false)
  assert.equal(find('button', '儲存學員連結').props.disabled, true)

  choose()
  failure = {response: {status: 409, data: {msg: '伺服器訊息'}}}
  server = {...server, link_version: 'version-c'}
  await save()
  assert.equal(patched.pop()[1].link_version, 'version-b')
  assert.match(alerts(), /評量資料已被更新，請重新載入後再核對/)
  assert.equal(find('button', '儲存學員連結').props.disabled, true)
  // Changing the selection must not dismiss the notice or allow a save without reloading.
  choose()
  assert.match(alerts(), /請重新載入後再核對/)
  assert.equal(find('button', '儲存學員連結').props.disabled, true)

  await find('button', '重新載入').props.onClick()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(alerts(), '')
  assert.equal(checkbox().props.checked, false)
  assert.equal(find('select').props.value, '')

  failure = null
  choose()
  await save()
  assert.equal(patched.pop()[1].link_version, 'version-c')

  choose()
  failure = {response: {status: 400, data: {msg: '請選擇學員'}}}
  await save()
  assert.equal(alerts(), '請選擇學員')
}

run().then(() => console.log('evaluation learner link version: ok'), error => { console.error(error); process.exitCode = 1 })
