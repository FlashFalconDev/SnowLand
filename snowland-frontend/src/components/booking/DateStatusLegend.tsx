type Reasons = Record<string, { code?: string }> | undefined
type Translate = (key: string, values?: Record<string, string | number>) => string

// 日期格提示與圖例共用的說明文字。
const FULL = '所選方案這天的可預約名額已滿'
const CLOSED = '這天不開放預約此方案。'

// 依原因碼與方案類型產生日期格的 title／aria-label。
export function dateStatusExplanation(code: string, { shared, slots = [], people }: {
  shared?: boolean; slots?: Array<{ remaining_capacity: number }>; people: number
}, t: Translate) {
  if (code === 'closed') return t(CLOSED)
  if (code === 'started') return t('此時段已開始上課，請改選其他日期或時段。')
  if (code === 'coach_occupied') return t('所選教練在此時段已被占用，請改選教練或時段。')
  if (code !== 'full') return t('不可預約')
  if (!shared) return t(FULL)
  // 剩位足夠但另有原因不開放的時段，不能拿來說明「不足」。
  const short = slots.map(slot => slot.remaining_capacity).filter(count => count < people)
  return short.length
    ? t('剩 {count} 位，不足這次預約人數', { count: Math.max(...short) })
    : t('所選方案這天的名額不足這次預約人數')
}

// 只解釋當月實際出現的標示，避免和一般可預約日曆混在一起。
// API 整日不可選時只回第一個阻擋原因，說明文字不可寫成每個時段的結論。
export default function DateStatusLegend({ reasons, t }: { reasons: Reasons; t: Translate }) {
  const codes = new Set(Object.values(reasons || {}).map(reason => reason.code))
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
