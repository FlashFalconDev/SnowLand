const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const ts = require('typescript')
const { createRoot } = require('react-dom/client')
const { JSDOM } = require('jsdom')
const { act } = React

const dom = new JSDOM('<div id="app"></div>')
global.window = dom.window
global.document = dom.window.document
global.IS_REACT_ACT_ENVIRONMENT = true

let row
let reducedMotion = false
const frames = new Map()
let frameId = 0
window.requestAnimationFrame = callback => {
  frames.set(++frameId, callback)
  return frameId
}
window.cancelAnimationFrame = id => frames.delete(id)
const motionPreference = new window.EventTarget()
Object.defineProperty(motionPreference, 'matches', { get: () => reducedMotion })
window.matchMedia = () => motionPreference

const source = fs.readFileSync(path.resolve(__dirname, '../src/pages/site/CoachPage.jsx'), 'utf8')
const context = vm.createContext({
  exports: {}, window, document,
  require: name => {
    if (name === 'react') return React
    if (name.includes('contexts/SiteLocale')||name.includes('utils/siteLocale')) return require('./helpers/site-locale-harness.cjs')(React)
    if (name === 'react-router-dom') return { useParams: () => ({ slug: 'qa' }), Link: () => null }
    if (name === '../../api/websiteCoaches') return {
      fetchWebsiteCoaches: async () => [row],
      websiteCoachDetail: value => value,
    }
    if (name.startsWith('../../components/')) return () => null
    throw new Error(name)
  },
})
vm.runInContext(ts.transpileModule(source, {
  compilerOptions: { jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, esModuleInterop: true },
}).outputText, context)

async function flushFrames() {
  await act(async () => {
    const callbacks = [...frames.values()]
    frames.clear()
    callbacks.forEach(callback => callback())
  })
}

async function verify({ count, width, step, cardWidth, ancestorOffset }) {
  row = {
    slug: 'qa', name: 'Synthetic QA', sections: [], reviews: [],
    videos: Array.from({ length: count }, (_, index) => ({
      title: 'Placeholder ' + index, src: 'https://www.youtube.com/shorts/QA_A_' + String(index).padStart(6, '0'),
    })),
  }
  const root = createRoot(document.querySelector('#app'))
  try {
    await act(async () => root.render(React.createElement(context.exports.default)))
    const slides = [...document.querySelectorAll('[data-cash-video-slide]')]
    const scroller = slides[0].parentElement
    const prev = document.querySelector('button[aria-label="上一部影片"]')
    const next = document.querySelector('button[aria-label="下一部影片"]')
    const calls = []
    const max = Math.max(0, step * (count - 1) + cardWidth - width)
    Object.defineProperties(scroller, {
      clientWidth: { value: width },
      scrollWidth: { value: width + max },
    })
    scroller.getBoundingClientRect = () => ({ left: ancestorOffset })
    slides.forEach((slide, index) => {
      Object.defineProperties(slide, {
        offsetLeft: { value: ancestorOffset + step * index },
        offsetWidth: { value: cardWidth },
      })
      slide.getBoundingClientRect = () => ({ left: ancestorOffset + step * index - scroller.scrollLeft })
    })
    const move = left => {
      const clamped = Math.max(0, Math.min(max, left))
      if (scroller.scrollLeft === clamped) return
      scroller.scrollLeft = clamped
      scroller.dispatchEvent(new window.Event('scroll'))
    }
    let deferSmooth = false
    scroller.scrollTo = options => {
      calls.push(options)
      if (!deferSmooth || options.behavior !== 'smooth') move(options.left)
    }
    const click = async button => {
      await act(async () => button.click())
      await flushFrames()
    }

    // Mimic a native swipe or keyboard scroll to the end, including a non-zero
    // offset parent and a final partial snap interval.
    await act(async () => move(max))
    await flushFrames()
    if (max === 0) {
      assert.equal(prev.disabled, true)
      assert.equal(next.disabled, true)
      return
    }
    assert.equal(prev.disabled, false)
    await click(prev)
    assert.ok(scroller.scrollLeft < max, 'previous from the maximum must move toward the beginning')
    assert.equal(next.disabled, false)
    for (let i = 0; i < count && !prev.disabled; i++) await click(prev)
    assert.equal(scroller.scrollLeft, 0)
    assert.equal(prev.disabled, true)
    assert.equal(next.disabled, false)
    const startCalls = calls.length
    await click(prev)
    assert.equal(calls.length, startCalls)

    // A smooth scroll can still be near the start when several clicks arrive.
    // Each command must advance from the previous target, including reversals.
    if (count === 9) {
      deferSmooth = true
      const snapPoints = [...new Set(slides.map((_, index) => Math.min(max, step * index)))]
      const targets = []
      for (let i = 0; i < 6; i++) {
        if (!next.disabled) {
          await click(next)
          targets.push(calls.at(-1).left)
        }
        if (i === 0) await act(async () => move(5))
      }
      assert.deepEqual(targets, snapPoints.slice(1, 7), 'rapid next advances one reachable snap per effective click')
      assert.equal(prev.disabled, false)
      if (targets.at(-1) === max) assert.equal(next.disabled, true)
      await click(prev)
      assert.equal(calls.at(-1).left, snapPoints[snapPoints.indexOf(targets.at(-1)) - 1], 'reverse starts from last commanded target')

      // Native input interrupts a pending command and uses the actual position.
      await act(async () => {
        scroller.dispatchEvent(new window.Event('wheel'))
        move(step)
      })
      await flushFrames()
      await click(next)
      assert.equal(calls.at(-1).left, step * 2)

      // A preference change must also forget the in-flight smooth target.
      reducedMotion = true
      await act(async () => motionPreference.dispatchEvent(new window.Event('change')))
      await flushFrames()
      await click(prev)
      assert.equal(calls.at(-1).left, 0)
      assert.equal(calls.at(-1).behavior, 'auto')
      deferSmooth = false
    }

    reducedMotion = true
    for (let i = 0; i < count && !next.disabled; i++) {
      const before = scroller.scrollLeft
      await click(next)
      assert.ok(scroller.scrollLeft > before)
      assert.equal(calls.at(-1).behavior, 'auto')
    }
    assert.equal(scroller.scrollLeft, max)
    assert.equal(next.disabled, true)
    assert.equal(prev.disabled, false)
    const endCalls = calls.length
    await click(next)
    assert.equal(calls.length, endCalls)
    for (let i = 0; i < count && !prev.disabled; i++) {
      const before = scroller.scrollLeft
      await click(prev)
      assert.ok(scroller.scrollLeft < before)
    }
    assert.equal(scroller.scrollLeft, 0)
    assert.equal(prev.disabled, true)
  } finally {
    reducedMotion = false
    await act(async () => root.unmount())
    frames.clear()
  }
}

async function main() {
  for (const count of [9, 5, 1]) {
    await verify({ count, width: 1072, step: 266, cardWidth: 250, ancestorOffset: 104 })
    await verify({ count, width: 342, step: 179, cardWidth: 163, ancestorOffset: 24 })
  }
  console.log('PASS coach video arrows: directional scroll targets, endpoints, reduced motion and non-overflow')
}
main().catch(error => { console.error(error); process.exitCode = 1 }).finally(() => window.close())
