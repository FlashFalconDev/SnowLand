const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const React = require('react')
const { createRoot } = require('react-dom/client')
const { JSDOM } = require('jsdom')
const ts = require('typescript')

const { window } = new JSDOM('<div id="editor"></div>', { url: 'https://example.test/snowland/console/cms/courses' })
global.window = window
global.document = window.document
global.IS_REACT_ACT_ENVIRONMENT = true
const project = path.resolve(__dirname, '../..')

function load(file, resolve, expose = '') {
  const source = fs.readFileSync(path.join(project, 'snowland-frontend/src', file), 'utf8') + expose
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX,
  } })
  const context = { exports: {}, URL, window, document, NodeFilter: window.NodeFilter, require: resolve }
  vm.runInNewContext(outputText, context, { filename: file })
  return context.exports
}

const guideBlocks = load('utils/guideArticleBlocks.ts')
const articleHtml = load('utils/guideArticleHtml.js', () => guideBlocks)
const { prepareGuideArticleHtml } = articleHtml
const fixtures = JSON.parse(fs.readFileSync(path.join(project, 'snowland/Client/fixtures/site_content_defaults.json'), 'utf8'))
const resorts = fixtures.filter(row => row.location_key === 'course.resort-pages')

function parse(html) {
  const template = document.createElement('template')
  template.innerHTML = html
  return template.content
}

function visibleCopy(html) {
  const fragment = parse(html)
  fragment.querySelectorAll('iframe,script,style,noscript,template').forEach(node => node.remove())
  return fragment.textContent.replace(/\s+/g, ' ').trim()
}

test('all 56 default resort tabs keep their visible copy through public and admin display', () => {
  const tabs = resorts.flatMap(row => (row.metadata?.resort?.tabs || [])
    .filter(tab => typeof tab.html === 'string' && tab.html.trim())
    .map(tab => ({ ...tab, resort: row.external_id })))
  assert.equal(tabs.length, 56)
  const losses = []
  for (const tab of tabs) {
    const expected = visibleCopy(tab.html)
    for (const sandboxVideo of [false, true]) {
      const actual = visibleCopy(prepareGuideArticleHtml(tab.html, { legacyToc: true, sandboxVideo }).html)
      if (expected !== actual) losses.push(`${tab.resort}/${tab.slug} (${sandboxVideo ? 'admin' : 'public'})`)
    }
  }
  assert.deepEqual(losses, [], 'Only identify affected tabs; never print fixture copy')
})

test('new content tags retain copy while event attributes and nested scripts are removed', () => {
  const attributes = 'onclick="" ontoggle="" style="background-image:url(/example.png)"'
  const example = (tag, content = '') => `<${tag} id="qa-${tag}" ${attributes}>${content || 'Sample text'}<script type="text/plain">QA inert marker</script></${tag}>`
  const singleTags = ['section', 'article', 'small', 'del', 's', 'sub', 'sup', 'mark']
  const html = singleTags.map(tag => example(tag)).join('')
    + example('dl', example('dt') + example('dd'))
    + example('details', example('summary') + '<p>QA explanation</p>')
    + example('picture', `<source id="qa-source" ${attributes} srcset="/sample.webp 1x, /sample-large.webp 2x" media="(min-width: 800px)" type="image/webp"><img src="/sample.jpg" alt="Sample image">`)
    + '<source id="qa-outside" srcset="/outside.webp"><picture><source id="qa-unsafe-url" src="data:text/plain,example" srcset="/valid.webp 1x, data:text/plain,example 2x"><img src="/sample.jpg"></picture>'
  const root = parse(prepareGuideArticleHtml(html).html)
  for (const tag of [...singleTags, 'dl', 'dt', 'dd', 'details', 'summary', 'picture', 'source']) {
    assert.equal(root.querySelector(`#qa-${tag}`)?.localName, tag)
  }
  for (const tag of [...singleTags, 'dt', 'dd', 'summary']) {
    assert.equal(root.querySelector(`#qa-${tag}`).textContent, 'Sample text')
  }
  assert.equal(root.querySelector('script, [onclick], [ontoggle], [style], #qa-outside'), null)
  const responsiveImage = root.querySelector('#qa-picture source')
  assert.equal(responsiveImage.getAttribute('srcset'), '/sample.webp 1x, /sample-large.webp 2x')
  assert.equal(responsiveImage.hasAttribute('media') || responsiveImage.hasAttribute('type'), false)
  assert.equal(root.querySelector('#qa-picture img').getAttribute('src'), '/sample.jpg')
  const unsafeSource = root.querySelector('#qa-unsafe-url')
  assert.equal(unsafeSource.hasAttribute('src') || unsafeSource.hasAttribute('srcset'), false)
})

test('editing and submitting the default Teine slope tab retains the original visible copy', async () => {
  const { ContentDrawer } = load('admin/pages/cms/SiteContentPage.tsx', name => {
    if (name === 'react' || name === 'react/jsx-runtime' || name === 'lucide-react') return require(name)
    if (name === '@tanstack/react-query') return { useQuery: () => ({}) }
    if (name.includes('guideArticleBlocks')) return guideBlocks
    if (name.includes('guideArticleHtml')) return articleHtml
    if (name.includes('useSiteContent')) return { GUIDE_CATEGORIES: [], guideArticleMode: () => 'internal' }
    if (name.includes('utils/tenant')) return { currentClientCode: () => 'snowland' }
    return {}
  }, '\nexport { ContentDrawer }')
  const teine = resorts.find(row => row.external_id === 'teine')
  const tab = teine.metadata.resort.tabs.find(tab => tab.slug === 'ski-slope')
  const expected = visibleCopy(tab.html)
  assert.ok(expected.length > 1200)
  const item = {
    ...teine, id: 261,
    metadata: { ...teine.metadata, resort: { ...teine.metadata.resort, tabs: [tab] } },
  }
  const host = document.getElementById('editor')
  const root = createRoot(host)
  const location = { key: 'course.resort-pages', label: 'Resort introduction', type: 'page' }
  const submitted = []
  try {
    await React.act(async () => root.render(React.createElement(ContentDrawer, {
      group: 'courses', groups: [{ id: 'courses', locations: [location] }],
      item, galleryItems: [], resortOptions: [{ value: 'teine', label: 'Teine' }],
      onSubmit: form => submitted.push(form), isSaving: false,
    })))
    const editor = host.querySelector('[contenteditable][role="textbox"]')
    assert.ok(editor)
    assert.ok(visibleCopy(editor.innerHTML) === expected, 'The editor must show all original slope text')
    await React.act(async () => {
      editor.prepend(document.createTextNode('驗'))
      editor.dispatchEvent(new window.InputEvent('input', { bubbles: true, inputType: 'insertText', data: '驗' }))
    })
    await React.act(async () => host.querySelector('form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true })))
    assert.equal(submitted.length, 1)
    const saved = visibleCopy(submitted[0].metadata.resort.tabs[0].html)
    assert.ok(saved.startsWith('驗') && saved.slice(1).trim() === expected, 'The outgoing form must keep the original slope text and the edit')
  } finally {
    await React.act(async () => root.unmount())
  }
})
