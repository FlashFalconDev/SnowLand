const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const source = fs.readFileSync(path.resolve(__dirname, '../src/data/site/newYearOffer.js'));
const load = import('data:text/javascript;base64,' + source.toString('base64'));
const item = {
  external_id: 'newyear-2027',
  status: 'active',
  title: 'Synthetic offer',
  summary: 'Synthetic summary',
  metadata: {
    newYearOffer: {
      code: 'QA-WINTER',
      closesAt: '2032-03-01T00:00:00+08:00',
      lessonPeriods: [{ start: '2032-02-29', end: '2032-03-01' }],
    },
  },
};

const read = async items => (await load).readNewYearOffer(items);
const withSettings = settings => ({ ...item, metadata: { newYearOffer: { ...item.metadata.newYearOffer, ...settings } } });

test('reads only a unique published, configured campaign', async () => {
  assert.equal(await read([]), null);
  assert.equal(await read([{ ...item, status: 'draft' }]), null);
  assert.equal(await read([{ ...item, metadata: {} }]), null);
  assert.equal(await read([item, item]), null);
  const result = await read([item]);
  assert.equal(result.code, 'QA-WINTER');
  assert.equal(result.lessonPeriods[0].start, '2032-02-29');
});

test('rejects impossible dates, reversed ranges, and deadlines without a timezone', async () => {
  for (const invalid of [
    { closesAt: '2032-03-01T00:00:00' },
    { lessonPeriods: [{ start: '2032-02-30', end: '2032-03-02' }] },
    { lessonPeriods: [{ start: '2032-03-10', end: '2032-02-29' }] },
    { lessonPeriods: [{ start: '2031-01-01', end: '2032-03-10' }] },
  ]) assert.equal(await read([withSettings(invalid)]), null);
});

test('respects the earlier publication end and accepts archive display without a booking action', async () => {
  const end = '2032-02-25T09:00:00+08:00';
  const result = await read([{ ...item, status: 'ended', end_at: end }]);
  assert.equal(result.ended, true);
  assert.equal(result.deadline, Date.parse(end));
});

test('rejects unsafe image schemes and provides interface labels for three languages', async () => {
  assert.equal((await read([withSettings({ heroImage: '//example.test/img' })])).heroImage, '');
  assert.equal((await read([withSettings({ heroImage: '/qa/hero.webp' })])).heroImage, '/qa/hero.webp');
  const { getNewYearOfferCopy } = await load;
  for (const lang of ['zh-Hant', 'en', 'ja']) assert.equal(getNewYearOfferCopy(lang).lang, lang);
});
