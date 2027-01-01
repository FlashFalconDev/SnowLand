import { useState } from 'react'
import type { ClipboardEvent } from 'react'
import { GUIDE_FAQ_ITEMS, GUIDE_TABLE_COLUMNS, GUIDE_TABLE_ROWS, guideBlocksText, guideRunsText, makeGuideBlock, parseGuidePaste } from '../../utils/guideArticleBlocks'
import type { GuideBlock, GuideFaqItem, GuideList, GuideRun } from '../../utils/guideArticleBlocks'
import GuideImageField from './GuideImageField'
import type { GuideImageOptions } from './GuideImageField'
import GuideInlineEditor, { insertGuideRuns } from './GuideInlineEditor'

const blockLabels = { heading: '小標', paragraph: '段落', image: '圖片', list: '清單', table: '表格', highlight: '重點段落', faq: '常見問題', coupon: '優惠碼' }
const buttonClass = 'min-h-10 rounded border border-gray-300 px-2 text-xs disabled:opacity-40 dark:border-gray-600'
const inputClass = 'w-full rounded border border-gray-300 bg-transparent p-2 text-sm dark:border-gray-600'
type ChangeBlocks = (update: (blocks: GuideBlock[]) => GuideBlock[]) => void

function TableEditor({ rows, onChange }: { rows: GuideRun[][][]; onChange: (rows: GuideRun[][][]) => void }) {
  const columns = rows[0].length
  const setCell = (row: number, column: number, runs: GuideRun[]) => {
    onChange(rows.map((cells, i) => i === row ? cells.map((cell, j) => j === column ? runs : cell) : cells))
  }

  return <div className="space-y-2">
    <div className="flex flex-wrap gap-2">
      <button type="button" className={buttonClass} disabled={rows.length >= GUIDE_TABLE_ROWS} onClick={() => onChange([...rows, Array.from({ length: columns }, () => [])])}>新增列</button>
      <button type="button" className={buttonClass} disabled={columns >= GUIDE_TABLE_COLUMNS} onClick={() => onChange(rows.map(row => [...row, []]))}>新增欄</button>
    </div>
    <div className="max-w-full overflow-x-auto" tabIndex={0} role="region" aria-label="編輯表格，可左右捲動">
      <table className="w-full border-collapse text-left text-xs">
        <thead><tr className="bg-blue-50 dark:bg-blue-950/40">
          <th scope="row" className="p-1">表頭</th>
          {rows[0].map((runs, column) => <th key={column} scope="col" className="min-w-32 border border-gray-200 p-1 dark:border-gray-700">
            <GuideInlineEditor label={`表頭第 ${column + 1} 欄`} runs={runs} onChange={value => setCell(0, column, value)} toolbar={false} />
            <button type="button" className={buttonClass} disabled={columns === 1} aria-label={`刪除第 ${column + 1} 欄`}
              onClick={() => onChange(rows.map(row => row.filter((_, index) => index !== column)))}>刪欄</button>
          </th>)}
          <td className="p-1"><button type="button" className={buttonClass} disabled={rows.length === 1} onClick={() => onChange(rows.slice(1))}>刪表頭列</button></td>
        </tr></thead>
        <tbody>{rows.slice(1).map((row, index) => <tr key={index}>
          <th scope="row" className="p-1">{index + 2}</th>
          {row.map((runs, column) => <td key={column} className="border border-gray-200 p-1 dark:border-gray-700">
            <GuideInlineEditor label={`第 ${index + 2} 列第 ${column + 1} 欄`} runs={runs} onChange={value => setCell(index + 1, column, value)} toolbar={false} />
          </td>)}
          <td className="p-1"><button type="button" className={buttonClass} aria-label={`刪除第 ${index + 2} 列`}
            onClick={() => onChange(rows.filter((_, rowIndex) => rowIndex !== index + 1))}>刪列</button></td>
        </tr>)}</tbody>
      </table>
    </div>
  </div>
}

