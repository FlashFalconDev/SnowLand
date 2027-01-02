const assetBase = '/specialoffers/newyear-2027';

export const newYearOffer = {
  code: '2627HNY',
  closesAt: '2027-02-01T00:00:00+08:00',
  timeZone: 'Asia/Taipei',
  discountPercent: 3,
  lessonPeriods: [
    { start: '2027-01-05', end: '2027-01-22' },
    { start: '2027-02-15', end: '2027-02-28' },
  ],
  heroImage: `${assetBase}/hero.webp`,
  mapImage: `${assetBase}/map.jpg`,
};

// Add future translations here. Until they are approved, the entire offer falls back to Chinese.
const copyByLocale = {
  'zh-Hant': {
    lang: 'zh-Hant',
    title: '2027 新年限定｜三羊開泰',
    offerLine: '北海道滑雪課程 {percent}% OFF',
    heroAlt: '2027 新年限定，三羊開泰，北海道滑雪課程 3% OFF。三隻羊與滑雪學員在雪地上。',
    datesLink: '查看優惠日期',
    codeLabel: '新年優惠碼',
    copyLabel: '複製優惠碼',
    copied: '優惠碼已複製',
    copyFailed: '無法自動複製，請選取上方優惠碼手動複製。',
    deadlineLabel: '預約截止日（台灣時間）',
    ended: '活動已結束',
    booking: '預約滑雪課程',
    contact: '聯絡我們',
    lessonDates: '新年優惠課程日期',
    lessonTerms: '優惠僅適用於下列上課日期。輸入優惠碼時，系統會檢查同筆訂單的每一堂滑雪課。若有課程超出優惠日期，請將優惠日期的課程分開下單。加課、續課請先聯絡客服。',
    orderLessonTerms: '每筆付款訂單分別核對。至少一堂滑雪課落在下列優惠日期內，該筆訂單的滑雪課費即可享 3% 折扣，包含優惠日期外的滑雪課。攝影與加購不計入。加課、續課請先聯絡客服。',
    lessonTermsUnavailable: '請於付款前，在預約的金額明細確認優惠資格。',
    qualifyingDate: '優惠日期',
    weekdays: ['日', '一', '二', '三', '四', '五', '六'],
    resortHeading: 'SnowLand 在北海道哪些雪場授課？',
    resortDetails: 'SnowLand 在北海道多個雪場提供滑雪教學服務。各雪場可安排的課程依教練排課狀況而異，實際可預約的雪場、日期及時段，請以預約系統顯示為準。',
    resortBooking: '查看可預約課程',
    mapAlt: '北海道授課雪場分布圖，涵蓋旭川與富良野、星野與夕張、札幌周邊、留壽都與喜樂樂。',
    openMap: '放大授課雪場地圖（另開視窗）',
    instructions: '優惠使用方式',
    pastInstructions: '原活動使用方式',
    newBooking: '新訂滑雪課程',
    newBookingDetails: '選好雪場與日期後，在訂課第 3 步「金額明細」輸入優惠碼 {code}，送出訂單前要填好。付款前請確認金額明細顯示 {percent}% 的課程折扣。',
    addLesson: '已經訂好課，想再多滑一天？',
    addLessonDetails: '請將原訂單資料、想加課或續課的日期及優惠碼提供給客服，由客服確認教練空檔、上課日期及折抵金額。',
    askSupport: '聯絡客服詢問加課',
    previousOrder: [
      {
        title: '原課程訂單未使用早早鳥／早鳥優惠',
        details: '新增課程符合活動日期時可享 {rate} 折。原訂單能否回溯享優惠、能折多少，由客服核對後在新訂單處理。',
      },
      {
        title: '原課程訂單已使用早早鳥／早鳥優惠',
        details: '原訂單保留早鳥優惠。加課或續課是否符合 {rate} 折資格，由客服核對後處理。',
      },
    ],
    faqHeading: '常見問題',
    faq: [
      {
        question: '已經報名，沒有加課也可以補折扣嗎？',
        answer: '這次優惠限新訂單使用，包含加課及續課。若沒有新增課程，原訂單金額維持不變。',
      },
      {
        question: '二月的課程也要在一月底前預約嗎？',
        answer: '是的，{deadline} 是這次活動的預約截止日。適用的上課日期請參考上方日曆，請在截止前送出訂單。',
      },
      {
        question: '舊生推薦優惠可以一起使用嗎？',
        answer: '請在送出訂單前，於「從哪裡得知 / 活動來源」選擇「舊生推薦」，並填寫推薦人姓名。客服會在收到訂單後確認推薦資格與能否併用，確認後處理折抵。',
      },
      {
        question: '怎麼確認已經預約成功？',
        answer: '送出預約後，請依課程訂單通知完成付款，並確認是否收到 SnowLand 的課程確認通知。',
      },
    ],
  },
};

export function getNewYearOfferCopy(locale) {
  return copyByLocale[locale] ?? copyByLocale['zh-Hant'];
}
