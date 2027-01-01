import React, { useEffect, useState } from 'react';
import { useSiteLocale } from '../../contexts/SiteLocale';
import { fetchResortWeather, nextForecastChange, visibleForecast, weatherLabels } from '../../api/resortWeather';

const timeZone = 'Asia/Tokyo';

export default function ResortWeather({ resortSlug }) {
  const { t, locale } = useSiteLocale();
  const [weather, setWeather] = useState(null);
  useEffect(() => {
    if (!resortSlug) return undefined;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 3500);
    let expiry;
    function scheduleDisplay(data) {
      const visible = visibleForecast(resortSlug, data);
      setWeather(visible);
      if (visible) {
        const now = Date.now();
        expiry = setTimeout(() => scheduleDisplay(data), nextForecastChange(visible, now) - now);
      }
    }
    fetchResortWeather(resortSlug, controller.signal).then(data => {
      if (!controller.signal.aborted) scheduleDisplay(data);
    }).finally(() => clearTimeout(timeout));
    return () => {
      controller.abort();
      clearTimeout(timeout);
      clearTimeout(expiry);
    };
  }, [resortSlug]);

  const forecast = visibleForecast(resortSlug, weather);
  if (!forecast) return null;
  const heading = t('區域天氣預報');
  const formatIssue = new Intl.DateTimeFormat(locale, { timeZone, dateStyle: 'medium', timeStyle: 'short' });
  const formatDay = new Intl.DateTimeFormat(locale, { timeZone, dateStyle: 'medium' });

  return <section aria-label={heading} className="border-t border-[#e2e8f0] bg-[#f7f8fa] text-[#1f2937]">
    <div className="mx-auto max-w-6xl px-6 py-8">
      <div className="rounded-md border border-[#dbe2f0] bg-white p-5 md:p-8">
        <h2 className="font-display text-xl font-semibold tracking-wide">{heading}</h2>
        <p className="mt-2 font-semibold" lang="ja">{forecast.areaName}</p>
        <p className="mt-1 text-sm text-[#475569]">{t('日本氣象廳發布的區域預報，涵蓋整個區域。雪場實際天氣可能不同。')}</p>
        <ul className="my-4 grid grid-cols-1 gap-3 md:grid-cols-3">
          {forecast.days.map(day => {
            const label = weatherLabels[day.weatherCode];
            return <li key={day.forecastDate} className="rounded-sm bg-[#eef4fa] p-3 md:p-4">
              <time dateTime={day.forecastDate} className="font-semibold">{formatDay.format(Date.parse(`${day.forecastDate}T00:00:00+09:00`))}</time>
              {label && locale !== 'ja' && <p className="mt-1 text-lg font-semibold text-[#2b5f8f]">{t(label)}</p>}
              <p lang="ja" className="mt-1 break-words text-sm">{day.weatherJa}</p>
            </li>;
          })}
        </ul>
        <div className="space-y-1 text-sm text-[#475569]">
          <p>{t('發布時間')} <time dateTime={forecast.issuedAt}>{formatIssue.format(new Date(forecast.issuedAt))}</time> (JST)</p>
          <p>{t('資料來源')} <a href={forecast.sourceUrl} className="underline">{t('日本氣象廳')} <span lang="ja">{forecast.publishingOffice}</span></a></p>
          <p>{t('SnowLand 擷取與中文對照')}</p>
        </div>
      </div>
    </div>
  </section>;
}
