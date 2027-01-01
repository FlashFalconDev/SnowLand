const dayMs = 86_400_000;

function readDay(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return NaN;
  const day = Date.parse(`${value}T00:00:00Z`);
  return Number.isFinite(day) && new Date(day).toISOString().slice(0, 10) === value ? day : NaN;
}

function text(value) {
  return typeof value === 'string' ? value.trim() : '';
}

export function readNewYearOffer(items) {
  const matches = items.filter(item => item.external_id === 'newyear-2027' && ['active', 'ended'].includes(item.status));
  if (matches.length !== 1) return null;
  const [item] = matches;
  const offer = item.metadata?.newYearOffer;
  const title = text(item.title);
  const code = text(offer?.code);
  const closesAt = text(offer?.closesAt);
  if (!title || !code || !/T.*(?:Z|[+-]\d{2}:\d{2})$/.test(closesAt)) return null;
  const deadline = Math.min(Date.parse(closesAt), item.end_at ? Date.parse(item.end_at) : Infinity);
  const periods = offer.lessonPeriods;
  if (!Number.isFinite(deadline) || !Array.isArray(periods) || !periods.length || periods.length > 20) return null;

  const lessonPeriods = periods.map(period => ({ start: text(period?.start), end: text(period?.end) }));
  const starts = lessonPeriods.map(({ start }) => readDay(start));
  const ends = lessonPeriods.map(({ end }) => readDay(end));
  if (ends.some((end, index) => !(end >= starts[index])) || Math.max(...ends) - Math.min(...starts) > 366 * dayMs) return null;
  const hero = text(offer.heroImage);
  const faq = new Map();
  for (const entry of Array.isArray(offer.faq) ? offer.faq : []) {
    const question = text(entry?.question);
    const answer = text(entry?.answer);
    if (question && answer) faq.set(question, { question, answer });
  }
  return {
    title, code, deadline, lessonPeriods, summary: text(item.summary), instructions: text(offer.instructions),
    ended: item.status === 'ended', heroImage: /^(https:\/\/|\/(?![\/\\]))/.test(hero) ? hero : '',
    faq: [...faq.values()],
  };
}

const copyByLocale = {
  'zh-Hant': {
    heading: '新年優惠', loading: '正在載入優惠。', unavailable: '目前沒有可顯示的優惠。',
    datesLink: '查看優惠日期', codeLabel: '優惠碼', copyLabel: '複製優惠碼', copied: '優惠碼已複製',
    copyFailed: '無法自動複製，請選取優惠碼手動複製。', deadlineLabel: '預約截止日（台灣時間）',
    ended: '活動已結束', booking: '預約滑雪課程', lessonDates: '適用上課日期', qualifyingDate: '優惠日期',
    lessonTerms: '優惠碼會檢查同筆訂單的每一堂適用課程。請將不在優惠日期內的課程分開下單。',
    weekdays: ['日', '一', '二', '三', '四', '五', '六'], resortHeading: '授課雪場',
    instructions: '優惠使用方式', faqHeading: '常見問題',
  },
  en: {
    heading: 'New Year offer', loading: 'Loading offer.', unavailable: 'No offer is currently available.',
    datesLink: 'View eligible dates', codeLabel: 'Discount code', copyLabel: 'Copy code', copied: 'Code copied',
    copyFailed: 'Copy the discount code manually.', deadlineLabel: 'Booking deadline (Taipei time)',
    ended: 'This offer has ended', booking: 'Book a ski lesson', lessonDates: 'Eligible lesson dates',
    qualifyingDate: 'Eligible date', lessonTerms: 'The code checks every applicable lesson in the order. Book lessons outside these dates separately.',
    weekdays: ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'], resortHeading: 'Lesson resorts',
    instructions: 'How to use the offer', faqHeading: 'Frequently asked questions',
  },
  ja: {
    heading: '新年キャンペーン', loading: 'キャンペーンを読み込み中です。', unavailable: '現在表示できるキャンペーンはありません。',
    datesLink: '対象日を確認', codeLabel: '割引コード', copyLabel: 'コードをコピー', copied: 'コードをコピーしました',
    copyFailed: '割引コードを手動でコピーしてください。', deadlineLabel: '予約締切（台湾時間）',
    ended: 'キャンペーンは終了しました', booking: 'スキーレッスンを予約', lessonDates: '対象レッスン日', qualifyingDate: '対象日',
    lessonTerms: '同じ注文に含まれる対象レッスンの日付を確認します。対象外の日は別にご予約ください。',
    weekdays: ['日', '月', '火', '水', '木', '金', '土'], resortHeading: 'レッスン会場',
    instructions: 'キャンペーンの利用方法', faqHeading: 'よくある質問',
  },
};

export function getNewYearOfferCopy(locale) {
  const lang = Object.hasOwn(copyByLocale, locale) ? locale : 'zh-Hant';
  return { ...copyByLocale[lang], lang };
}
