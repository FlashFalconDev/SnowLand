const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const { JSDOM } = require('jsdom')
const React = require('react')
const { createRoot } = require('react-dom/client')
const ts = require('typescript')

const source = readFileSync(join(__dirname, '../src/admin/pages/VehiclePage.tsx'), 'utf8')
const code = ts.transpileModule(source, { compilerOptions: {
  jsx: ts.JsxEmit.ReactJSX,
  module: ts.ModuleKind.CommonJS,
} }).outputText

const originalVersion = '2026-12-01T00:00:00.123456Z'
const savedVersion = '2026-12-01T00:00:01.234567Z'
const original = {
  id: 4, campus: 1, vehicle: 1, vehicle_name: '原用車', resort: '原雪場',
  status: 'approved', purpose: 'lesson', starts_at: '2026-12-05T09:00+09:00', ends_at: '2026-12-05T13:00+09:00',
  schedule_edit: { resort: 10, updated_at: originalVersion }, participants: [], expenses: [], charges: [],
}
const saved = {
  ...original, vehicle: 2, vehicle_name: '備用車', resort: '備用雪場', starts_at: '2026-12-05T10:30+09:00',
  schedule_edit: { resort: 11, updated_at: savedVersion },
}
const desk = {
  campuses: [{ id: 1, name: '測試校區' }], coaches: [], demands: [],
  vehicles: [{ id: 1, name: '原用車' }, { id: 2, name: '備用車' }].map(vehicle => ({
    ...vehicle, campus: 1, active: true, shared_campuses: [],
  })),
  resorts: [{ id: 10, name: '原雪場', campuses: [1] }, { id: 11, name: '備用雪場', campuses: [1] }],
}

async function mount(t, trip) {
  const { window } = new JSDOM('<main></main>')
  global.window = window
  global.document = window.document
  global.IS_REACT_ACT_ENVIRONMENT = true
  const container = document.querySelector('main')
  const root = createRoot(container)
  t.after(async () => {
    await React.act(async () => root.unmount())
    window.close()
    delete global.window
    delete global.document
    delete global.IS_REACT_ACT_ENVIRONMENT
  })

  const reads = [], writes = []
  const exports = {}
  const modules = {
    '../api/axios': { default: {
      get: (_path, { params }) => new Promise(resolve => {
        reads.push({ params, reply: next => resolve({ data: { ...desk, trips: [next] } }) })
      }),
      post: async (_path, payload) => { writes.push(JSON.parse(JSON.stringify(payload))) },
    } },
    '../consoleNavigation': { vehicleGuidePage: { path: 'help/vehicles' } },
    'react-router-dom': { Link: ({ children }) => React.createElement('a', null, children) },
  }
  vm.runInNewContext(code, {
    AbortController, FormData: window.FormData, exports, require: id => modules[id] ?? require(id),
  })
  await React.act(async () => root.render(React.createElement(exports.default, { mode: 'review' })))
  const reply = next => React.act(async () => reads.at(-1).reply(next))
  await reply(trip)

  return {
    reads, writes, reply, container,
    editor: () => container.querySelector('article details'),
    approval: () => container.querySelector('article form:has(select[name="vehicle"]):not(details form)'),
    submit: form => React.act(async () => form.requestSubmit()),
  }
}

function openEditor(app) {
  const editor = app.editor()
  editor.querySelector('summary').click()
  assert.equal(editor.open, true)
  return editor.querySelector('form')
}

function scheduleValues(form) {
  return ['vehicle', 'resort', 'starts_at', 'ends_at'].map(name => form.elements[name].value)
}

test('saving and reloading restores the saved values and sends only the next edited field', async t => {
  const app = await mount(t, original)
  const form = openEditor(app)
  form.elements.vehicle.value = '2'
  form.elements.resort.value = '11'
  form.elements.starts_at.value = '2026-12-05T10:30'
  await app.submit(form)
  assert.equal(app.reads.length, 2)
  assert.deepEqual(app.writes[0], {
    action: 'edit_schedule', trip: 4, expected_updated_at: originalVersion,
    vehicle: 2, resort: 11, starts_at: '2026-12-05T10:30+09:00',
  })
  await app.reply(saved)
  assert.equal(app.editor().open, false)
  const reopened = openEditor(app)
  assert.deepEqual(scheduleValues(reopened), ['2', '11', '2026-12-05T10:30', '2026-12-05T13:00'])
  reopened.elements.ends_at.value = '2026-12-05T14:00'
  await app.submit(reopened)
  assert.deepEqual(app.writes[1], {
    action: 'edit_schedule', trip: 4, expected_updated_at: savedVersion, ends_at: '2026-12-05T14:00+09:00',
  })
})

test('date filtering replaces an open editor when another reviewer saved a new version', async t => {
  const app = await mount(t, original)
  openEditor(app).elements.starts_at.value = '2026-12-05T09:30'
  const from = app.container.querySelector('input[name="from"]')
  from.value = '2026-12-05'
  await app.submit(from.form)
  assert.equal(app.reads.length, 2)
  assert.deepEqual(Object.entries(app.reads[1].params), [['from', '2026-12-05']])
  await app.reply(saved)
  assert.equal(app.editor().open, false)
  const reopened = openEditor(app)
  assert.deepEqual(scheduleValues(reopened), ['2', '11', '2026-12-05T10:30', '2026-12-05T13:00'])
  reopened.elements.ends_at.value = '2026-12-05T14:00'
  await app.submit(reopened)
  assert.deepEqual(app.writes, [{
    action: 'edit_schedule', trip: 4, expected_updated_at: savedVersion, ends_at: '2026-12-05T14:00+09:00',
  }])
})

test('pending approval preselects the newly saved vehicle and submits the matching version', async t => {
  const pending = {
    ...original, status: 'pending', updated_at: originalVersion,
    vehicle_options: [1, 2].map(vehicle => ({ vehicle, conflicts: [], occupied_outside_scope: false })),
  }
  const app = await mount(t, pending)
  assert.equal(app.approval().elements.vehicle.value, '1')
  const form = openEditor(app)
  form.elements.vehicle.value = '2'
  await app.submit(form)
  await app.reply({ ...pending, vehicle: 2, vehicle_name: '備用車', updated_at: savedVersion,
    schedule_edit: { ...pending.schedule_edit, updated_at: savedVersion } })
  assert.equal(app.approval().elements.vehicle.value, '2')
  await app.submit(app.approval())
  assert.deepEqual(app.writes[1], {
    action: 'approve', trip: 4, expected_updated_at: savedVersion, vehicle: '2',
  })
})
