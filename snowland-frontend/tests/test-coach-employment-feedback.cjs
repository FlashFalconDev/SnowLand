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

const staffNotices = {
  'zh-TW': '請聯絡工作人員更新連結中的課程。',
  en: 'Please contact staff to update the lessons in your booking link.',
  ja: '予約リンクのレッスンを変更するには、スタッフにご連絡ください。',
}

for (const [staffSelectedCart, messagesByLocale] of [[false, notices], [true, staffNotices]]) {
test(`checkout shows the selected language when the instructor cannot teach (staffSelectedCart=${staffSelectedCart})`, () => {
  for (const [language, expected] of Object.entries(messagesByLocale)) {
    const locale = makeLocale(React, language)
    const messages = []
    const context = {
      error: { response: { ...response, status: 409 } },
      staffSelectedCart,
      t: message => locale.translateSiteText(language, message),
      showToast: message => messages.push(message),
      setSessionReloadKey() {},
    }
    run([
      declaration('COACH_UNAVAILABLE_MESSAGE'), declaration('STAFF_SELECTED_COURSE_MESSAGE'),
      declaration('formatSessionUnavailableReason'),
      declaration('handleFullSlotResponse'), 'handled = handleFullSlotResponse(error);',
    ].join('\n'), context)
    assert.equal(context.handled, true)
    assert.deepEqual(messages, [expected])
  }
})

test(`a rejected quote saves the appropriate warning (staffSelectedCart=${staffSelectedCart})`, async () => {
  const effect = find(flow, node => ts.isCallExpression(node) && node.expression.getText(flow) === 'useEffect'
    && node.arguments[0]?.getText(flow).includes('await previewDiscounts'))
  assert.ok(effect)
  const context = {
    cart: [{}], contactInfo: {}, currentStep: 3, discountCode: '', discountPreviewKey: 'selected-cart', locale: 'ja',
    rewardPoints: '', memberReferralCode: '', referralSourceValue: '', submittedReservation: null, staffSelectedCart,
    staffLinkToken: staffSelectedCart ? 'staff-link' : '',
    staffLinkInfo: staffSelectedCart ? { snapshot_version: 2 } : null,
    console: { error() {} },
    previewDiscounts(payload) {
      context.payload = payload
      return Promise.reject({ response: { ...response, status: 400 } })
    },
    setDiscountPreviewResult(value) { context.result = value },
    setIsDiscountPreviewLoading() {},
    window: { setTimeout(handler) { context.preview = handler } },
  }
  run([declaration('COACH_UNAVAILABLE_MESSAGE'), declaration('STAFF_SELECTED_COURSE_MESSAGE'), declaration('getPriceErrorMessage'),
    `(${effect.arguments[0].getText(flow)})();`].join('\n'), context)
  await context.preview()
  assert.equal(context.payload?.checkout_locale, 'ja')
  assert.equal(context.payload?.staff_link, staffSelectedCart ? 'staff-link' : undefined)
  assert.equal(context.payload?.staff_link_version, staffSelectedCart ? 2 : undefined)
  assert.equal(context.result?.key, 'selected-cart')
  assert.equal(context.result?.error, messagesByLocale['zh-TW'])
  const alert = find(flow, node => ts.isJsxElement(node)
    && node.openingElement.tagName.getText(flow) === 'p'
    && node.getText(flow).includes('t(currentDiscountPreview.error)'))
  assert.ok(alert)
  for (const [language, expected] of Object.entries(messagesByLocale)) {
    const locale = makeLocale(React, language)
    const view = { React, currentDiscountPreview: context.result, t: message => locale.translateSiteText(language, message) }
    run(`rendered = (${alert.getText(flow)});`, view)
    assert.equal(view.rendered.props.role, 'alert')
    assert.equal(view.rendered.props.children, expected)
  }
})
}

test('a fixed staff link keeps the full-slot alert and a recheck action on the page', () => {
  const conflict = { template_id: 7, date: '2027-01-20', start_time: '09:00', end_time: '12:00' }
  const data = { code: 'slot_full', conflicts: [conflict] }
  const context = {
    React, error: { response: { data, status: 409 } }, staffSelectedCart: true,
    t: value => value, setSlotFull(value) { context.slotFull = value }, showToast() {},
  }
  run(`${declaration('STAFF_SELECTED_COURSE_MESSAGE')} ${declaration('handleFullSlotResponse')}
    handled = handleFullSlotResponse(error);`, context)
  assert.equal(context.handled, true)
  assert.equal(context.slotFull, data)
  const alert = find(flow, node => ts.isJsxExpression(node) && node.expression?.getText(flow).startsWith('hasBlockedSlots && currentStep < 4'))
  let rechecks = 0
  Object.assign(context, { currentStep: 3, createdReservationIds: [], hasBlockedSlots: true, blockedSlots: context.slotFull.conflicts,
    isCheckingSlots: false, refreshBlockedSlots: () => { rechecks++ } })
  run(`rendered = (${alert.expression.getText(flow)});`, context)
  assert.equal(context.rendered.props.role, 'alert')
  const [notice, recheck] = React.Children.toArray(context.rendered.props.children)
  assert.equal(notice.props.children, staffNotices['zh-TW'])
  assert.equal(recheck.props.children, '重新檢查時段')
  recheck.props.onClick()
  assert.equal(rechecks, 1)
})

test('a closure returned during checkout is translated with its original date', () => {
  for (const [language, expected] of Object.entries({
    en: 'Bookings are paused for this time slot on 2027-01-20.',
    ja: '2027-01-20のこの時間帯は予約受付を停止しています。',
  })) {
    const locale = makeLocale(React, language)
    const messages = []
    const context = {
      error: { response: { status: 409, data: { code: 'slot_closed', message: '2027-01-20 該時段已暫停接單' } } },
      staffSelectedCart: false, t: (message, values) => locale.translateSiteText(language, message, values),
      showToast: message => messages.push(message), setSessionReloadKey() {},
    }
    run(`${declaration('formatSessionUnavailableReason')} ${declaration('handleFullSlotResponse')}
      handled = handleFullSlotResponse(error);`, context)
    assert.equal(context.handled, true)
    assert.deepEqual(messages, [expected])
  }
})

test('a closed group class time button suggests other times in English and Japanese', () => {
  const label = find(flow, node => ts.isJsxExpression(node) &&
    node.expression?.getText(flow).startsWith('formatSessionUnavailableReason(s.unavailable_reason_zh'))
  assert.ok(label)
  const source = '此時段目前不開放，請選其他時段'
  const expectedByLanguage = {
    'zh-Hant': source,
    en: 'This time slot is unavailable. Please choose another time.',
    ja: 'この時間帯は現在予約できません。別の時間帯をお選びください。',
  }
  for (const [language, expected] of Object.entries(expectedByLanguage)) {
    const locale = makeLocale(React, language)
    const context = { s: { is_closed: true, unavailable_reason_zh: source },
      t: (message, values) => locale.translateSiteText(language, message, values) }
    run(`${declaration('formatSessionUnavailableReason')} rendered = ${label.expression.getText(flow)};`, context)
    assert.equal(context.rendered, expected)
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
