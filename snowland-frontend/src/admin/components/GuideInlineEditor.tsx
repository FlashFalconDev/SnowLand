import { useLayoutEffect, useRef, useState } from 'react'
import { GUIDE_LINK_HINT, readGuideRuns, safeGuideUrl } from '../../utils/guideArticleBlocks'
import type { GuideRun } from '../../utils/guideArticleBlocks'

const toolClass = 'min-h-9 rounded border border-gray-300 px-2 text-xs dark:border-gray-600'

function appendGuideRuns(parent: HTMLElement, runs: GuideRun[]) {
  for (const run of runs) {
    let node: Node = document.createTextNode(run.text)
    if (run.bold) {
      const bold = document.createElement('strong')
      bold.append(node)
      node = bold
    }
    if (run.href && safeGuideUrl(run.href, true)) {
      const link = document.createElement('a')
      link.setAttribute('href', run.href)
      link.append(node)
      node = link
    }
    parent.append(node)
  }
}

export function insertGuideRuns(runs: GuideRun[]) {
  const container = document.createElement('div')
  appendGuideRuns(container, runs)
  document.execCommand('insertHTML', false, container.innerHTML)
}

function editorRuns(editor: HTMLElement) {
  const runs = readGuideRuns(editor.childNodes)
  return editor.childNodes.length === 1 && editor.firstChild?.nodeName === 'BR' ? [] : runs
}

export default function GuideInlineEditor({ label, runs, onChange, toolbar = true }: {
  label: string
  runs: GuideRun[]
  onChange: (runs: GuideRun[]) => void
  toolbar?: boolean
}) {
  const editor = useRef<HTMLDivElement>(null)
  const selection = useRef<Range | null>(null)
  const urlInput = useRef<HTMLInputElement>(null)
  const [link, setLink] = useState<{ url: string; text: string; collapsed: boolean }>()
  const [error, setError] = useState('')
  const linkOpen = Boolean(link)

  useLayoutEffect(() => {
    const node = editor.current
    if (node && JSON.stringify(editorRuns(node)) !== JSON.stringify(runs)) {
      node.replaceChildren()
      appendGuideRuns(node, runs)
    }
  }, [runs])

  useLayoutEffect(() => { if (linkOpen) urlInput.current?.focus() }, [linkOpen])

  const rememberSelection = () => {
    const active = window.getSelection()
    const range = active?.rangeCount ? active.getRangeAt(0) : null
    if (range && editor.current?.contains(range.commonAncestorContainer)) selection.current = range.cloneRange()
  }

  const restoreSelection = () => {
    const node = editor.current
    if (!node) return
    const range = selection.current
    node.focus()
    const active = window.getSelection()
    if (!active) return
    if (range && node.contains(range.commonAncestorContainer)) {
      active.removeAllRanges()
      active.addRange(range)
    } else if (!active.anchorNode || !node.contains(active.anchorNode)) {
      active.selectAllChildren(node)
      active.collapseToEnd()
    }
  }

  const sync = () => { if (editor.current) onChange(editorRuns(editor.current)) }

  const beginLink = () => {
    restoreSelection()
    rememberSelection()
    const range = selection.current
    const anchor = (range?.startContainer.parentElement?.closest('a') as HTMLAnchorElement | null)
    if (range?.collapsed && anchor && editor.current?.contains(anchor)) range.selectNodeContents(anchor)
    setError('')
    setLink({ url: anchor?.getAttribute('href') || '', text: '', collapsed: !range || range.collapsed })
  }

  const applyLink = () => {
    if (!link) return
    const url = link.url.trim()
    if (!safeGuideUrl(url, true)) { setError(GUIDE_LINK_HINT); return }
    restoreSelection()
    if (link.collapsed) insertGuideRuns([{ text: link.text || url, href: url }])
    else document.execCommand('createLink', false, url)
    sync()
    setLink(undefined)
    setError('')
  }

  return <div className="space-y-1">
    {toolbar && <div className="flex flex-wrap gap-1" role="group" aria-label={`${label}格式`}>
      <button type="button" className={`${toolClass} font-bold`} onMouseDown={event => event.preventDefault()} onClick={() => {
        restoreSelection()
        document.execCommand('bold')
        sync()
      }}>粗體</button>
      <button type="button" className={toolClass} onMouseDown={event => event.preventDefault()} onClick={beginLink}>加連結</button>
      <button type="button" className={toolClass} onMouseDown={event => event.preventDefault()} onClick={() => {
        restoreSelection()
        document.execCommand('unlink')
        sync()
      }}>移除連結</button>
    </div>}
    {link && <div className="space-y-1 rounded border border-gray-200 p-2 dark:border-gray-700" onKeyDown={event => {
      if (event.key === 'Enter') { event.preventDefault(); applyLink() }
      if (event.key === 'Escape') { event.stopPropagation(); setLink(undefined); restoreSelection() }
    }}>
      <input ref={urlInput} type="text" aria-label="文中連結網址" value={link.url} placeholder="https://" className="w-full rounded border bg-transparent p-2 text-sm"
        onChange={event => { setLink({ ...link, url: event.target.value }); setError('') }} />
      {link.collapsed && <input type="text" aria-label="文中連結文字" value={link.text} placeholder="連結文字" className="w-full rounded border bg-transparent p-2 text-sm"
        onChange={event => setLink({ ...link, text: event.target.value })} />}
      {error && <p role="alert" className="text-xs text-red-700 dark:text-red-300">{error}</p>}
      <div className="flex gap-1">
        <button type="button" className={toolClass} onClick={applyLink}>套用連結</button>
        <button type="button" className={toolClass} onClick={() => { setLink(undefined); restoreSelection() }}>取消</button>
      </div>
    </div>}
    <div ref={editor} tabIndex={0} contentEditable suppressContentEditableWarning data-guide-inline role="textbox" aria-multiline="true" aria-label={label}
      className="min-h-10 w-full whitespace-pre-wrap break-words rounded border border-gray-300 bg-white p-2 text-sm outline-none focus:ring-2 focus:ring-violet-500 dark:border-gray-600 dark:bg-gray-900 [&_a]:text-blue-700 [&_a]:underline dark:[&_a]:text-blue-300"
      onInput={sync} onBlur={rememberSelection} onKeyUp={rememberSelection} onMouseUp={rememberSelection} onFocus={rememberSelection}
      onClick={event => { if ((event.target as Element).closest('a')) event.preventDefault() }} />
  </div>
}
