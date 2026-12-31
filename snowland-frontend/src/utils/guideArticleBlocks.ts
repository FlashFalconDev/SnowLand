export type GuideRun = { text: string; bold?: true; href?: string }
export type GuideList = { ordered: boolean; entries: GuideListEntry[] }
export type GuideListEntry = { runs: GuideRun[]; lists?: GuideList[] }

export type GuideBlock = { id: string } & (
  | { type: 'paragraph' | 'highlight'; runs: GuideRun[] }
  | { type: 'heading'; level: number; runs: GuideRun[] }
  | { type: 'image'; src: string; alt: string; caption: string }
  | ({ type: 'list' } & GuideList)
  | { type: 'table'; rows: GuideRun[][][] }
)

export const GUIDE_LINK_HINT = '請使用 http://、https://、站內路徑、#段落或 mailto: 電郵地址。'
export const GUIDE_TABLE_ROWS = 100
export const GUIDE_TABLE_COLUMNS = 25

let blockSequence = 0
export function makeGuideBlock(type: GuideBlock['type']): GuideBlock {
  const id = `guide-${Date.now().toString(36)}-${++blockSequence}`
  switch (type) {
    case 'image': return { type, id, src: '', alt: '', caption: '' }
    case 'heading': return { type, id, level: 2, runs: [] }
    case 'list': return { type, id, ordered: false, entries: [{ runs: [] }] }
    case 'table': return { type, id, rows: [[[], []], [[], []]] }
    default: return { type, id, runs: [] }
  }
}