function ListEditor({ list, onChange }: { list: GuideList; onChange: (list: GuideList) => void }) {
  return <div className="space-y-2">
    <label className="flex items-center gap-2 text-xs">
      <input type="checkbox" checked={list.ordered} onChange={event => onChange({ ...list, ordered: event.target.checked })} />數字編號
    </label>
    {list.entries.map((entry, index) => {
      const changeEntry = (value: GuideList['entries'][number]) => onChange({ ...list, entries: list.entries.map((item, i) => i === index ? value : item) })
      return <div key={index} className="space-y-1 border-l border-gray-200 pl-3 dark:border-gray-700">
        <div className="flex items-end gap-2">
          <div className="min-w-0 flex-1"><GuideInlineEditor label={`清單第 ${index + 1} 項`} runs={entry.runs} toolbar={false}
            onChange={runs => changeEntry({ ...entry, runs })} /></div>
          <button type="button" className={buttonClass} disabled={list.entries.length === 1} aria-label={`刪除清單第 ${index + 1} 項`}
            onClick={() => onChange({ ...list, entries: list.entries.filter((_, i) => i !== index) })}>刪除</button>
        </div>
        {entry.lists?.map((nested, group) => <ListEditor key={group} list={nested}
          onChange={value => changeEntry({ ...entry, lists: entry.lists?.map((item, i) => i === group ? value : item) })} />)}
      </div>
    })}
    <button type="button" className={buttonClass} disabled={list.entries.length >= 500}
      onClick={() => onChange({ ...list, entries: [...list.entries, { runs: [] }] })}>新增清單項目</button>
  </div>
}

function FaqEditor({ items, onChange }: { items: GuideFaqItem[]; onChange: (items: GuideFaqItem[]) => void }) {
  return <div className="space-y-2">
    {items.map((item, index) => {
      const update = (value: GuideFaqItem) => onChange(items.map((current, position) => position === index ? value : current))
      return <div key={index} className="space-y-2 border-l border-gray-200 pl-3 dark:border-gray-700">
        <label className="block text-xs">第 {index + 1} 組問題
          <input className={inputClass} maxLength={200} value={item.question} onChange={event => update({ ...item, question: event.target.value })} />
        </label>
        <div data-guide-faq-answer>
          <GuideInlineEditor label={`第 ${index + 1} 組答案`} runs={item.answer} onChange={answer => update({ ...item, answer })} />
        </div>
        <button type="button" className={buttonClass} disabled={items.length === 1} aria-label={`刪除第 ${index + 1} 組問答`}
          onClick={() => onChange(items.filter((_, position) => position !== index))}>刪除問答</button>
      </div>
    })}
    <button type="button" className={buttonClass} disabled={items.length >= GUIDE_FAQ_ITEMS}
      onClick={() => onChange([...items, { question: '', answer: [] }])}>新增問答</button>
  </div>
}

function GuideBlockFields({ block, onChange, images }: { block: GuideBlock; onChange: (block: GuideBlock) => void; images: GuideImageOptions }) {
  switch (block.type) {
    case 'table': return <TableEditor rows={block.rows} onChange={rows => onChange({ ...block, rows })} />
    case 'list': return <ListEditor list={block} onChange={list => onChange({ ...block, ...list })} />
    case 'faq': return <FaqEditor items={block.items} onChange={items => onChange({ ...block, items })} />
    case 'coupon': return <div className="space-y-2">
      <label className="block text-xs">優惠碼<input className={inputClass} maxLength={128} spellCheck={false} value={block.code}
        onChange={event => onChange({ ...block, code: event.target.value })} /></label>
      <label className="block text-xs">優惠碼說明<input className={inputClass} maxLength={300} value={block.description}
        onChange={event => onChange({ ...block, description: event.target.value })} /></label>
    </div>
    case 'image': return <div className="space-y-2">
      <GuideImageField label="正文圖片" value={block.src} options={images} onChange={src => onChange({ ...block, src })} />
      <label className="block text-xs">替代文字<input className={inputClass} value={block.alt} onChange={event => onChange({ ...block, alt: event.target.value })} /></label>
      <label className="block text-xs">圖說或版權<input className={inputClass} value={block.caption} maxLength={2000} onChange={event => onChange({ ...block, caption: event.target.value })} /></label>
    </div>
    default: return <div className="space-y-2">
      {block.type === 'heading' && <label className="flex items-center gap-2 text-xs">小標層級
        <select className="rounded border bg-transparent px-2 py-1" value={block.level} onChange={event => onChange({ ...block, level: Number(event.target.value) })}>
          {[2, 3, 4, 5, 6].map(level => <option key={level} value={level}>H{level}</option>)}
        </select></label>}
      <GuideInlineEditor label={blockLabels[block.type]} runs={block.runs} onChange={runs => onChange({ ...block, runs })} />
    </div>
  }
}

