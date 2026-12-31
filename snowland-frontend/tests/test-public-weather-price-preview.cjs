const assert = require('node:assert/strict');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const load = require('./helpers/public-display-harness.cjs');
const now = Date.now();
const dates = { updatedAt: new Date(now - 60000).toISOString(), expiresAt: new Date(now + 600000).toISOString() };
const weather = { ...dates, status: 'ready', resortSlug: 'kamui', kind: 'point-forecast', publicUseApproved: true,
  forecastAt: new Date(now + 300000).toISOString(), source: 'Synthetic QA only', temperatureC: -8, windMps: 4, precipitationMm: 1, precipitationHours: 1 };
for (const language of ['zh-Hant', 'en', 'ja']) {
  const { weatherState, default: Weather } = load('ResortWeather', React, language);
  for (const [data, state] of [[undefined, 'missing'], [weather, 'ready'], [{ ...weather, status: 'loading' }, 'loading'],
    [{ ...weather, status: 'failed' }, 'failed'], [{ ...weather, expiresAt: new Date(now - 1).toISOString() }, 'expired'],
    [{ ...weather, source: '' }, 'missing'], [{ ...weather, resortSlug: 'sapporo-kokusai' }, 'missing'],
    [{ ...weather, publicUseApproved: false }, 'missing'], [{ ...weather, precipitationHours: 0 }, 'missing'],
    [{ ...weather, temperatureC: NaN }, 'missing']]) {
    assert.equal(weatherState('kamui', data, now), state);
    const html = renderToStaticMarkup(React.createElement(Weather, { resortSlug: 'kamui', weather: data }));
    if (state === 'missing') {
      assert.equal(html, '');
      continue;
    }
    assert.equal(html.includes('-8 °C'), state === 'ready');
    assert.equal(html.includes('Synthetic QA only'), state === 'ready');
    assert.ok(html.includes('role="status"') && !html.includes('<iframe'));
    assert.equal(html.includes('aria-busy="true"'), state === 'loading');
  }
}

const pricing = { currency: 'NT$', season_label: '26-27 SEASON', columns: ['full', 'half'], column_labels: { full: '全天5hrs', half: '半天3hrs' },
  plans: { regular: { period: '2026/12/16 ~ 2027/03/03', rows: [{ label: '1人', full: 19200, half: 14400 }] } } };
let selected = 'TWD';
const { priceScope, eligiblePublicRates, usePublicPricePreview } = load('PublicPricePreview', { ...React, useState: () => [selected, value => { selected = value; }] }, 'zh-Hant');
const scope = priceScope('tomamu', pricing, 'regular');
const base = { ...dates, scope, status: 'active', publicUseApproved: true, source: 'Synthetic QA only' };
const rates = [['JPY', '4.5'], ['USD', '0.031235'], ['HKD', '0.245678'], ['CNY', '0.215678']].map(([currency, rate]) => ({ ...base, currency, rate }));
assert.equal(eligiblePublicRates(scope, rates, now).length, 4);
const preview = () => usePublicPricePreview('tomamu', pricing, 'regular', rates);
assert.equal(preview().formatPrice(19200), 'NT$19,200');
for (const [currency, text] of [['JPY', 'JPY 86,400'], ['USD', 'USD 599.71'], ['HKD', 'HKD 4,717.02'], ['CNY', 'CNY 4,141.02']]) {
  preview().setCurrency(currency);
  assert.equal(preview().formatPrice(19200), text);
}
const rate = rates[0];
for (const data of [undefined, [], [{ ...rate, status: 'withdrawn' }], [{ ...rate, publicUseApproved: false }],
  [{ ...rate, expiresAt: new Date(now - 1).toISOString() }], [{ ...rate, rate: '-4.5' }], [{ ...rate, rate: '0' }],
  [{ ...rate, scope: { ...scope, resortSlug: 'kamui' } }], [{ ...rate, scope: { ...scope, priceTab: 'discount' } }],
  [{ ...rate, scope: { ...scope, season: '25-26 SEASON' } }], [{ ...rate, scope: { ...scope, period: 'wrong' } }],
  [{ ...rate, scope: { ...scope, rows: [['1人', 19201, 14400]] } }], [rate, rate], [{ ...rate, currency: 'SGD' }]]) {
  assert.equal(eligiblePublicRates(scope, data, now).length, 0);
  selected = 'JPY';
  assert.equal(usePublicPricePreview('tomamu', pricing, 'regular', data).formatPrice(19200), 'NT$19,200');
}
assert.equal(eligiblePublicRates(scope, [rate, { ...rates[1], status: 'withdrawn' }], now).length, 1);
console.log('PASS public weather state/locales and scoped reference currency, synthetic only');
