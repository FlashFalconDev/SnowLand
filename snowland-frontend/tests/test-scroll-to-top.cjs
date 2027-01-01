const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const file = path.join(__dirname, '../src/components/site/ScrollToTop.jsx')
const { outputText } = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
})
const events = []
const current = { pathname: '/guides/articles/501', hash: '' }
const previousPath = { current: null }
const context = {
  exports: {},
  require(name) {
    if (name === 'react') return { useEffect: effect => effect(), useRef: () => previousPath }
    if (name === 'react-router-dom') return { useLocation: () => current }
    throw new Error('Unexpected dependency ' + name)
  },
  document: {
    getElementById(id) { events.push(['lookup', id]); return { scrollIntoView: () => events.push(['anchor']) } },
  },
  window: { scrollTo: (x, y) => events.push(['scroll', x, y]) },
  requestAnimationFrame: callback => callback(),
}
vm.runInNewContext(outputText, context, { filename: file })

for (const hash of ['#100%', '#%E0%A4%A']) {
  current.hash = hash
  assert.doesNotThrow(() => context.exports.default(), hash)
  assert.deepEqual(events.splice(0), [['scroll', 0, 0]], 'An invalid fragment falls back to ordinary navigation')
}
current.hash = '#' + encodeURIComponent('雪場')
context.exports.default()
assert.deepEqual(events, [['lookup', '雪場'], ['anchor']])
console.log('PASS malformed URL fragments fall back to normal scrolling; valid fragments still jump')