export default function GuideBlocksEditor({ blocks, onChange, images }: { blocks: GuideBlock[]; onChange: ChangeBlocks; images: GuideImageOptions }) {
  const [notice, setNotice] = useState('')
  const move = (id: string, offset: number) => onChange(current => {
    const index = current.findIndex(block => block.id === id)
    const destination = index + offset
    if (index < 0 || destination < 0 || destination >= current.length) return current
    const next = [...current]
    next[index] = current[destination]
    next[destination] = current[index]
    return next
  })

  const paste = (event: ClipboardEvent<HTMLElement>) => {
    const target = event.target as HTMLElement
    if (target.matches('input, textarea, select')) return
    const inline = target.closest('[data-guide-inline]')
    const id = target.closest<HTMLElement>('[data-guide-block]')?.dataset.guideBlock
    const text = event.clipboardData.getData('text/plain')
    const html = event.clipboardData.getData('text/html')
    event.preventDefault()
    setNotice('')
    try {
      const pasted = parseGuidePaste(html, text)
      const notices = []
      if (pasted.unsafeLinks) notices.push('已移除不安全的連結網址，連結文字已保留。')
      if (pasted.discardedImages || Array.from(event.clipboardData.files).some(file => file.type.startsWith('image/'))) {
        notices.push('剪貼簿內的圖片請用「新增圖片」上傳，或貼上圖片網址。')
      }
      setNotice(notices.join(' '))
      const [first] = pasted.blocks
      if (inline && pasted.blocks.length && inline.closest('[data-guide-faq-answer]')) {
        insertGuideRuns(pasted.blocks.flatMap((block, index) => [
          ...(index ? [{ text: '\n' }] : []), ...('runs' in block ? block.runs : [{ text: guideBlocksText([block]) }]),
        ]))
        return
      }
      if (inline && pasted.blocks.length === 1 && first.type === 'paragraph') {
        insertGuideRuns(first.runs)
        return
      }
      if (inline && !pasted.blocks.length) {
        if (!html) document.execCommand('insertText', false, text)
        return
      }
      const additions = pasted.blocks.length ? pasted.blocks
        : text.trim() && !html ? [{ ...makeGuideBlock('paragraph'), type: 'paragraph' as const, runs: [{ text }] }] : []
      if (!additions.length) return
      const index = blocks.findIndex(block => block.id === id)
      const selected = blocks[index]
      const replace = selected?.type === 'paragraph' && !guideRunsText(selected.runs).trim()
      if (blocks.length + additions.length - Number(replace) > 500) throw new Error('文章最多 500 個正文區塊。')
      onChange(current => {
        const next = [...current]
        const position = index < 0 ? next.length : replace ? index : index + 1
        next.splice(position, Number(replace), ...additions)
        return next
      })
    } catch (failure) {
      setNotice(failure instanceof Error ? failure.message : '無法貼上這份內容，請分段重試。')
    }
  }

  return <section className="min-w-0 space-y-3" aria-label="攻略正文區塊" onPaste={paste} onDrop={event => {
    if ((event.target as HTMLElement).closest('[data-guide-inline]')) event.preventDefault()
  }}>
    <div className="flex flex-wrap gap-2">
      {(Object.keys(blockLabels) as GuideBlock['type'][]).map(type => <button key={type} type="button" className={buttonClass}
        disabled={blocks.length >= 500} onClick={() => onChange(current => [...current, makeGuideBlock(type)])}>新增{blockLabels[type]}</button>)}
    </div>
    <div tabIndex={0} className="rounded border border-dashed border-gray-300 p-2 text-xs focus:ring-2 focus:ring-violet-500 dark:border-gray-600"
      aria-label="貼上正文或試算表">點這裡貼上文件或試算表。也可直接貼到正文段落。</div>
    {notice && <p role="alert" className="text-sm text-amber-800 dark:text-amber-300">{notice}</p>}
    {blocks.map((block, index) => <div key={block.id} data-guide-block={block.id} className="min-w-0 space-y-2 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium">{blockLabels[block.type]}</span>
        <div className="flex gap-1">
          <button type="button" className={buttonClass} disabled={index === 0} onClick={() => move(block.id, -1)}>上移</button>
          <button type="button" className={buttonClass} disabled={index === blocks.length - 1} onClick={() => move(block.id, 1)}>下移</button>
          <button type="button" className={buttonClass} aria-label={`刪除${blockLabels[block.type]}`}
            onClick={() => onChange(current => current.filter(item => item.id !== block.id))}>刪除</button>
        </div>
      </div>
      <GuideBlockFields block={block} images={images} onChange={updated => onChange(current => current.map(item => item.id === updated.id ? updated : item))} />
    </div>)}
  </section>
}
