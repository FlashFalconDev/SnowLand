const assert = require('node:assert/strict');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const load = require('./helpers/public-display-harness.cjs');
const { names: jmaNames } = require('./fixtures/jma-telops-ja.json');
const now = Date.now();
const dates = { updatedAt: new Date(now - 60000).toISOString(), expiresAt: new Date(now + 600000).toISOString() };
const jstTime = value => new Date(value + 9 * 3600000).toISOString().slice(0, 19) + '+09:00';
const weather = {
  kind: 'jma-regional-forecast-v1', resortSlug: 'kamui', officeCode: '012000', areaCode: '012010',
  areaName: '上川地方', publishingOffice: '旭川地方気象台',
  sourceUrl: 'https://www.jma.go.jp/bosai/forecast/#area_type=offices&area_code=012000',
  issuedAt: jstTime(now - 60000), expiresAt: jstTime(now + 600000),
  days: [
    { forecastDate: jstTime(now).slice(0, 10), weatherCode: '205', weatherJa: 'くもり 時々 雪' },
    { forecastDate: jstTime(now + 86400000).slice(0, 10), weatherCode: '999', weatherJa: '日本語の原文' },
  ],
};
const { visibleForecast, nextForecastChange, weatherLabels } = load('resortWeather', React, 'zh-Hant');
const { translateSiteText } = require('./helpers/site-locale-harness.cjs')(React);
assert.equal(Object.keys(jmaNames).length, 118);
assert.deepEqual(Object.keys(weatherLabels).sort(), Object.keys(jmaNames).sort());
assert.equal(new Set(Object.values(weatherLabels)).size, 118);
for (const [code, label] of Object.entries(weatherLabels)) {
  assert.ok(/\p{Script=Han}/u.test(label), `${code} ${jmaNames[code]}: expected a Chinese label`);
  assert.notEqual(translateSiteText('en', label), label, `${code}: expected an English label`);
}
for (const [code, label] of Object.entries({
  106: '晴短暫有雨或雪', 160: '晴短暫有雪或雨', 212: '陰後短暫有雨', 213: '陰後有時有雨',
  304: '雨或雪', 329: '雨短暫有雨夾雪', 340: '雪或雨', 350: '雨伴雷', 406: '強風伴雪', 407: '暴風雪',
  426: '雪後有雨夾雪', 427: '雪短暫有雨夾雪', 450: '雪伴雷',
})) {
  assert.equal(weatherLabels[code], label, `${code} ${jmaNames[code]}`);
}
assert.equal(visibleForecast('kamui', weather, now).days.length, 2);
const exactNow = Math.floor(now / 1000) * 1000;
const early = { ...weather, issuedAt: jstTime(exactNow + 30 * 60000), expiresAt: jstTime(exactNow + 3600000) };
assert.ok(visibleForecast('kamui', early, exactNow));
assert.equal(visibleForecast('kamui', early, exactNow - 1), null);
const tokachi = { ...weather, resortSlug: 'sahoro', officeCode: '014100', areaCode: '014030',
  areaName: '十勝地方', publishingOffice: '釧路地方気象台',
  sourceUrl: 'https://www.jma.go.jp/bosai/forecast/#area_type=offices&area_code=014030' };
assert.ok(visibleForecast('sahoro', tokachi, now));
assert.equal(visibleForecast('sahoro', { ...tokachi, sourceUrl: tokachi.sourceUrl.replace('014030', '014100') }, now), null);
assert.equal(visibleForecast('kamui', { ...weather, sourceUrl: weather.sourceUrl + '&extra=1' }, now), null);
assert.equal(visibleForecast('kamui', { ...weather, sourceUrl: 'https://www.jma.go.jp/bosai/forecast/data/forecast/012000.json' }, now), null);
const midnight = Date.parse(jstTime(now + 86400000).slice(0, 10) + 'T00:00:00+09:00');
const crossing = { ...weather, issuedAt: jstTime(midnight - 60000), expiresAt: jstTime(midnight + 60000) };
assert.equal(nextForecastChange(crossing, midnight - 500), midnight);
assert.equal(visibleForecast('kamui', crossing, midnight).days[0].weatherJa, '日本語の原文');
for (const language of ['zh-Hant', 'en', 'ja']) {
  const render = data => {
    const { default: Weather } = load('ResortWeather', { ...React, useState: () => [data] }, language);
    return renderToStaticMarkup(React.createElement(Weather, { resortSlug: 'kamui' }));
  };
  for (const data of [null, {}, { ...weather, expiresAt: jstTime(now - 2000) },
    { ...weather, sourceUrl: 'https://example.test/' }, { ...weather, resortSlug: 'sapporo-kokusai' },
    { ...weather, areaCode: '016010' }, { ...weather, days: [] }]) {
    assert.equal(render(data), '');
  }
  const html = render(weather);
  assert.match(html, /上川地方/u);
  assert.match(html, /くもり 時々 雪/u);
  assert.match(html, /日本語の原文/u);
  assert.ok(html.includes(weather.sourceUrl.replace('&', '&amp;')));
  assert.ok(html.includes('SnowLand'));
  assert.ok(!html.includes('°C') && !html.includes('999') && !html.includes('<iframe'));
  if (language === 'zh-Hant') assert.match(html, /陰時有雪/u);
  if (language === 'en') assert.match(html, /Cloudy with occasional snow/);
  if (language === 'ja') {
    assert.match(html, /SnowLandによる抜粋/u);
    assert.match(html, /気象庁が発表する地域全体の予報/u);
    assert.doesNotMatch(html, /中国語訳|陰時有雪/u);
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
