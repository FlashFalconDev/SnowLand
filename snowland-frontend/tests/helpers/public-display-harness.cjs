const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

module.exports = function loadPublicDisplay(name, react, language) {
  const root = path.resolve(__dirname, '../../src');
  const load = file => {
    const scope = { exports: {}, require(key) {
      if (key === 'react') return react;
      if (key.includes('SiteLocale')) return require('./site-locale-harness.cjs')(react, language);
      if (key.includes('settlementPreview')) return load('utils/settlementPreview.ts');
      if (key.includes('/api/resortWeather')) return load('api/resortWeather.js');
      throw Error(key);
    } };
    vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(root, file), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, esModuleInterop: true, target: ts.ScriptTarget.ES2020 },
    }).outputText, scope);
    return scope.exports;
  };
  return load(name === 'resortWeather' ? 'api/resortWeather.js' : `components/site/${name}.jsx`);
};