export function safeGuideUrl(value: string, link = false): boolean {
  if (!value || value.length > 2000 || /[\u0000-\u001f\\]/.test(value)) return false
  if (value.startsWith('/')) return !value.startsWith('//')
  if (link && value.startsWith('#')) return true
  const absolute = /^https?:\/\/([^/?#]+)/i.exec(value)
  if (absolute) {
    try { return Boolean(new URL(value).hostname) } catch { return false }
  }
  return link && /^mailto:[^?#]*@/i.test(value)
}

const plainRuns = (value: unknown): GuideRun[] => typeof value === 'string' && value ? [{ text: value }] : []
export const guideRunsText = (runs: GuideRun[]) => runs.map(run => run.text).join('')

export function firstGuideImage(blocks: GuideBlock[]): string {
  const image = blocks.find(block => block.type === 'image' && block.src)
  return image?.type === 'image' ? image.src : ''
}

export function storedGuideBlocks(metadata: Record<string, unknown> | undefined): GuideBlock[] | undefined {
  return Array.isArray(metadata?.guide_blocks) ? metadata.guide_blocks : undefined
}

// Read either generation. Conversion is persisted only after an explicit body edit.
export function readGuideBlocks(metadata: Record<string, unknown>, body = ''): GuideBlock[] {
  const stored = storedGuideBlocks(metadata)
  if (stored) return stored
  // Imported HTML was rendered on its own. Old CMS fields may contain unused copy of its cover or body.
  if (metadata.article && typeof metadata.article === 'object') return []
  if (!Array.isArray(metadata.blocks)) return body ? [{ type: 'paragraph', id: 'legacy-body', runs: plainRuns(body) }] : []
  return metadata.blocks.flatMap((block, index): GuideBlock[] => {
    if (!block || typeof block !== 'object') return []
    const id = `legacy-${index}`
    if (block.type === 'paragraph') return [{ id, type: 'paragraph', runs: plainRuns(block.text) }]
    if (block.type === 'heading') return [{ id, type: 'heading', level: block.level === 3 ? 3 : 2, runs: plainRuns(block.text) }]
    if (block.type === 'image') {
      const alt = typeof block.alt === 'string' ? block.alt : ''
      return [{ id, type: 'image', src: typeof block.src === 'string' ? block.src : '', alt, caption: alt }]
    }
    if (block.type === 'list' && Array.isArray(block.items)) {
      return [{ id, type: 'list', ordered: Boolean(block.ordered), entries: block.items.length ? block.items.map((item: unknown) => ({ runs: plainRuns(item) })) : [{ runs: [] }] }]
    }
    return []
  })
}

function listText(list: GuideList): string {
  return list.entries.map(entry => [guideRunsText(entry.runs), ...(entry.lists || []).map(listText)].join('\n')).join('\n')
}

export function guideBlocksText(blocks: GuideBlock[]): string {
  return blocks.map(block => {
    if (block.type === 'image') return ''
    if (block.type === 'list') return listText(block)
    if (block.type === 'table') return block.rows.map(row => row.map(guideRunsText).join('\t')).join('\n')
    return guideRunsText(block.runs)
  }).filter(Boolean).join('\n\n')
}

const ignoredTags = new Set(['SCRIPT', 'STYLE', 'IFRAME', 'OBJECT', 'EMBED', 'SVG', 'MATH', 'FORM', 'BUTTON', 'INPUT', 'TEMPLATE', 'NOSCRIPT'])
type ParseState = { unsafeLinks: boolean }

export function readGuideRuns(nodes: Iterable<Node>, state: ParseState = { unsafeLinks: false }, clipboard = false): GuideRun[] {
  const runs: GuideRun[] = []
  const append = (text: string, bold?: true, href?: string) => {
    if (!text) return
    const previous = runs[runs.length - 1]
    if (previous && previous.bold === bold && previous.href === href) previous.text += text
    else runs.push({ text, ...(bold && { bold }), ...(href && { href }) })
  }
  const read = (node: Node, bold?: true, href?: string) => {
    if (node.nodeType === 3) {
      let text = node.textContent || ''
      if (clipboard) {
        text = text.replace(/[\t\r\n ]+/g, ' ')
        if (!runs.length || /[ \n]$/.test(runs[runs.length - 1].text)) text = text.replace(/^ /, '')
      }
      append(text, bold, href)
      return
    }
    if (node.nodeType !== 1) return
    const element = node as HTMLElement
    if (ignoredTags.has(element.tagName)) return
    if (element.tagName === 'BR') { append('\n', bold, href); return }
    const weight = element.style?.fontWeight || ''
    const isBold = weight === 'normal' || (Number(weight) > 0 && Number(weight) < 600) ? undefined
      : (bold || element.tagName === 'B' || element.tagName === 'STRONG' || weight === 'bold' || Number(weight) >= 600) ? true : undefined
    if (element.tagName === 'A' && element.hasAttribute('href')) {
      const value = element.getAttribute('href') || ''
      href = safeGuideUrl(value, true) ? value : undefined
      if (!href) state.unsafeLinks = true
    }
    const previous = runs[runs.length - 1]
    if ((element.tagName === 'DIV' || clipboard && element.tagName === 'P') && previous && !previous.text.endsWith('\n')) {
      if (clipboard) previous.text = previous.text.replace(/ +$/, '')
      append('\n', bold, href)
    }
    for (const child of element.childNodes) read(child, isBold, href)
  }
  for (const node of nodes) read(node)
  if (clipboard && runs.length) runs[runs.length - 1].text = runs[runs.length - 1].text.replace(/ +$/, '')
  return runs.filter(run => run.text)
}

function readList(element: Element, state: ParseState, depth = 1): GuideList {
  const entries = Array.from(element.children).filter(child => child.tagName === 'LI').map(item => {
    const children = Array.from(item.childNodes)
    const isList = (node: Node) => ['UL', 'OL'].includes((node as Element).tagName)
    const runs = readGuideRuns(children.filter(node => !isList(node)), state, true)
    const lists = depth < 8 ? children.filter(isList).map(node => readList(node as Element, state, depth + 1)) : []
    return { runs, ...(lists.length && { lists }) }
  })
  return { ordered: element.tagName === 'OL', entries: entries.length ? entries : [{ runs: [] }] }
}

// Word sometimes puts a list marker in a separate span instead of using list tags.
function readWordListItem(element: HTMLElement, state: ParseState) {
  const level = /mso-list:[^;]*\blevel([1-8])\b/i.exec(element.getAttribute('style') || '')
  if (!level) return undefined
  const marker = Array.from(element.querySelectorAll('span[style]')).find(span => /mso-list:\s*ignore/i.test(span.getAttribute('style') || ''))
  if (!marker) return undefined
  const ordered = /^\s*(?:\d+|[a-z]+)[.)]/i.test(marker.textContent || '')
  marker.remove()
  return { level: Number(level[1]), ordered, entry: { runs: readGuideRuns(element.childNodes, state, true) } }
}

function readTable(table: HTMLTableElement, state: ParseState): GuideRun[][][] {
  if (table.rows.length > GUIDE_TABLE_ROWS) throw new Error('表格最多 100 列，請分成多張表貼上。')
  // Keep merged cell text in its first position and reserve its other positions.
  const rows: GuideRun[][][] = Array.from(table.rows, () => [])
  Array.from(table.rows).forEach((row, index) => {
    let column = 0
    for (const cell of row.cells) {
      while (rows[index][column]) column++
      const end = column + cell.colSpan
      if (end > GUIDE_TABLE_COLUMNS) throw new Error('表格最多 25 欄，請分成多張表貼上。')
      rows[index][column] = readGuideRuns(cell.childNodes, state, true)
      const last = Math.min(rows.length, index + (cell.rowSpan || rows.length))
      for (let y = index; y < last; y++) {
        for (let x = column; x < end; x++) rows[y][x] ??= []
      }
      column = end
    }
  })
  const width = Math.max(1, ...rows.map(row => row.length))
  return rows.map(row => Array.from({ length: width }, (_, column) => row[column] || []))
}

function readTsv(text: string): GuideRun[][][] | undefined {
  if (!text.includes('\t')) return undefined
  const rows: string[][] = [[]]
  let field = ''
  let quoted = false
  for (let index = 0; index < text.length; index++) {
    const character = text[index]
    if (quoted) {
      if (character === '"' && text[index + 1] === '"') { field += '"'; index++ }
      else if (character === '"') quoted = false
      else field += character
    } else if (character === '"' && field === '') quoted = true
    else if (character === '\t' || character === '\n') {
      rows[rows.length - 1].push(field)
      field = ''
      if (character === '\n') rows.push([])
    } else field += character
  }
  if (field || rows[rows.length - 1].length) rows[rows.length - 1].push(field)
  else rows.pop()
  if (rows.length > GUIDE_TABLE_ROWS) throw new Error('表格最多 100 列，請分成多張表貼上。')
  const width = Math.max(0, ...rows.map(row => row.length))
  if (width < 2) return undefined
  if (width > GUIDE_TABLE_COLUMNS) throw new Error('表格最多 25 欄，請分成多張表貼上。')
  return rows.map(row => Array.from({ length: width }, (_, column) => plainRuns(row[column])))
}

export function parseGuidePaste(html: string, text: string) {
  const blocks: GuideBlock[] = []
  const state = { unsafeLinks: false }
  let discardedImages = false
  if (html) {
    // Template contents are inert, including images and embedded resources.
    const template = document.createElement('template')
    template.innerHTML = html
    discardedImages = Boolean(template.content.querySelector('img'))
    const structuralTags = 'p,h1,h2,h3,h4,h5,h6,ul,ol,table,blockquote,div,section,article,header,footer,main'
    const walk = (nodes: Iterable<Node>) => {
      let inline: Node[] = []
      let wordLists: GuideList[] = []
      const paragraph = () => {
        const runs = readGuideRuns(inline, state, true)
        if (guideRunsText(runs).trim()) blocks.push({ ...makeGuideBlock('paragraph'), type: 'paragraph', runs })
        inline = []
      }
      for (const node of nodes) {
        const element = node as Element
        const tag = element.tagName
        if (tag && ignoredTags.has(tag)) continue
        if (tag && !element.matches(structuralTags) && element.querySelector(structuralTags)) {
          paragraph()
          walk(node.childNodes)
          continue
        }
        if (!tag || !element.matches(structuralTags)) { inline.push(node); continue }
        paragraph()
        const wordItem = tag === 'P' ? readWordListItem(element as HTMLElement, state) : undefined
        if (wordItem) {
          const depth = Math.min(wordItem.level, wordLists.length + 1)
          let list = wordLists[depth - 1]
          if (!list || list.ordered !== wordItem.ordered) {
            list = { ordered: wordItem.ordered, entries: [] }
            if (depth === 1) blocks.push({ ...makeGuideBlock('list'), type: 'list', ...list })
            else {
              const parent = wordLists[depth - 2].entries
              const last = parent[parent.length - 1]
              last.lists ??= []
              last.lists.push(list)
            }
            wordLists[depth - 1] = list
          }
          wordLists.length = depth
          list.entries.push(wordItem.entry)
          continue
        }
        wordLists = []
        const wordHeading = tag === 'P' ? /\bMsoHeading([1-5])\b/i.exec(element.className) : null
        if (tag === 'TABLE') {
          const table = element as HTMLTableElement
          if (table.caption) {
            const runs = readGuideRuns(table.caption.childNodes, state, true)
            if (guideRunsText(runs).trim()) blocks.push({ ...makeGuideBlock('paragraph'), type: 'paragraph', runs })
          }
          const rows = readTable(table, state)
          if (rows.length) blocks.push({ ...makeGuideBlock('table'), type: 'table', rows })
        } else if (tag === 'OL' || tag === 'UL') {
          blocks.push({ ...makeGuideBlock('list'), type: 'list', ...readList(element, state) })
        } else if (/^H[1-6]$/.test(tag) || wordHeading) {
          const level = wordHeading ? Number(wordHeading[1]) + 1 : Math.max(2, Number(tag[1]))
          blocks.push({ ...makeGuideBlock('heading'), type: 'heading', level, runs: readGuideRuns(node.childNodes, state, true) })
        } else if (tag === 'BLOCKQUOTE') {
          blocks.push({ ...makeGuideBlock('highlight'), type: 'highlight', runs: readGuideRuns(node.childNodes, state, true) })
        } else if (element.querySelector(structuralTags) || tag !== 'P') walk(node.childNodes)
        else {
          const runs = readGuideRuns(node.childNodes, state, true)
          if (guideRunsText(runs).trim()) blocks.push({ ...makeGuideBlock('paragraph'), type: 'paragraph', runs })
        }
      }
      paragraph()
    }
    walk(template.content.childNodes)
  }
  if (!blocks.length && !html) {
    const rows = readTsv(text.replace(/\r\n?/g, '\n'))
    if (rows) blocks.push({ ...makeGuideBlock('table'), type: 'table', rows })
  }
  if (blocks.length > 500) throw new Error('一次最多貼上 500 個正文區塊，請分次貼上。')
  return { blocks, discardedImages, ...state }
}
