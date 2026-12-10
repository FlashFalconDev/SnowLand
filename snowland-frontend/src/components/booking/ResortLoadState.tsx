import { useSiteLocale } from '../../contexts/SiteLocale'

export default function ResortLoadState({ status, onRetry }: { status: 'loading' | 'error'; onRetry: () => void }) {
  const { t } = useSiteLocale()
  if (status === 'loading') return <p role="status" className="py-8 text-center text-sm text-[#6b7280]">{t('載入雪場中...')}</p>
  return <div role="alert" className="py-8 text-center text-sm text-red-600">
    <p>{t('雪場資料暫時無法載入，請稍後再試。')}</p>
    <button type="button" onClick={onRetry} className="mt-3 min-h-11 rounded-full border border-current px-5">{t('重新載入雪場')}</button>
  </div>
}
