const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

async function articleImageUploadUsesSixtySecondTimeout() {
  const postCalls = []
  const axios = {
    async post(...args) {
      postCalls.push(args)
      return { data: { url: '/qa/article.png' } }
    },
  }
  const context = {
    exports: {}, FormData,
    require(specifier) {
      assert.equal(specifier, './axios')
      return { default: axios }
    },
  }
  const api = fs.readFileSync(path.join(__dirname, '../src/admin/api/siteContent.ts'), 'utf8')
  vm.runInNewContext(ts.transpileModule(api, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText, context)
  const image = new Blob(['local test fixture'], { type: 'image/png' })
  const progress = []
  const url = await context.exports.uploadArticleImage(image, value => progress.push(value))
  assert.equal(url, '/qa/article.png')
  assert.equal(postCalls.length, 1)
  const [route, form, options] = postCalls[0]
  assert.equal(route, '/site-content/upload-article-image/')
  assert.equal(options.timeout, 60_000)
  assert.equal(form.get('image').type, image.type)
  options.onUploadProgress({ loaded: 30, total: 60 })
  options.onUploadProgress({ loaded: 60, total: 60 })
  assert.deepEqual(progress, [50, 99])
}

articleImageUploadUsesSixtySecondTimeout().then(() => console.log('PASS articleImageUploadUsesSixtySecondTimeout')).catch(error => {
  console.error(error)
  process.exitCode = 1
})
