const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const makeLocale = require('./helpers/site-locale-harness.cjs')

const file = path.join(__dirname, '../src/pages/BookingFlowPage.tsx')
const flow = ts.createSourceFile(file, fs.readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)

function find(node, matches) {
  return matches(node) ? node : ts.forEachChild(node, child => find(child, matches))
}

function run(source, context) {
  vm.runInNewContext(ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.React },
  }).outputText, context)
}

function declaration(name) {
  const node = find(flow, child => ts.isVariableDeclaration(child) && child.name.getText(flow) === name)
  return node ? `const ${node.getText(flow)};` : ''
}

const notices = {
  'zh-TW': '這位教練這一天沒有開課，請換一天或換教練。',
  en: 'This instructor has no lessons on that date. Please choose another date or instructor.',
  ja: 'このインストラクターはその日にレッスンを行っていません。別の日付またはインストラクターをお選びください。',
}
const response = { data: { code: 'outside_employment', message: notices['zh-TW'] } }

test('checkout shows the selected language when the instructor cannot teach', () => {
  for (const [language, expected] of Object.entries(notices)) {
    const locale = makeLocale(React, language)
    const messages = []
    const context = {
      error: { response: { ...response, status: 409 } },
      t: message => locale.translateSiteText(language, message),
      showToast: message => messages.push(message),
      setSessionReloadKey() {},
    }
    run([
      declaration('COACH_UNAVAILABLE_MESSAGE'), declaration('getPriceErrorMessage'),
      declaration('handleFullSlotResponse'), 'handled = handleFullSlotResponse(error);',
    ].join('\n'), context)
    assert.equal(context.handled, true)
    assert.deepEqual(messages, [expected])
  }
})

test('a rejected quote saves the coach availability warning for the current quote', async () => {
  const effect = find(flow, node => ts.isCallExpression(node) && node.expression.getText(flow) === 'useEffect'
    && node.arguments[0]?.getText(flow).includes('await previewDiscounts'))
  assert.ok(effect)
  const context = {
    cart: [{}], contactInfo: {}, currentStep: 3, discountCode: '', discountPreviewKey: 'selected-cart',
    rewardPoints: '', memberReferralCode: '', referralSourceValue: '', submittedReservation: null,
    console: { error() {} },
    previewDiscounts: () => Promise.reject({ response: { ...response, status: 400 } }),
    setDiscountPreviewResult(value) { context.result = value },
    setIsDiscountPreviewLoading() {},
    window: { setTimeout(handler) { context.preview = handler } },
  }
  run([declaration('COACH_UNAVAILABLE_MESSAGE'), `(${effect.arguments[0].getText(flow)})();`].join('\n'), context)
  await context.preview()
  assert.equal(context.result?.key, 'selected-cart')
  assert.equal(context.result?.error, notices['zh-TW'])
  const alert = find(flow, node => ts.isJsxElement(node)
    && node.openingElement.tagName.getText(flow) === 'p'
    && node.getText(flow).includes('t(currentDiscountPreview.error)'))
  assert.ok(alert)
  for (const [language, expected] of Object.entries(notices)) {
    const locale = makeLocale(React, language)
    const view = { React, currentDiscountPreview: context.result, t: message => locale.translateSiteText(language, message) }
    run(`rendered = (${alert.getText(flow)});`, view)
    assert.equal(view.rendered.props.role, 'alert')
    assert.equal(view.rendered.props.children, expected)
  }
})

test('the amendment dialog shows the employment reason on the affected lesson', () => {
  const adminFile = path.join(__dirname, '../src/admin/components/OrderAmendmentDialog.tsx')
  const dialog = ts.createSourceFile(adminFile, fs.readFileSync(adminFile, 'utf8'), ts.ScriptTarget.Latest)
  const labels = find(dialog, node => ts.isVariableDeclaration(node) && node.name.getText(dialog) === 'coachConflictLabels')
  const message = find(dialog, node => ts.isFunctionDeclaration(node) && node.name?.text === 'coachConflictMessage')
  const context = {
    heading: '教練「合成教練」在 2027-01-22 不在職，請改選教練或調整日期。',
    affected: [{
      lesson_number: 2, date: '2027-01-22', start_time: '09:00:00',
      end_time: '12:00:00', reason_codes: ['outside_employment'],
    }],
  }
  run(`const ${labels.getText(dialog)}; ${message.getText(dialog)}; rendered = coachConflictMessage(heading, affected);`, context)
  assert.equal(context.rendered, context.heading + '\n第 2 堂｜2027-01-22 09:00–12:00｜教練不在職')
})
