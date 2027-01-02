const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const { JSDOM } = require('jsdom');
const ts = require('typescript');

const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'src/data/site/newYearOffer.js'));
const offerModule = import('data:text/javascript;base64,' + source.toString('base64'));
const pageCode = ts.transpileModule(fs.readFileSync(
  path.join(root, 'src/pages/site/NewYearOfferPage.jsx'), 'utf8',
), { compilerOptions: {
  jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, esModuleInterop: true,
} }).outputText;

async function renderOffer(at, locale = 'zh-Hant', clientInfo = {}) {
  const offer = await offerModule;
  class TestDate extends Date {
    static now() { return at; }
  }
  const scope = {
    Date: TestDate,
    exports: {},
    require(name) {
      if (name === 'react' || name === 'lucide-react') return require(name);
      if (name.endsWith('/newYearOffer')) return offer;
      if (name.endsWith('/SiteLocale')) return { useSiteLocale: () => ({ locale }) };
      if (name.endsWith('/useClient')) return { useClientInfo: () => ({ clientInfo }) };
      if (name.endsWith('/useSiteContent')) {
        return {
          useSiteContent(key) {
            assert.match(key, /^course\.resorts$|^course\.resort-pages$/);
            return { items: [] };
          },
        };
      }
      if (name.endsWith('/SiteLink')) {
        return ({ to, children, ...props }) => React.createElement('a', { ...props, href: to }, children);
      }
      if (/\/(HokkaidoMap|SiteHeader|SiteFooter)$/.test(name)) return () => null;
      throw new Error(name);
    },
  };
  vm.runInNewContext(pageCode, scope);
  const html = renderToStaticMarkup(React.createElement(scope.exports.default));
  return new JSDOM(html).window.document;
}

test('shows the published offer without campaign data and ships its fallback images', async () => {
  const { newYearOffer } = await offerModule;
  const page = await renderOffer(Date.parse(newYearOffer.closesAt) - 1);
  assert.equal(page.querySelector('strong').textContent, newYearOffer.code);
  assert.ok(page.querySelector('a[href="/booking"]'));
  assert.equal(page.querySelectorAll('#lesson-dates ul li').length, newYearOffer.lessonPeriods.length);
  for (const image of [newYearOffer.heroImage, newYearOffer.mapImage]) {
    assert.ok(page.querySelector(`img[src="${image}"]`));
    assert.ok(fs.statSync(path.join(root, 'public', image)).size > 0);
  }
});

test('removes booking links and disables copying upon reaching the deadline', async () => {
  const { newYearOffer, getNewYearOfferCopy } = await offerModule;
  for (const locale of ['zh-Hant', 'en', 'ja']) {
    const page = await renderOffer(Date.parse(newYearOffer.closesAt), locale);
    const copy = getNewYearOfferCopy(locale);
    assert.equal(page.querySelector('main').lang, copy.lang);
    const statuses = Array.from(page.querySelectorAll('[role="status"]'), node => node.textContent);
    assert.ok(statuses.includes(copy.ended));
    assert.equal(page.querySelector('a[href="/booking"]'), null);
    assert.ok(page.querySelector('button[disabled]'));
  }
});


test('states the per-payment rule only when enabled by the school', async () => {
  const { newYearOffer, getNewYearOfferCopy } = await offerModule;
  const now = Date.parse(newYearOffer.closesAt) - 1;
  const copy = getNewYearOfferCopy('zh-Hant');
  for (const [clientInfo, expected] of [
    [{ hny_order_lesson_dates: true }, copy.orderLessonTerms],
    [{ hny_order_lesson_dates: false }, copy.lessonTerms],
    [{}, copy.lessonTerms],
    [null, copy.lessonTermsUnavailable],
  ]) {
    const page = await renderOffer(now, 'zh-Hant', clientInfo);
    assert.equal(page.querySelector('#lesson-dates p').textContent, expected);
    assert.equal(page.querySelectorAll('#lesson-dates ul li').length, 2);
  }
});
