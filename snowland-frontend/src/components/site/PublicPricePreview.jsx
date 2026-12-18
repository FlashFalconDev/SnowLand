import React, { useState } from 'react';
import { useSiteLocale } from '../../contexts/SiteLocale';
import { quoteJpyPreview } from '../../utils/settlementPreview';

const currencies = ['TWD', 'JPY', 'USD', 'HKD', 'CNY'];

// Each approved rate must cover the exact published table, including its period
// and base price lines. An unrelated booking quote or market rate is insufficient.
export function priceScope(resortSlug, pricing, priceTab) {
  const plan = pricing?.plans?.[priceTab];
  if (pricing?.currency !== 'NT$' || !pricing.season_label || !plan?.period ||
      !Array.isArray(pricing.columns) || !pricing.columns.includes('full') ||
      pricing.columns.some(column => !['full', 'half'].includes(column)) ||
      new Set(pricing.columns).size !== pricing.columns.length || !Array.isArray(plan.rows) || !plan.rows.length) return null;
  return {
    resortSlug, season: pricing.season_label, priceTab, period: plan.period,
    columns: pricing.columns,
    columnLabels: pricing.columns.map(column => pricing.column_labels?.[column] ?? null),
    rows: plan.rows.map(row => [row.label, ...pricing.columns.map(column => row[column] ?? null)]),
  };
}

export function eligiblePublicRates(scope, rates, now = Date.now()) {
  if (!scope || !Array.isArray(rates)) return [];
  const amounts = scope.rows.flatMap(row => row.slice(1)).filter(value => value !== null && value !== '');
  if (!amounts.length || amounts.some(value => !Number.isSafeInteger(value) || value < 0)) return [];
  return currencies.slice(1).flatMap(currency => {
    const matches = rates.filter(rate => rate?.currency === currency && rate.scope &&
      Object.keys(scope).every(key => JSON.stringify(rate.scope[key]) === JSON.stringify(scope[key])));
    if (matches.length !== 1) return [];
    const rate = matches[0];
    const updated = Date.parse(rate.updatedAt);
    const expires = Date.parse(rate.expiresAt);
    if (rate.publicUseApproved !== true || rate.status !== 'active' ||
        typeof rate.source !== 'string' || !rate.source.trim() ||
        !Number.isFinite(updated) || !Number.isFinite(expires) || updated > now || expires <= now ||
        !amounts.every(amount => quoteJpyPreview([amount], [0], rate.rate, true, currency))) return [];
    return [rate];
  });
}

export function usePublicPricePreview(resortSlug, pricing, priceTab, rates) {
  const [requestedCurrency, setCurrency] = useState('TWD');
  const scope = priceScope(resortSlug, pricing, priceTab);
  const eligible = eligiblePublicRates(scope, rates);
  const selected = eligible.find(rate => rate.currency === requestedCurrency);
  const currency = selected?.currency ?? 'TWD';
  const formatPrice = value => {
    if (value === null || value === undefined || value === '') return '—';
    if (typeof value !== 'number') return String(value);
    if (selected) {
      const estimate = quoteJpyPreview([value], [0], selected.rate, true, currency);
      if (estimate) return `${currency} ${estimate.totalLabel}`;
    }
    return `${pricing?.currency ?? 'NT$'}${value.toLocaleString('en-US')}`;
  };
  return { currency, setCurrency, eligible, selected, formatPrice };
}

export function PublicCurrencySelect({ preview }) {
  const { t } = useSiteLocale();
  return <select aria-label={t('課程參考幣別')} value={preview.currency}
    onChange={event => preview.setCurrency(event.target.value)}
    className="min-h-11 max-w-full rounded border border-current bg-transparent px-2 text-xs font-semibold xl:min-h-7 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2">
    {currencies.map(currency => {
      const available = currency === 'TWD' || preview.eligible.some(rate => rate.currency === currency);
      return <option key={currency} value={currency} disabled={!available} className="bg-white text-[#1f2937]">{currency}{!available ? ` (${t('目前不可用')})` : ''}</option>;
    })}
  </select>;
}

export function PublicCurrencyNotice({ preview }) {
  const { t } = useSiteLocale();
  return <div role="status" className="mt-3 text-center text-xs leading-relaxed text-[#475569]">
    <p className="font-semibold">{t('外幣僅供參考／台幣收款')}</p>
    {preview.selected ? <p>{t('資料來源')} {preview.selected.source}</p>
      : !preview.eligible.length && <p>{t('目前沒有可用的外幣參考匯率，顯示台幣價目。')}</p>}
  </div>;
}
