import React from 'react';
import { useSiteLocale } from '../../contexts/SiteLocale';

// Data must come from an approved, attributed forecast for this published slug.
// No forecast source has been approved for the public site yet.
export function weatherState(resortSlug, weather, now = Date.now()) {
  if (!weather || weather.resortSlug !== resortSlug) return 'missing';
  if (weather.status === 'loading' || weather.status === 'failed') return weather.status;
  if (weather.status !== 'ready' || weather.publicUseApproved !== true ||
      typeof weather.source !== 'string' || !weather.source.trim() || weather.kind !== 'point-forecast') return 'missing';
  const updated = Date.parse(weather.updatedAt);
  const expires = Date.parse(weather.expiresAt);
  const forecast = Date.parse(weather.forecastAt);
  if (![updated, expires, forecast].every(Number.isFinite) || updated > now || expires <= updated || forecast < updated) return 'missing';
  if (expires <= now || forecast < now) return 'expired';
  if (![weather.temperatureC, weather.windMps, weather.precipitationMm].every(Number.isFinite) ||
      weather.windMps < 0 || weather.precipitationMm < 0 ||
      !Number.isSafeInteger(weather.precipitationHours) || weather.precipitationHours <= 0) return 'missing';
  return 'ready';
}

export default function ResortWeather({ resortSlug, weather }) {
  const { t, locale } = useSiteLocale();
  const state = weatherState(resortSlug, weather);
  if (state === 'missing') return null;

  const messages = {
    loading: '天氣預報載入中。',
    expired: '天氣預報已過期，目前沒有有效資料。',
    failed: '天氣預報暫時無法載入。',
  };
  const time = value => new Intl.DateTimeFormat(locale, {
    timeZone: 'Asia/Tokyo', dateStyle: 'medium', timeStyle: 'short',
  }).format(new Date(value));

  return <section aria-label={t('雪場天氣預報')} className="bg-[#f7f8fa] text-[#1f2937] border-t border-[#e2e8f0]">
    <div className="max-w-6xl mx-auto px-6 py-8">
      <div className="rounded-md border border-[#dbe2f0] bg-white p-5 md:p-8">
        <h2 className="text-xl font-semibold tracking-wide font-display">{t('雪場天氣預報')}</h2>
        <div role="status" className="mt-4 text-sm leading-relaxed text-[#475569]" aria-busy={state === 'loading'}>
          {state === 'ready' ? <>
            <p>{t('預報時間')} <time dateTime={weather.forecastAt}>{time(weather.forecastAt)}</time> (JST)</p>
            <dl className="my-4 grid grid-cols-2 gap-3 md:grid-cols-3">
              {[[t('預報氣溫'), `${weather.temperatureC} °C`], [t('預報風速'), `${weather.windMps} m/s`], [t('{hours} 小時預報降水量', { hours: weather.precipitationHours }), `${weather.precipitationMm} mm`]].map(([label, value]) =>
                <div key={label} className="rounded-sm bg-[#eef4fa] p-3 md:p-4">
                  <dt>{label}</dt><dd className="mt-1 text-xl font-semibold text-[#2b5f8f]">{value}</dd>
                </div>)}
            </dl>
            <p>{t('資料來源')} {weather.source}</p>
            <p>{t('更新時間')} <time dateTime={weather.updatedAt}>{time(weather.updatedAt)}</time> (JST)</p>
            <p className="mt-2">{t('單點預報僅供參考，雪場各海拔的實際天氣及積雪狀況可能不同。')}</p>
          </> : <p>{t(messages[state])}</p>}
        </div>
      </div>
    </div>
  </section>;
}
