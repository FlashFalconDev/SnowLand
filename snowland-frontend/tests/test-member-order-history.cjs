const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const vm = require('node:vm')
const root = path.resolve(__dirname, '..')
const localRequire = Module.createRequire(path.join(root, 'package.json'))
const ts = localRequire('typescript')
const React = localRequire('react')
const { renderToStaticMarkup } = localRequire('react-dom/server')
const source = fs.readFileSync(path.join(root, 'src/pages/site/MembershipPage.jsx'), 'utf8')
const balanceContext = vm.createContext({ exports: {}, require: name => name.includes('settlementPreview') ? require('./helpers/settlement-harness.cjs') : localRequire(name) })
vm.runInContext(ts.transpileModule(fs.readFileSync(path.join(root,
  'src/components/OrderAmendmentBalance.jsx'), 'utf8'), { fileName: 'balance.jsx', compilerOptions: {
  jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, esModuleInterop: true,
} }).outputText, balanceContext)
const between = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)))
const moneyContext=vm.createContext({React,exports:{},require:name=>name.includes('settlementPreview')?require('./helpers/settlement-harness.cjs'):require('./helpers/site-locale-harness.cjs')(React)})
vm.runInContext(ts.transpileModule(fs.readFileSync(path.join(root,'src/components/booking/SettlementSummary.tsx'),'utf8'),{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText,moneyContext)
const context = vm.createContext({ React, Intl, Date, Number, formatPaymentValue:require('./helpers/settlement-harness.cjs').formatPaymentValue,
  useSiteLocale: require('./helpers/site-locale-harness.cjs')(React).useSiteLocale,
  SettlementSummary:moneyContext.exports.default,settlementAmount:moneyContext.exports.settlementAmount,
  OrderAmendmentBalance: balanceContext.exports.default,
  requestJson: async () => ({ items: [] }),
  useLocation: () => ({ pathname: '/membership/orders/1' }),
  SiteLink: ({ to, children, ...props }) => React.createElement('a', { href: to, ...props }, children),
  ChevronRight: () => null, SharedClassSummary: () => null, CancellationForm: () => null,
  ClassGroupQRImage: () => null, EmptyState: () => null })
const code = between('const formatDate =', 'const ageOptions =')
  + between('function OrderCard(', 'function CancellationForm(')
  + between('function SharedClassSummary(', 'function Orders(')
  + between('function Orders(', 'function PreCourseForm(')
vm.runInContext(ts.transpileModule(code, { fileName: 'membership.jsx', compilerOptions: {
  jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
} }).outputText, context)
const course = (status, resort, date) => ({ id: resort, status, resort, course_type: 'QA單板', people: 1,
  coach: 'QA教練', bookings: [{ id: date, date, start_time: '09:00', end_time: '11:00' }] })
const cancelled = course('cancelled', '歷史雪場', '2026-10-17')
const active = course('manually_assigned', '有效雪場', '2026-11-06')
const order = { id: 1, order_number: 'QA-only', payment_status: 'paid', total_amount: 10000,
  reservations: [cancelled, active] }
const renderCard = item => renderToStaticMarkup(React.createElement(context.OrderCard, { order: item, showActions: false }))
const equipmentOrder = { ...order, reservations: [cancelled, {
  ...active,
  equipment_label: '加購協助時間',
  equipment_assistance: { label: '16:00–16:30', day_type: 'previous_day', dates: ['2026-11-05'] },
}] }
const renderDetail = item => renderToStaticMarkup(React.createElement(context.Orders, { data: { orders: [item] } }))
const withSlotLabel = (label, day_type = 'previous_day') => ({ ...equipmentOrder, reservations: [cancelled, { ...equipmentOrder.reservations[1],
  equipment_assistance: { ...equipmentOrder.reservations[1].equipment_assistance, label, day_type } }] })
let failed = 0
for (const [name, check] of [
  ['summary prefers active course over earlier cancelled history', () => {
    const html = renderCard(order)
    assert.ok(html.includes('有效雪場'))
    assert.ok(!html.includes('歷史雪場'))
  }],
  ['fully cancelled order still shows historical course', () => {
    assert.ok(renderCard({ ...order, reservations: [cancelled] }).includes('歷史雪場'))
  }],
  ['list hides order number; detail retains it', () => {
    assert.ok(!renderCard(order).includes('QA-only'))
    const detail = renderToStaticMarkup(React.createElement(context.Orders, { data: { orders: [order] } }))
    assert.ok(detail.includes('QA-only'))
  }],
  ['detail shows the selected equipment and dated assistance without adding rows to empty courses', () => {
    assert.ok(!renderCard(equipmentOrder).includes('裝備方式'))
    const html = renderDetail(equipmentOrder)
    assert.equal((html.match(/裝備方式/g) || []).length, 1)
    assert.match(html, /裝備方式：加購協助時間/)
    assert.match(html, /裝備協助時段：課程前一日 · 2026\/11\/05 · 16:00–16:30/)
    assert.doesNotMatch(renderDetail(order), /裝備方式|裝備協助時段/)
    const cases = {
      previous_day: ['課程前一日', ['課程前一日 16:00–16:30', '16:00–16:30 — 課程前一日', '前一日：16:00-16:30',
        '16:00~16:30（課程前一日）']],
      same_day: ['課程當日', ['課程當日 08:00–08:30', '08:00–08:30 · 課程當日']],
    }
    for (const [dayType, [day, dayAndTime]] of Object.entries(cases)) {
      const line = label => renderDetail(withSlotLabel(label, dayType)).match(/裝備協助時段：[^<]*/)[0]
      for (const label of dayAndTime) assert.equal(line(label), `裝備協助時段：2026/11/05 · ${label}`)
      for (const label of [day, `${day} 16:00`, `16:00–16:30，改期截止為${day}`, `16:00–16:30，改期截止：${day}`,
        `${day}起不可改期`, `${day} 17:00 前可改期`, `改期期限 16:00 ${day}`, `${day} 16:00–16:30 櫃台集合`,
        `請於 ${day} 16:00–16:30`]) {
        assert.equal(line(label), `裝備協助時段：${day} · 2026/11/05 · ${label}`)
      }
    }
    for (const [dayType, day, names] of [
      ['previous_day', '課程前一日', ['受講日前日 16:00〜16:30', '16:00–16:30 · The day before the lesson']],
      ['same_day', '課程當日', ['受講日当日：08:00〜08:30', 'Lesson day, 08:00 to 08:30']],
    ]) {
      for (const name of names) {
        assert.ok(renderDetail(withSlotLabel(name, dayType)).includes(
          '裝備協助時段：' + day + ' · 2026/11/05 · ' + name + '<'), 'foreign label needs the Chinese day')
      }
    }
    const otherDay = renderDetail(withSlotLabel('課程當日 16:00–16:30'))
    assert.ok(otherDay.includes('裝備協助時段：課程前一日 · 2026/11/05 · 課程當日 16:00–16:30<'), 'mismatched day keeps both')
  }],
  ['summary and detail use the same member-visible coach label', () => {
    const renderDetail = reservation => renderToStaticMarkup(React.createElement(context.Orders, {
      data: { orders: [{ ...order, reservations: [reservation] }] },
    }))
    for (const reservation of [
      { ...active, coach: '安排中', is_preferred_coach: false },
      { ...active, coach: '安排中', is_shared_class: true, is_preferred_coach: true },
    ]) {
      const html = renderDetail(reservation)
      assert.equal((html.match(/由學校安排/g) || []).length, 2)
      assert.ok(!html.includes('不指定') && !html.includes('QA教練'))
    }
    for (const is_preferred_coach of [true, false]) {
      const html = renderDetail({ ...active, is_preferred_coach })
      assert.equal((html.match(/QA教練/g) || []).length, 2)
    }
    const pending = renderDetail({ ...active, coach: '安排中', is_preferred_coach: true })
    assert.equal((pending.match(/指定教練待安排/g) || []).length, 2)
  }],
  ['card days count unique active dates, not sessions or cancelled history', () => {
    const html=renderCard({...order,reservations:[cancelled,{...active,bookings:[
      {id:1,date:'2026-11-06'},{id:2,date:'2026-11-06'},{id:3,date:'2026-11-08'}]},
      {...active,id:7,resort:'第二雪場',bookings:[{id:4,date:'2026-11-08'},{id:5,date:'2026-11-09'}]}]})
    assert.ok(html.includes('天數'));assert.ok(html.includes('3 天'))
    assert.ok(html.includes('2026/11/06'));assert.ok(html.includes('2026/11/09'))
    assert.ok(html.includes('另有 1 項課程'));assert.ok(!html.includes('歷史雪場'))
  }],
  ['expired cancelled history retains its stored price without calling it payable', () => {
    const html=renderCard({...order,payment_status:'expired',total_amount:0,historical_amount:7600,reservations:[cancelled]})
    assert.ok(html.includes('取消前訂單金額'));assert.ok(html.includes('7,600'));assert.ok(!html.includes('前往付款'))
    const free=renderCard({...order,payment_status:'expired',total_amount:5000,historical_amount:0,reservations:[cancelled]})
    assert.ok(free.includes('NT$ 0'));assert.ok(!free.includes('5,000'),'Stored zero must not fall back to a different amount')
  }],
  ['active partial order and approved refund retain their existing amount semantics', () => {
    const mixed=renderCard({...order,total_amount:1000,historical_amount:7600})
    assert.ok(mixed.includes('NT$ 1,000'));assert.ok(!mixed.includes('7,600'));assert.ok(!mixed.includes('取消前訂單金額'))
    const refunded=renderCard({...order,total_amount:0,historical_amount:7600,reservations:[cancelled],cancellation:{status:'approved',original_amount:6800}})
    assert.ok(refunded.includes('原訂單金額'));assert.ok(refunded.includes('6,800'));assert.ok(!refunded.includes('7,600'))
  }],
  ['photo summary uses service setting, not the category name', () => {
    const html = renderCard({...order,reservations:[{...active,service_type:'photo',course_type:'影像方案'}]})
    assert.ok(html.includes('攝影方案') && html.includes('攝影師') && html.includes('預約數量'))
    assert.ok(html.includes('QA教練'),'Photography keeps its actually assigned photographer name')
    assert.ok(!html.includes('>教練</span>') && !html.includes('>人數</span>'))
  }],
  ['cancelled JPY history uses the frozen original amount instead of active zero', () => {
    const html=renderCard({...order,reservations:[cancelled],total_amount:0,cancellation:{status:'approved',original_amount:9500,refund_amount:7125,
      settlement:{currency:'JPY',original_amount:42750,refund_amount:32063,rate:'4.50000000'}}})
    assert.ok(html.includes('日幣 JPY ¥ 42,750'))
    assert.ok(html.includes('日幣 JPY ¥ 32,063'))
    assert.ok(!html.includes('JPY ¥ 0'))
  }],
  ['JPY member card distinguishes locked settlement from the TWD pricing basis', () => {
    const html=renderCard({...order,settlement:{currency:'JPY',base_currency:'TWD',amount:45000,base_amount:10000,rate:'4.50000000',locked_at:'2026-10-19T03:00:00Z'}})
    assert.ok(html.includes('日幣 JPY ¥ 45,000'))
    assert.ok(html.includes('台幣計價基準 NT$ 10,000'))
    assert.ok(!html.includes('請使用日幣匯款'),'An order listing is not payment authorization while waiting for a coach')
    const detail=renderToStaticMarkup(React.createElement(context.Orders,{data:{orders:[{...order,settlement:{currency:'JPY',base_currency:'TWD',amount:45000,base_amount:10000,rate:'4.50000000'}}]}}))
    assert.equal((detail.match(/aria-label="付款幣別與金額"/g)||[]).length,1,'Detail must not duplicate the same currency summary')
  }],
  ['detail marks cancelled course instead of presenting it as active', () => {
    const html = renderToStaticMarkup(React.createElement(context.Orders, { data: { orders: [order] } }))
    assert.ok(html.includes('歷史雪場'))
    assert.ok(html.includes('已取消'))
    assert.equal((html.match(/填寫學員與課前資料/g) || []).length, 1)
  }],
  ['inconsistent payment records request review instead of another payment', () => {
    const review={...order,payment_status:'unpaid',payment_hold_status:'payment_records_review'}
    const card=renderCard(review)
    assert.ok(card.includes('付款紀錄待核對'));assert.ok(!card.includes('前往付款'))
    const detail=renderToStaticMarkup(React.createElement(context.Orders,{data:{orders:[review]}}))
    assert.ok(detail.includes('請勿再次付款'));assert.ok(!detail.includes('前往付款'))
  }],
  ['elapsed deadline hides payment links and explains the hold', () => {
    const expired={...order,payment_status:'unpaid',payment_hold_status:'expired'}
    assert.ok(!renderCard(expired).includes('前往付款'))
    const detail=renderToStaticMarkup(React.createElement(context.Orders,{data:{orders:[expired]}}))
    assert.ok(detail.includes('付款保留期已結束'))
    assert.ok(!detail.includes('前往付款'))
  }],
]) {
  try { check(); console.log('PASS', name) }
  catch (error) { failed++; console.error('FAIL', name, error.message) }
}
for (const [language, button, days, equipment, prefix, day, ownName, foreignName, sameDay, ownSameDay] of [
  ['en', 'Book again', 'Days', 'Equipment: Additional assistance time', 'Equipment assistance time: ',
    'The day before the lesson', '16:00–16:30 · The day before the lesson', '受講日前日 16:00〜16:30',
    'The lesson day', 'Lesson day, 08:00 to 08:30'],
  ['ja', '再予約', '日数', '用具の手配：追加のサポート時間', '装備サポートの時間帯：',
    '受講日前日', '受講日前日 16:00〜16:30', '16:00–16:30 · The day before the lesson',
    '受講日当日', '受講日当日：08:00〜08:30'],
]) {
  try{
    context.useSiteLocale=require('./helpers/site-locale-harness.cjs')(React,language).useSiteLocale
    const html=renderToStaticMarkup(React.createElement(context.OrderCard,{order,onQuickRebook(){}}))
    assert.ok(html.includes(button)&&html.includes(days),`${language}: real OrderCard must use locale context`)
    assert.ok(html.includes('有效雪場'),'Never machine-translate CMS names')
    assert.ok(!html.includes('另有 ')&&!html.includes('再次預約'))
    const equipmentDetail = renderDetail(equipmentOrder)
    assert.ok(equipmentDetail.includes(equipment))
    assert.ok(equipmentDetail.includes(prefix + day + ' · 2026/11/05 · 16:00–16:30'))
    const checkSlot = (name, expected, dayType = 'previous_day') => {
      assert.ok(renderDetail(withSlotLabel(name, dayType)).includes(prefix + expected + '<'),
        language + ': unexpected assistance line for ' + name)
    }
    checkSlot(ownName, '2026/11/05 · ' + ownName)
    checkSlot(ownSameDay, '2026/11/05 · ' + ownSameDay, 'same_day')
    checkSlot('課程當日 08:00–08:30', sameDay + ' · 2026/11/05 · 課程當日 08:00–08:30', 'same_day')
    for (const name of ['課程前一日 16:00–16:30', foreignName, '16:00–16:30，改期截止為課程前一日',
      day, day + ' 16:00', '16:00']) {
      checkSlot(name, day + ' · 2026/11/05 · ' + name)
    }
    const shared=renderToStaticMarkup(React.createElement(context.SharedClassSummary,{summary:{status:'ready',registered_students:3,minimum_students:2,other_students:1,ability_level_label:'Lv2'}}))
    assert.ok(!shared.includes('已報名')&&!shared.includes('同班其他學員'))
    assert.ok(shared.includes('Lv2'))
    console.log('PASS member order and shared-class owned UI',language)
  }catch(error){failed++;console.error('FAIL member locale',language,error.message)}
}
if (failed) process.exitCode = 1
