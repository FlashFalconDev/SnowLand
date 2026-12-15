type Reasons = Record<string, { code?: string; support_available?: boolean }> | undefined
type Translate = (key: string, values?: Record<string, string | number>) => string

// 日期格提示與圖例共用的說明文字。
const FULL = '所選方案這天的可預約名額已滿'
const CLOSED = '這天不開放預約此方案。'

// 後端個別停售訊息（結尾比對，暫停接單訊息前面帶日期）對應到三語說明。
// API 只回第一個阻擋時段的原因，文字不可寫成整天每個時段都如此。
const CLOSED_REASONS = [
  ['該時段已暫停接單', '有時段已暫停接單，這天無法預約此方案。'],
  ['此團體班已取消，請選其他時段', '有時段的團體班已取消，這天無法預約此方案。'],
  ['此團體班已完課，請選其他時段', '有時段的團體班已完課，這天無法預約此方案。'],
]

// 依原因碼與方案類型產生日期格的 title／aria-label。
export function dateStatusExplanation(
  { code, message_zh }: { code: string; message_zh?: string }, shared: boolean | undefined, t: Translate,
) {
  if (code === 'closed') return t(CLOSED_REASONS.find(([source]) => message_zh?.endsWith(source))?.[1] || CLOSED)
  if (code === 'started') return t('此時段已開始上課，請改選其他日期或時段。')
  if (code === 'coach_occupied') return t('所選教練在此時段無法安排')
  if (code === 'party_too_large' && message_zh) return message_zh
  if (code !== 'full') return t('不可預約')
  // 團體班不顯示剩位數字：API 的剩位只涵蓋已開班時段，不代表整天。
  return t(shared ? '所選方案這天的名額不足這次預約人數' : FULL)
}

// 只解釋當月實際出現的標示，避免和一般可預約日曆混在一起。
// API 整日不可選時只回第一個阻擋原因，說明文字不可寫成每個時段的結論。
export default function DateStatusLegend({ reasons, t }: { reasons: Reasons; t: Translate }) {
  // 支援滿額的日子格內寫「洽客服」（說明在日曆下方），不算「已滿」，圖例只解釋實際出現的標示。
  const codes = new Set(Object.values(reasons || {}).filter(reason => !reason.support_available).map(reason => reason.code))
  if (!codes.has('full') && !codes.has('closed')) return null
  return <dl aria-label={t('日期標示說明')} className="mt-3 space-y-1 break-words text-xs leading-5 text-slate-600">
    {codes.has('full') && <div>
      <dt className="inline font-semibold">{t('已滿')}</dt>
      <dd className="inline"> — {t('{full}，或團體班剩餘位數不足這次預約人數；與停售不同（部分時段可能是其他原因不開放）。', { full: t(FULL) })}</dd>
    </div>}
    {codes.has('closed') && <div>
      <dt className="inline font-semibold">{t('停售')}</dt>
      <dd className="inline"> — {t(CLOSED)}</dd>
    </div>}
  </dl>
}
