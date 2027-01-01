import { createElement, Fragment } from 'react'
import { guideRunsText, safeGuideUrl } from '../../utils/guideArticleBlocks'
import type { GuideBlock, GuideList, GuideRun } from '../../utils/guideArticleBlocks'
import { GuideCoupon, GuideFaq } from './guideArticleBlocksInteractive'
import './guideArticleBlocks.css'

export function GuideInline({ runs }: { runs: GuideRun[] }) {
  return <>{runs.map(({ text, bold, href }, index) => {
    const content = bold ? <strong>{text}</strong> : text
    return <Fragment key={index}>{href && safeGuideUrl(href, true) ? <a href={href}>{content}</a> : content}</Fragment>
  })}</>
}

function ArticleList({ ordered, entries }: GuideList) {
  const Tag = ordered ? 'ol' : 'ul'
  return <Tag>{entries.map((entry, index) => <li key={index}>
    <GuideInline runs={entry.runs} />
    {entry.lists?.map((list, nested) => <ArticleList key={nested} {...list} />)}
  </li>)}</Tag>
}

function priceCellClass(runs: GuideRun[]) {
  const value = guideRunsText(runs).trim()
  return /^(?:(?:[A-Z]{2,3}\$?|\p{Sc})[ \u00a0]*)?[+-]?\d[\d,]*(?:\.\d+)?(?:[ \u00a0]*(?:元|圓|円|[A-Z]{3}|\p{Sc}))?$/u.test(value)
    ? 'guide-blocks-price' : undefined
}

function ArticleTable({ rows, tableLabel }: { rows: GuideRun[][][]; tableLabel: string }) {
  const [header, ...body] = rows
  if (!header) return null
  const compact = header.length >= 5 && rows.every(row => row.every(cell => guideRunsText(cell).length <= 14))
  return <div className="guide-blocks-table-scroll" role="region" aria-label={tableLabel} tabIndex={0}>
    <table className={compact ? 'guide-blocks-table-compact' : undefined}>
      <thead><tr>{header.map((cell, column) => <th key={column} scope="col" className={priceCellClass(cell)}><GuideInline runs={cell} /></th>)}</tr></thead>
      <tbody>{body.map((row, index) => <tr key={index}>{row.map((cell, column) => <td key={column} className={priceCellClass(cell)}><GuideInline runs={cell} /></td>)}</tr>)}</tbody>
    </table>
  </div>
}

export function GuideCover({ url, title, caption }: { url: string; title: string; caption?: string }) {
  if (!url || !safeGuideUrl(url)) return null
  return <figure className="guide-blocks-cover">
    <img src={url} alt={title} />
    {caption && <figcaption>{caption}</figcaption>}
  </figure>
}

type ArticleHeading = { index: number; id: string; level: number }

export function LegacyGuideBlocks({ blocks, headings = [] }: {
  blocks: unknown[]
  headings?: ArticleHeading[]
}) {
  const headingsByIndex = new Map(headings.map(heading => [heading.index, heading]))
  return <div className="space-y-6 text-base leading-8 text-[#475569]">
    {blocks.map((value, index) => {
      if (!value || typeof value !== 'object') return null
      const block = value as Record<string, unknown>
      const text = typeof block.text === 'string' ? block.text : ''
      if (block.type === 'paragraph') return <p key={index} className="whitespace-pre-line">{text}</p>
      if (block.type === 'heading') {
        const heading = headingsByIndex.get(index)
        const Tag = heading?.level === 4 ? 'h4' : block.level === 3 ? 'h3' : 'h2'
        return <Tag key={index} id={heading?.id} className={`text-xl font-semibold text-[#1f2937]${heading ? ' scroll-mt-24' : ''}`}>{text}</Tag>
      }
      if (block.type === 'image' && typeof block.src === 'string' && block.src) {
        const alt = typeof block.alt === 'string' ? block.alt : ''
        return <figure key={index}><img src={block.src} alt={alt} loading="lazy" className="w-full h-auto rounded-sm" />
          {alt && <figcaption className="mt-2 text-sm text-[#64748b]">{alt}</figcaption>}
        </figure>
      }
      if (block.type === 'list' && Array.isArray(block.items)) {
        const Tag = block.ordered ? 'ol' : 'ul'
        return <Tag key={index} className={`pl-6 space-y-2 ${block.ordered ? 'list-decimal' : 'list-disc'}`}>
          {block.items.filter(text => typeof text === 'string').map((text, item) => <li key={item}>{text}</li>)}
        </Tag>
      }
      return null
    })}
  </div>
}

export default function GuideArticleBlocks({ blocks, headings = [], tableLabel = '文章表格，可左右捲動', coverUrl, coverCaption }: {
  blocks: GuideBlock[]
  headings?: ArticleHeading[]
  tableLabel?: string
  coverUrl?: string
  coverCaption?: string
}) {
  const headingsByIndex = new Map(headings.map(heading => [heading.index, heading]))
  return <div className="guide-blocks">
    {blocks.map((block, index) => {
      switch (block.type) {
        case 'paragraph': return <p key={block.id}><GuideInline runs={block.runs} /></p>
        case 'highlight': return <blockquote key={block.id}><p><GuideInline runs={block.runs} /></p></blockquote>
        case 'heading': {
          const heading = headingsByIndex.get(index)
          return createElement(`h${block.level}`, {
            key: heading?.id ?? block.id,
            id: heading?.id,
            className: heading && 'scroll-mt-24',
          }, <GuideInline runs={block.runs} />)
        }
        case 'list': return <ArticleList key={block.id} {...block} />
        case 'table': return <ArticleTable key={block.id} rows={block.rows} tableLabel={tableLabel} />
        case 'image': {
          const caption = block.caption || (coverUrl === block.src ? coverCaption : '')
          return safeGuideUrl(block.src) ? <figure key={block.id}>
            <img src={block.src} alt={block.alt} loading="lazy" />
            {caption && <figcaption>{caption}</figcaption>}
          </figure> : null
        }
        case 'faq': return <GuideFaq key={block.id} items={block.items.map(item => ({
          question: item.question, answer: <GuideInline runs={item.answer} />,
        }))} />
        case 'coupon': return <GuideCoupon key={block.id} code={block.code} description={block.description} />
      }
    })}
  </div>
}
