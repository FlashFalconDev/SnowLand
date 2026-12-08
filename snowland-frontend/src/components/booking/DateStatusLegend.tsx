type Reasons = Record<string, { code?: string }> | undefined

// 只解釋當月實際出現的標示，避免和一般可預約日曆混在一起。
// API 整日不可選時只回第一個阻擋原因，說明文字不可寫成每個時段的結論。
export default function DateStatusLegend({ reasons, t }: { reasons: Reasons; t: (key: string) => string }) {
  const codes = new Set(Object.values(reasons || {}).map(reason => reason.code))
  if (!codes.has('full') && !codes.has('closed')) return null
  return <dl aria-label={t('日期標示說明')} className="mt-3 space-y-1 break-words text-xs leading-5 text-slate-600">
    {codes.has('full') && <div>
      <dt className="inline font-semibold">{t('已滿')}</dt>
      <dd className="inline"> — {t('所選方案這天可預約的時段，名額不足以接受這次預約的人數（部分時段可能是其他原因不開放）。')}</dd>
    </div>}
    {codes.has('closed') && <div>
      <dt className="inline font-semibold">{t('停售')}</dt>
      <dd className="inline"> — {t('這天不開放預約此方案。')}</dd>
    </div>}
  </dl>
}
