type Reasons = Record<string, { code?: string }> | undefined

// 只解釋當月實際出現的標示，避免和一般可預約日曆混在一起。
export default function DateStatusLegend({ reasons, t }: { reasons: Reasons; t: (key: string) => string }) {
  const codes = new Set(Object.values(reasons || {}).map(reason => reason.code))
  if (!codes.has('full') && !codes.has('closed')) return null
  return <dl aria-label={t('日期標示說明')} className="mt-3 space-y-1 break-words text-xs leading-5 text-slate-600">
    {codes.has('full') && <div>
      <dt className="inline font-semibold">{t('已滿')}</dt>
      <dd className="inline"> — {t('您目前選的課程方案，當天名額已滿；可改查其他日期或方案。')}</dd>
    </div>}
    {codes.has('closed') && <div>
      <dt className="inline font-semibold">{t('停售')}</dt>
      <dd className="inline"> — {t('當天不開放販售這個課程方案，並非名額賣完。')}</dd>
    </div>}
  </dl>
}
