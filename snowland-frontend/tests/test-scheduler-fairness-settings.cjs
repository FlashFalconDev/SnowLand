const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

const root = path.join(__dirname, '../src/admin')
const read = file => fs.readFileSync(path.join(root, file), 'utf8')

function pick(file, names, context = {}) {
  const source = read(file)
  const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const wanted = new Set(names)
  const picked = ast.statements.filter(node => {
    if (ts.isFunctionDeclaration(node)) return wanted.has(node.name?.text)
    if (ts.isVariableStatement(node)) return node.declarationList.declarations.some(item => wanted.has(item.name.getText(ast)))
    return false
  }).map(node => node.getText(ast).replace(/^export (default )?/, ''))
  const exportsText = names.filter(name => /^[A-Za-z]/.test(name)).map(name => `exports.${name} = typeof ${name} === 'undefined' ? undefined : ${name};`).join('\n')
  const { outputText } = ts.transpileModule(`${picked.join('\n')}\n${exportsText}`, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
  })
  const sandbox = { React, exports: {}, ...context }
  vm.runInNewContext(outputText, sandbox)
  return sandbox.exports
}

// Season form validation mirrors the backend (MM-DD, no 02-29, start ≠ end, 0–24 h in 0.5 h steps).
const fairness = pick('api/schedulerFairness.ts', ['MONTH_DAYS', 'isSeasonMonthDay', 'parseBandHours', 'seasonFormError'])
assert.equal(fairness.isSeasonMonthDay('11-01'), true)
for (const bad of ['11/01', '2-1', '02-29', '13-01', '04-31', '', ' 11-01']) assert.equal(fairness.isSeasonMonthDay(bad), false, bad)
assert.equal(fairness.parseBandHours('2'), 2)
assert.equal(fairness.parseBandHours('1.5'), 1.5)
for (const bad of ['-1', '0.3', '25', 'abc', '']) assert.equal(fairness.parseBandHours(bad), null, bad)
assert.equal(fairness.seasonFormError('11-01', '04-30', '2'), '')
assert.match(fairness.seasonFormError('11/01', '04-30', '2'), /季開始請用 MM-DD/)
assert.match(fairness.seasonFormError('11-01', '02-29', '2'), /季結束請用 MM-DD/)
assert.match(fairness.seasonFormError('11-01', '11-01', '2'), /不可與季開始同一天/)
assert.match(fairness.seasonFormError('11-01', '04-30', '0.3'), /0 到 24 小時/)

// Coach form parsing: ratio 0.10–5.00 (two decimals), snowboard share blank = not applied.
const coaches = pick('api/coaches.ts', ['parseHourRatio', 'parseSnowboardSharePct'])
assert.equal(coaches.parseHourRatio('1.1'), '1.10')
assert.equal(coaches.parseHourRatio(' 1.00 '), '1.00')
for (const bad of ['0', '0.05', '5.01', '1.234', 'x', '']) assert.equal(coaches.parseHourRatio(bad), null, bad)
assert.equal(coaches.parseSnowboardSharePct(''), null)
assert.equal(coaches.parseSnowboardSharePct('60'), 60)
for (const bad of ['101', '-1', '1.5', 'x']) assert.equal(coaches.parseSnowboardSharePct(bad), undefined, bad)

// Settings form renders the current values and season.
const form = pick('components/SchedulerFairnessSettingsCard.tsx', ['field', 'secondary', 'primary', 'SchedulerFairnessForm'], {
  useState: React.useState, seasonFormError: fairness.seasonFormError, parseBandHours: fairness.parseBandHours,
  saveSchedulerFairnessSettings: () => { throw new Error('not called while rendering') }, schedulerFairnessError: () => '',
})
const initial = {
  season_start: '11-01', season_end: '04-30', band_hours: 2,
  defaults: { season_start: '11-01', season_end: '04-30', band_hours: 2 },
  current_season: { start: '2026-11-01', end: '2027-04-30' },
}
const markup = renderToStaticMarkup(React.createElement(form.SchedulerFairnessForm, { initial, onSaved() {} }))
assert.match(markup, /季開始（MM-DD）/)
assert.match(markup, /value="11-01"/)
assert.match(markup, /value="04-30"/)
assert.match(markup, /時數差距帶（小時）/)
assert.match(markup, /目前為 2026-11-01 至 2027-04-30/)
assert.match(renderToStaticMarkup(React.createElement(form.SchedulerFairnessForm, {
  initial: { ...initial, current_season: null }, onSaved() {},
})), /目前不在季內/)

const card = read('components/SchedulerFairnessSettingsCard.tsx')
assert.match(card, /retry: false/)
assert.match(card, /refetchOnWindowFocus: false/)
assert.match(card, />重試</)

// Coach page: new inputs next to the weight, sent to the API, HQ-only settings card.
const page = read('pages/CoachesPage.tsx')
assert.match(page, /預設分派權重分數[\s\S]*時數比例[\s\S]*單板占比目標（%）/)
assert.match(page, /hour_ratio: hourRatio,/)
assert.match(page, /snowboard_share_pct: snowboardSharePct,/)
assert.match(page, /\{isHeadquarters && <SchedulerFairnessSettingsCard \/>\}/)
assert.match(page, /role === 'hq_admin' && pageAdminMe\.user\.can_view_all_campuses/)
assert.doesNotMatch(page, /排課先比該堂那一週已排的時數/)

// Workload page: rules text matches the scheduler, season total is read-only text.
const panel = read('components/CoachWorkloadPanel.tsx')
assert.doesNotMatch(panel, /時數相同才看雪場優先順序/)
assert.doesNotMatch(panel, /分派權重不會依整季累計時數自動調整/)
assert.match(panel, /③ 整季時數/)
assert.match(panel, /⑦ 分派權重/)
assert.match(panel, /refetchOnWindowFocus: false/)
const season = pick('components/CoachWorkloadPanel.tsx', ['formatHours', 'SeasonLine'])
const line = settings => renderToStaticMarkup(React.createElement(season.SeasonLine, { settings }))
assert.match(line({ season_seconds: 36000, season_adjusted_seconds: 32727, hour_ratio: '1.10', snowboard_share_pct: 60 }),
  /整季累計（排課用）10 小時 · 比例 1.10 → 比較用 9.09 小時 · 單板占比目標 60%/)
assert.doesNotMatch(line({ season_seconds: 7200, season_adjusted_seconds: 7200, hour_ratio: '1.00', snowboard_share_pct: null }), /比例|單板/)

for (const source of [card, page, panel, read('api/schedulerFairness.ts')]) {
  assert.doesNotMatch(source, /setInterval|refetchInterval|refetchOnWindowFocus: true/)
}
console.log('PASS scheduler fairness settings, coach ratio fields and workload season line')
