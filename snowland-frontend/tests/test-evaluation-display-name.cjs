const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {join} = require('node:path')
const vm = require('node:vm')
const {JSDOM} = require('jsdom')
const ts = require('typescript')

const dom = new JSDOM('<div id="app"></div>')
global.window = dom.window
global.document = dom.window.document
global.IS_REACT_ACT_ENVIRONMENT = true

const React = require('react')
const {createRoot} = require('react-dom/client')
const {QueryClient, QueryClientProvider, useMutation, useQueryClient} = require('@tanstack/react-query')
const {act, createElement: h, useState} = React

const source = name => readFileSync(join(__dirname, '../src/admin', name), 'utf8')
const compile = (code, fileName) => ts.transpileModule(code, {fileName, compilerOptions: {
  jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
}}).outputText

async function main() {
  const saved = [], refreshed = [], messages = []
  const queryClient = new QueryClient({defaultOptions: {mutations: {gcTime: Infinity}}})
  queryClient.invalidateQueries = async ({queryKey}) => { refreshed.push(queryKey.join('/')) }
  const context = vm.createContext({
    exports: {}, require: () => ({default: {patch: async (...args) => { saved.push(args) }}}),
    React, useState, useMutation, useQueryClient, inputClass: '',
    useNotification: () => ({success: message => messages.push(message)}),
    Field: ({label, children}) => h('label', null, label, children),
    EvaluationLearnerLink: () => null,
    learningProgressToText: () => '', learningProgressFromText: () => ({}),
  })
  vm.runInContext(compile(source('api/operations.ts'), 'operations.ts'), context)
  Object.assign(context, context.exports)
  const page = source('pages/OperationsHubPage.tsx')
  const cards = page.slice(page.indexOf('function EvaluationDisplayNameEditor('), page.indexOf('function CourseFileUploader('))
  vm.runInContext(compile(cards, 'evaluations.tsx'), context)

  const root = createRoot(document.querySelector('#app'))
  const row = {id: 10, member: 7, can_edit_assessment: true, member_name: 'QA Legal', member_nickname: 'QA Nick', evaluation_display_name: null, media: []}
  const render = async (data, coachView) => act(async () => root.render(h(QueryClientProvider, {client: queryClient},
    h(context.EvaluationCard, {row: data, coachView}))))
  const findButton = label => [...document.querySelectorAll('button')].find(button => button.textContent === label)
  const click = async label => act(async () => findButton(label).click())
  const change = async value => act(async () => {
    const input = document.querySelector('input')
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(input, value)
    input.dispatchEvent(new window.Event('input', {bubbles: true}))
  })
  try {
    await render(row, true)
    assert.equal(document.querySelector('article b').textContent, 'QA Legal（QA Nick）')
    await click('編輯學員顯示名')
    assert.equal(document.querySelector('input').value, '')
    await change('雪'.repeat(61))
    assert.equal(findButton('儲存顯示名').disabled, true)
    await change('  QA Snow  ')
    await click('儲存顯示名')
    assert.equal(saved[0][0], '/coach/evaluations/display-name/7/')
    assert.equal(saved[0][1].evaluation_display_name, 'QA Snow')
    assert.deepEqual(refreshed, ['coach/evaluations', 'coach/course-completion', 'admin/evaluations'])
    assert.deepEqual(messages, ['學員顯示名已儲存'])

    const renamed = {...row, member_name: 'QA Snow', evaluation_display_name: 'QA Snow'}
    await render(renamed, false)
    assert.equal(document.querySelector('article b').textContent, 'QA Snow')
    await click('編輯學員顯示名')
    assert.equal(document.querySelector('input').value, 'QA Snow')
    await change('')
    await click('儲存顯示名')
    assert.equal(saved[1][0], '/evaluations/display-name/7/')
    assert.equal(saved[1][1].evaluation_display_name, '')

    await render({...row, can_edit_assessment: false}, false)
    assert.equal(findButton('編輯學員顯示名'), undefined)
  } finally {
    await act(async () => root.unmount())
    queryClient.clear()
    window.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
