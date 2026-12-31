const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ts = require('typescript')

let ReviewPanel
let states = []
let cursor = 0
let previewCalls = []
let commitCalls = []
let downloads = []
let downloadCalls = []
const fakeFile = { name: 'orders.xlsx', size: 100 }
const issue = (code, level, message, row = 3, first = row, columns = ['指定教練']) => ({
  row_number: row, order_row_number: first, group_key: `EXT-${first}`, level, code, message_zh: message, columns,
})
const pendingCoach = issue('coach_pending', 'warning', '教練欄填了付款方式，已視為不指定。符合條件的課程會在匯入時自動排課。', 5, 3)
const coachConflict = issue('coach_conflict', 'error', '教練已佔用，請換一位教練或留空後重傳。', 6)
const full = issue('full', 'warning', '本堂會超賣，訂單預設跳過。', 7, 7, ['開始時間'])
const underpaid = issue('order_price_gap', 'warning', '待補款 500 元，匯入後請到後台結清。', 3, 3, ['已收款金額'])
const overpaid = issue('order_price_gap', 'warning', '待退款 200 元，匯入後請到後台結清。', 7, 7, ['已收款金額'])
const preview = {
  batch_id: 17, status: 'previewed',
  summary: {
    staging_version: 2, pending: 3, orders: 3, lessons: 4, amount: 3000, errors: 1, full: 1, closed: 1, skipped_examples: 2,
    committable: 1, warning_orders: 2, blocked_orders: 1, skipped_full: 1, already_imported: 0, full_amount: 1200,
  },
  row_results: [
    issue('closed', 'warning', '本堂已停收'), pendingCoach, coachConflict, full, underpaid, overpaid,
  ],
  order_results: [
    {
      row_number: 3, review_required: false, issues: [], group_key: 'EXT-3', status: 'ready', lessons: 2, amount: 3000, reported_amount: 3000, amount_difference: 0,
      price_gap: { expected_amount: 3500, balance_amount: 500 },
      lesson_amounts: [
        { row_number: 3, amount: 1000, expected_amount: 1500, balance_amount: 500, course_fee: 1300, coach_fee: 0, addon_fee: 200 },
        { row_number: 5, amount: 2000, expected_amount: 2000, balance_amount: 0, course_fee: 2000, coach_fee: null, addon_fee: null },
      ],
      member: issue('existing_member', 'ok', '綁定既有會員'),
    },
    { row_number: 6, review_required: true, issues: [coachConflict], group_key: 'EXT-6', status: 'error', amount: 1600, reported_amount: 1400, amount_difference: 200 },
    { row_number: 7, review_required: true, issues: [full], group_key: 'EXT-7', status: 'full', amount: 1200, reported_amount: 1200,
      price_gap: { expected_amount: 1000, balance_amount: -200 } },
  ],
}
const result = {
  ...preview, status: 'partial', summary: { ...preview.summary, created: 1, skipped: 0, failed: 1 },
  commit_results: [
    {
      row_number: 3, group_key: 'EXT-1', status: 'created', order_id: 9, order_number: 'SN-9', overbooked: true, issues: [],
      scheduling: [
        { row_number: 3, status: 'assigned' },
        { row_number: 4, status: 'pending_confirmation' },
        { row_number: 5, status: 'manual', reason: '此雪場未開啟自動排課，請由行政安排。' },
      ],
    },
    { row_number: 4, group_key: 'EXT-2', status: 'failed', issues: [issue('coach_conflict', 'error', '教練已佔用')] },
  ],
}
const photoPreview = {
  ...preview, batch_id: 23,
  summary: { ...preview.summary, import_type: 'photo', committable: 2, amount: 1500, skipped_full: 0, closed: 0 },
  row_results: [
    issue('photo_attach_ready', 'ok', '將補記至主課 SL-9 的 2027-01-27 09:00–12:00 測試雪場（主堂 ID 10），待行政安排。'),
    issue('photo_standalone_ready', 'ok', '確認後將建立獨立攝影訂單。', 4),
  ],
  order_results: [
    {
      row_number: 3, group_key: 'SL-9', status: 'ready', photo_mode: 'attach', order_number: 'SL-9', booking_id: 10,
      booking_date: '2027-01-27', booking_start_time: '09:00', booking_end_time: '12:00', booking_resort: '測試雪場',
      main_addon_fee: 200,
    },
    { row_number: 4, group_key: 'PHOTO-1', status: 'ready', photo_mode: 'standalone', expected_amount: 1800, amount: 1500 },
  ],
}
const photoResult = {
  ...photoPreview, status: 'committed', summary: { ...photoPreview.summary, created: 2 },
  commit_results: [
    {
      ...photoPreview.order_results[0], status: 'created', order_id: 9,
      issues: [issue('photo_attached', 'ok', '攝影已補記至 2027-01-27 09:00–12:00 測試雪場（主堂 ID 10），待行政安排。')],
    },
    {
      ...photoPreview.order_results[1], status: 'created', order_id: 11, order_number: 'SL-11',
      issues: [issue('photo_standalone_created', 'ok', '已建立獨立攝影訂單。應收 1,800 元，實收 1,500 元。', 4)],
    },
  ],
}
const fakeApi = {
  async downloadOrderImportTemplate(type) { downloadCalls.push(type); return {} },
  async previewOrderImport(file, type) {
    previewCalls.push([file, type])
    if (type === 'general') return preview
    if (file === fakeFile) throw { response: { data: { detail: '表頭與雪地攝影範本不符。' } } }
    return photoPreview
  },
  async commitOrderImport(...args) {
    commitCalls.push(args)
    return args[0] === photoPreview.batch_id ? photoResult : result
  },
  async fetchOrderImportFields(batchId, rowNumber) {
    assert.equal(batchId, 17)
    assert.equal(rowNumber, 6)
    return { 6: { 指定教練: 'QA 教練' } }
  },
}
const context = vm.createContext({
  React, exports: {}, Intl,
  URL: { createObjectURL: () => 'blob:test', revokeObjectURL() {} },
  setTimeout: callback => callback(),
  document: {
    createElement: () => ({ click() { downloads.push(this.download) } }),
    getElementById: () => ({ value: 'chosen' }),
  },
  require(name) {
    if (name === 'react') return {
      useState(initial) {
        const index = cursor++
        if (!(index in states)) states[index] = initial
        return [states[index], value => { states[index] = value }]
      },
    }
    if (name === 'react-router-dom') return { Link: ({ to, ...props }) => React.createElement('a', { href: to, ...props }) }
    if (name === 'lucide-react') return { CheckCircle2: () => null, Download: () => null, Upload: () => null }
    if (name === '@/utils/tenant') return { currentClientCode: () => 'test-school' }
    if (name === '../api/orderImport') return fakeApi
    if (name === '@tanstack/react-query') return { useQuery: () => ({ data: [], refetch() {} }) }
    if (name === '../components/OrderImportReview') return { default: ReviewPanel }
    if (name === '../components/OrderReconcileCard') return { default: () => null }
    throw new Error(name)
  },
})
function transpile(file) {
  return ts.transpileModule(fs.readFileSync(path.join(__dirname, '..', file), 'utf8'), {
    compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText
}
const reviewContext = vm.createContext({ React, Intl, exports: {}, require: context.require })
vm.runInContext(transpile('src/admin/components/OrderImportReview.tsx') + '\nexports.PendingOrder = PendingOrder', reviewContext)
ReviewPanel = reviewContext.exports.default
vm.runInContext(transpile('src/admin/pages/OrderImportPage.tsx') + '\nexports.PreviewDetails = PreviewDetails', context)

function nodes(element, predicate) {
  if (Array.isArray(element)) return element.flatMap(node => nodes(node, predicate))
  if (!React.isValidElement(element)) return []
  return [
    ...(predicate(element) ? [element] : []),
    ...nodes(element.props.children, predicate),
  ]
}

function page() {
  cursor = 0
  return context.exports.default()
}

function button(element, phrase) {
  return nodes(element, node => node.type === 'button' && String(node.props.children).includes(phrase))[0]
}

async function verify() {
  let tree = page()
  const instructions = renderToStaticMarkup(nodes(tree, node => node.type === 'section')[0])
  assert.match(instructions, /從最後一列範例的下一列開始填/)
  assert.match(instructions, /行政安排填 P 欄，客人指定填 AF 欄/)
  assert.match(instructions, /同單攝影另填一列，沿用主課單號，堂次備註整格只寫「隨單加購」，排課資料和金額留空/)
  assert.match(instructions, /第一列「備註」的組別標記/)
  assert.match(instructions, /請兩列（兩組）都填組別備註且內容不同（「堂次備註」或「備註」皆可）才會放行；只替其中一組加備註仍會被擋/)
  assert.match(instructions, /連續天要合成一張單時，各堂 B 欄複製相同的匯入訂單編號/)
  assert.match(instructions, /兩欄留空時系統會安排符合條件的教練/)
  assert.match(instructions, /Y 原價，新版範本另在 AE 填加購金額以拆帳。攝影已收的部分也要計入同一堂 Q 實收/)
  assert.match(instructions, /AD 指定費與 AE 加購留空表示未知，填 0 表示確認無費用/)
  assert.equal(button(tree, '一般課程').props['aria-pressed'], true)
  await button(tree, '下載 Excel 範本').props.onClick()
  assert.equal(button(tree, '上傳並預覽').props.disabled, true)
  const fileInput = nodes(tree, node => node.type === 'input' && node.props.type === 'file')[0]
  fileInput.props.onChange({ target: { files: [fakeFile] } })
  tree = page()
  assert.equal(button(tree, '上傳並預覽').props.disabled, false)
  nodes(tree, node => node.type === 'form')[0].props.onSubmit({ preventDefault() {} })
  assert.equal(button(page(), '驗證中').props.disabled, true)
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(previewCalls, [[fakeFile, 'general']])

  tree = page()
  assert.match(renderToStaticMarkup(tree), /待確認 3 張 · 可全部通過 1 張/)
  assert.match(renderToStaticMarkup(tree), /須逐筆確認/)
  const reviewPanel = nodes(tree, node => node.type === ReviewPanel)[0]
  const bulkReview = () => ReviewPanel(reviewPanel.props)
  assert.equal(button(bulkReview(), '全部通過').props.disabled, false)
  await reviewPanel.props.bulk()
  assert.deepEqual(commitCalls, [[17, false, '']])
  const finalHtml = renderToStaticMarkup(page())
  assert.match(finalHtml, /成功 1 張，跳過 0 張，失敗 1 張/)
  assert.match(finalHtml, /\/test-school\/console\/orders\/edit\?order_id=9/)
  assert.match(finalHtml, /\/test-school\/membership/)
  assert.match(finalHtml, /已記錄超賣匯入/)
  assert.match(finalHtml, /第 3 列 · 已排課/)
  assert.match(finalHtml, /第 4 列 · 待教練確認/)
  assert.match(finalHtml, /第 5 列 · 需人工安排 · 此雪場未開啟自動排課/)
  assert.match(finalHtml, /第 3 列 · 指定教練 · 教練已佔用/)

  states = []
  cursor = 0
  const detail = () => { cursor = 0; return context.exports.PreviewDetails({ batch: preview }) }
  const all = renderToStaticMarkup(detail())
  for (const value of [
    '綁定既有會員', '已跳過 2 列範例', '指定教練', '教練已佔用', '本堂已停收', '已視為不指定',
    '可匯入（請核對）', '請改檔後重傳', '滿堂預設跳過', '處理結果與下一步', '預設可建單', '有警告',
    '試算表共辨識 3 張訂單', '2 堂 · 各堂 Q 實收加總 $3,000',
    '各堂 Q 實收加總 $1,200', '首列 AB 整單實收 $1,400', 'Q 加總－AB $200',
    '整單應收－實收 $500', '第 3 列 · Q 實收 $1,000 · Y−Z 應收 $1,500 · 應收－實收 $500',
    '第 5 列 · Q 實收 $2,000 · Y−Z 應收 $2,000 · 應收－實收 $0', '指定費 未知 · 加購 未知',
    '應收 $3,500 · 實收 $3,000 · 待補款 $500', '應收 $1,000 · 實收 $1,200 · 待退款 $200',
    underpaid.message_zh, overpaid.message_zh,
  ]) {
    assert.ok(all.includes(value), value)
  }
  button(detail(), '滿堂預設跳過').props.onClick()
  assert.match(renderToStaticMarkup(detail()), /本堂會超賣/)
  assert.doesNotMatch(renderToStaticMarkup(detail()), /教練已佔用/)
  button(detail(), '請改檔後重傳').props.onClick()
  assert.match(renderToStaticMarkup(detail()), /教練已佔用/)
  assert.doesNotMatch(renderToStaticMarkup(detail()), /已視為不指定/)
  button(detail(), '可匯入（請核對）').props.onClick()
  assert.match(renderToStaticMarkup(detail()), /已視為不指定/)
  assert.doesNotMatch(renderToStaticMarkup(detail()), /教練已佔用/)

  states = []
  page()
  states[0] = fakeFile
  states[1] = { ...preview, summary: { ...preview.summary, committable: 0, amount: 0 } }
  tree = page()
  const emptyReview = nodes(tree, node => node.type === ReviewPanel)[0]
  assert.equal(button(ReviewPanel(emptyReview.props), '全部通過').props.disabled, true)
  assert.match(renderToStaticMarkup(tree), /可全部通過 0 張/)

  const reviews = []
  const paymentChoice = issue('invalid_value', 'error', '「付款狀態」（R 欄）請填選項中的值：已付款', 6, 6, ['付款狀態', '付款方式'])
  const pending = {
    ...preview.order_results[1], can_defer_assignment: true,
    issues: [...preview.order_results[1].issues, paymentChoice],
    member_choices: [{ ref: 'masked-ref', label: 'q＊＊＊@e＊＊＊' }],
    lesson_details: [{ row_number: 6, date: '2026-12-20', start: '09:00', end: '12:00',
      course: '私人課', resort: '測試雪場', coach: null }],
  }
  states = []
  const pendingCard = () => {
    cursor = 0
    return reviewContext.exports.PendingOrder({ batchId: 17, order: pending, busy: false,
      review: operation => { reviews.push(JSON.parse(JSON.stringify(operation))); return Promise.resolve(true) } })
  }
  assert.match(renderToStaticMarkup(pendingCard()), /2026-12-20 09:00–12:00 · 私人課 · 測試雪場/)
  // Merged groups: multi-lesson orders label each lesson with its group, hours and course fee; a single lesson stays plain.
  const grouped = {
    ...pending,
    lesson_details: [
      { row_number: 6, date: '2026-12-20', start: '09:00', end: '15:00', course: '全天', resort: '測試雪場', coach: null,
        group: 1, duration_hours: 6, course_fee: 1800 },
      { row_number: 7, date: '2026-12-22', start: '09:00', end: '12:00', course: '半天', resort: '測試雪場', coach: null,
        group: 1, duration_hours: 3, course_fee: 1000 },
      { row_number: 8, date: '2026-12-23', start: '09:00', end: '12:00', course: '半天', resort: '測試雪場', coach: null,
        group: 2, duration_hours: 3, course_fee: 1000 },
    ],
  }
  cursor = 0
  const groupedHtml = renderToStaticMarkup(reviewContext.exports.PendingOrder({ batchId: 17, order: grouped, busy: false, review: () => Promise.resolve(true) }))
  assert.match(groupedHtml, /第 1 組 · [\s\S]*?第 6 列 · 2026-12-20 09:00–15:00 · 全天（6 小時） · 課程費 \$?1,800/)
  assert.match(groupedHtml, /第 1 組 · [\s\S]*?第 7 列 · 2026-12-22 09:00–12:00 · 半天（3 小時） · 課程費 \$?1,000/)
  assert.match(groupedHtml, /第 2 組 · [\s\S]*?第 8 列/)
  const single = { ...pending, lesson_details: [{ ...grouped.lesson_details[0] }] }
  cursor = 0
  const singleHtml = renderToStaticMarkup(reviewContext.exports.PendingOrder({ batchId: 17, order: single, busy: false, review: () => Promise.resolve(true) }))
  assert.doesNotMatch(singleHtml, /第 1 組/)
  assert.match(singleHtml, /全天（6 小時） · 課程費/)
  assert.doesNotMatch(renderToStaticMarkup(pendingCard()), /客人指定/, '沒有客人指定時不顯示標籤')
  // 客人指定的列在預覽上要標出誰被指定，審查的人才分得出它和一般人工排定。
  const designatedOrder = { ...pending, lesson_details: [{ ...pending.lesson_details[0], designated: true, requested_coach: 'Elma' }] }
  cursor = 0
  assert.match(renderToStaticMarkup(reviewContext.exports.PendingOrder({ batchId: 17, order: designatedOrder, busy: false,
    review: () => Promise.resolve(true) })), /客人指定：Elma/)
  // Review cards name the columns of each issue, like the preview table and the result list.
  assert.match(renderToStaticMarkup(pendingCard()), /第 6 列 · 欄位：指定教練 · 教練已佔用/)
  assert.match(renderToStaticMarkup(pendingCard()), /第 6 列 · 欄位：付款狀態、付款方式 · 「付款狀態」（R 欄）請填選項中的值：已付款/)
  assert.equal(button(pendingCard(), '先建單，待人工排課').props.disabled, true)
  nodes(pendingCard(), node => node.type === 'select')[0].props.onChange({ target: { value: 'masked-ref' } })
  button(pendingCard(), '先建單，待人工排課').props.onClick()
  assert.equal(reviews[0].member_choice, 'masked-ref')
  assert.equal(reviews[0].defer_assignment, true)
  button(pendingCard(), '修改欄位').props.onClick()
  await new Promise(resolve => setImmediate(resolve))
  const editValue = () => nodes(pendingCard(), node => node.type === 'input')[0]
  assert.equal(editValue().props.value, 'QA 教練')
  editValue().props.onChange({ target: { value: ' ' } })
  assert.equal(button(pendingCard(), '儲存並重新核對').props.disabled, true)
  button(pendingCard(), '清除此欄').props.onClick()
  assert.equal(editValue().props.value, '')
  await button(pendingCard(), '儲存並重新核對').props.onClick()
  assert.deepEqual(reviews[1].edits, [{ row_number: 6, column: '指定教練', value: '', clear: true }])
  states = []

  const upload = () => nodes(page(), node => node.type === 'input' && node.props.type === 'file')[0]
  const choose = file => upload().props.onChange({ target: { files: [file] } })
  const submit = async () => {
    nodes(page(), node => node.type === 'form')[0].props.onSubmit({ preventDefault() {} })
    await new Promise(resolve => setImmediate(resolve))
  }
  const markup = () => renderToStaticMarkup(page())
  button(page(), '雪地攝影').props.onClick()
  assert.equal(button(page(), '雪地攝影').props['aria-pressed'], true)
  assert.equal(upload().key, 'photo')
  assert.equal(button(page(), '上傳並預覽').props.disabled, true)
  assert.doesNotMatch(markup(), /預覽匯入內容|我已核對預覽/)
  assert.match(markup(), /掛回主課.*選「全部校區」仍會依這一列填的校區比對/)
  assert.match(markup(), /從主課訂單詳情複製「系統訂單編號」。請勿填訂單列表上的 YYYYMMDD-NNNN/)
  assert.match(markup(), /原匯入訂單編號：填當初匯入主課的檔案 B 欄/)
  assert.match(markup(), /獨立攝影.*自己的攝影訂單、預約與收款/)
  assert.match(markup(), /填拍攝日期（同一天多堂再填開始時間）就能指定是哪一堂，也可以填雪場或主堂 ID。結束時間不使用/)
  await button(page(), '下載雪地攝影 Excel 範本').props.onClick()
  assert.deepEqual(downloadCalls, ['general', 'photo'])
  assert.deepEqual(downloads, ['snowland-order-import-template.xlsx', 'snowland-photo-import-template.xlsx'])

  choose({ name: 'not-a-spreadsheet.pdf', size: 100 })
  await submit()
  assert.match(markup(), /請選擇 \.xlsx 或 \.csv 檔案/)
  choose(fakeFile)
  await submit()
  assert.match(markup(), /表頭與雪地攝影範本不符/)
  const photoFile = { name: 'photo.xlsx', size: 100 }
  choose(photoFile)
  await submit()
  assert.deepEqual(previewCalls.at(-1), [photoFile, 'photo'])
  assert.match(markup(), /預計處理 2 筆，實收 \$1,500/)
  cursor = 0
  const photoDetail = renderToStaticMarkup(context.exports.PreviewDetails({ batch: photoPreview }))
  assert.match(photoDetail, /掛回主課 · SL-9 · 2027-01-27 09:00–12:00 測試雪場（主堂 ID 10） · 主堂加購 \$200/)
  assert.match(photoDetail, /獨立攝影訂單 · 應收 \$1,800 · 實收 \$1,500/)
  const legacyAttach = { ...photoPreview.order_results[0] }
  delete legacyAttach.booking_date
  delete legacyAttach.booking_start_time
  delete legacyAttach.booking_end_time
  delete legacyAttach.booking_resort
  const legacyDetail = renderToStaticMarkup(context.exports.PreviewDetails({ batch: { ...photoPreview, order_results: [legacyAttach] } }))
  assert.match(legacyDetail, /掛回主課 · SL-9 · 堂次 #10 · 主堂加購 \$200/)
  assert.doesNotMatch(legacyDetail, /主堂 ID/)
  assert.doesNotMatch(photoDetail, /PHOTO-1[^<]*加購/)
  assert.equal(button(page(), '確認匯入已購訂單').props.disabled, true)

  const check = () => nodes(page(), node => node.type === 'input' && node.props.type === 'checkbox')[0]
    .props.onChange({ target: { checked: true } })
  check()
  button(page(), '重新選擇檔案').props.onClick()
  assert.doesNotMatch(markup(), /預覽匯入內容|我已核對預覽/)
  choose(photoFile)
  await submit()
  assert.equal(button(page(), '確認匯入已購訂單').props.disabled, true)
  check()
  await button(page(), '確認匯入已購訂單').props.onClick()
  assert.deepEqual(commitCalls.at(-1), [23, false, ''])
  assert.match(markup(), /攝影已補記至 2027-01-27 09:00–12:00 測試雪場（主堂 ID 10），待行政安排/)
  assert.match(markup(), /已建立獨立攝影訂單。應收 1,800 元，實收 1,500 元/)
  assert.match(markup(), /order_id=11.*SL-11/)
  button(page(), '一般課程').props.onClick()
  assert.doesNotMatch(markup(), /匯入結果|我已核對預覽/)
}

verify().catch(error => { console.error(error); process.exitCode = 1 })
