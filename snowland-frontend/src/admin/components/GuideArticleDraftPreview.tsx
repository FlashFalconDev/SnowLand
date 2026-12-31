import GuideArticleBlocks, { GuideCover, LegacyGuideBlocks } from '../../components/site/GuideArticleBlocks'
import { prepareGuideArticleHtml } from '../../utils/guideArticleHtml'
import { GUIDE_BLOCKS_VERSION, readGuideBlocks } from '../../utils/guideArticleBlocks'
import type { SiteContentWriteData } from '../api/siteContent'

export default function GuideArticleDraftPreview({ form }: { form: SiteContentWriteData }) {
  const article = form.metadata.article as { title?: string; lead?: string; date?: string; heroImage?: string; html?: string } | undefined
  const html = prepareGuideArticleHtml(article?.html, true).html
  const title = article?.title || form.title || '未命名文章'
  const summary = article?.lead || form.summary
  const cover = article?.heroImage || form.image_url
  const caption = typeof form.metadata.cover_caption === 'string' ? form.metadata.cover_caption : ''
  const styled = form.metadata.blocks_version === GUIDE_BLOCKS_VERSION
  const blocks = styled ? readGuideBlocks(form.metadata) : []
  const legacyBlocks = Array.isArray(form.metadata.blocks) ? form.metadata.blocks : form.body ? [{ type: 'paragraph', text: form.body }] : []
  const coverInBody = !!cover && form.location_key === 'guides.articles' && ([...html.matchAll(/<img\b[^>]*\bsrc="([^"]*)"/gi)].some(match => match[1].replace(/&amp;/g, '&') === cover)
    || legacyBlocks.some(block => block?.type === 'image' && block.src === cover))
  const category = String(form.metadata.category || form.tags[0] || '')
  const date = String(form.metadata.date || article?.date || '')
  return <article className="min-w-0 break-words rounded-xl border border-gray-200 bg-[#f7f8fa] px-5 py-6 text-[#1f2937] dark:border-gray-700"
    onClick={event => { if ((event.target as Element).closest('a[href]')) event.preventDefault() }}>
    <header className="mb-8 space-y-4">
      {(category || date) && <p className="text-sm text-[#64748b]">{category}{category && date ? ' ｜ ' : ''}{date}</p>}
      <h1 className="text-3xl font-semibold leading-relaxed font-display">{title}</h1>
      {summary && <p className="text-base leading-8 text-[#64748b]">{summary}</p>}
      {cover && !coverInBody && <GuideCover url={cover} title={title} caption={caption} />}
    </header>
    {html && <div className="article-content imported-guide text-base leading-8 text-[#475569]" dangerouslySetInnerHTML={{ __html: html }} />}
    {styled && blocks.length > 0 ? <div className={html ? 'mt-6' : undefined}>
      <GuideArticleBlocks blocks={blocks} coverUrl={cover} coverCaption={caption} />
    </div> : !html && <LegacyGuideBlocks blocks={legacyBlocks} />}
  </article>
}
