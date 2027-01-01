import { guideRunsText, safeGuideUrl } from './guideArticleBlocks';

const allowedTags = new Set('p div span section article h1 h2 h3 h4 h5 h6 ul ol li dl dt dd strong em b i u s del small sub sup mark a img picture source figure figcaption br hr table thead tbody tfoot tr td th caption blockquote details summary iframe'.split(' '));
const allowedAttributes = new Set('id class style href src alt title width height loading decoding aria-describedby srcset sizes target rel colspan rowspan scope'.split(' '));
const iframeAttributes = new Set(['src', 'title', 'loading', 'allowfullscreen', 'width', 'height']);
const youtubeEmbed = /^https:\/\/www\.youtube\.com\/embed\/[A-Za-z0-9_-]{11}(?:\?[^#\\\x00-\x1f]*)?$/;

function safeArticleTemplate(original, sandboxVideo) {
  if (!original || typeof document === 'undefined') return null;
  const template = document.createElement('template');
  template.innerHTML = original;

  // HTML fragments represent unknown declarations and processing instructions as comments.
  const comments = document.createTreeWalker(template.content, NodeFilter.SHOW_COMMENT);
  const discarded = [];
  for (let node = comments.nextNode(); node; node = comments.nextNode()) discarded.push(node);
  for (const node of discarded) node.remove();

  for (const element of template.content.querySelectorAll('*')) {
    if (element.namespaceURI !== 'http://www.w3.org/1999/xhtml' || !allowedTags.has(element.localName)
        || (element.localName === 'source' && element.parentElement?.localName !== 'picture')) {
      element.remove();
      continue;
    }
    if (element.localName === 'iframe') {
      if (!youtubeEmbed.test(element.getAttribute('src') || '')) {
        element.remove();
        continue;
      }
      for (const {name} of Array.from(element.attributes)) {
        if (!iframeAttributes.has(name)) element.removeAttribute(name);
      }
      if (sandboxVideo) element.setAttribute('sandbox', 'allow-scripts allow-same-origin');
      continue;
    }
    for (const {name, value} of Array.from(element.attributes)) {
      if (!allowedAttributes.has(name)
          || ((name === 'src' || name === 'href') && !safeGuideUrl(value, name === 'href'))
          || (name === 'srcset' && value.split(',').some(part => !safeGuideUrl(part.trim().split(/\s+/)[0])))
          || (name === 'style' && /expression|url\s*\(|@import|javascript|\\/i.test(value))) {
        element.removeAttribute(name);
      }
    }
  }
  return template;
}

const legacyHeadingId = label => 'section-' + label.toLowerCase()
  .replace(/[^\w\u4e00-\u9fa5]+/g, '-').replace(/^-+|-+$/g, '');

/** Add navigation to the safe DOM while keeping the editor data and existing anchors. */
export function prepareGuideArticleHtml(original = '', { sandboxVideo = false, legacyToc = false } = {}) {
  const template = safeArticleTemplate(original, sandboxVideo);
  const toc = [];
  if (!template) return {html: '', toc, ids: []};

  const root = template.content;
  const ids = new Set([...root.querySelectorAll('[id]')].map(element => element.id));
  const used = new Set(legacyToc ? [] : ['guide-article-toc']);
  const levels = [0, 0, 0];
  let counter = 0;
  for (const heading of root.querySelectorAll('h2, h3, h4')) {
    const label = heading.textContent.trim();
    if (!label) continue;
    if (!heading.id || used.has(heading.id)) {
      let id = legacyToc ? legacyHeadingId(label) : '';
      if (!id || ids.has(id)) {
        do { id = `guide-section-${++counter}`; } while (ids.has(id));
      }
      heading.id = id;
      ids.add(id);
    }
    used.add(heading.id);
    const level = Number(heading.localName[1]);
    const item = {id: heading.id, label, level};
    if (legacyToc) {
      levels[level - 2]++;
      levels.fill(0, level - 1);
      const prefix = levels.filter(Boolean).join('.');
      item.displayTitle = /^\d+(\.\d+)*[.、]?\s*/.test(label) ? label : `${prefix} ${label}`;
    }
    toc.push(item);
  }
  if (!legacyToc) {
    for (const table of root.querySelectorAll('table')) table.tabIndex = 0;
    // Dynamic article videos need eager loading in Chrome. Leave image loading alone.
    for (const iframe of root.querySelectorAll('iframe[loading="lazy" i]')) iframe.setAttribute('loading', 'eager');
  }
  return {html: template.innerHTML, toc, ids: [...ids]};
}

/** Keep saved anchors and give older block headings stable IDs. */
export function prepareGuideArticleBlocks(blocks = [], { styled = false, reservedIds = [] } = {}) {
  const headings = blocks.flatMap((block, index) => {
    if (block?.type !== 'heading') return [];
    const text = styled && Array.isArray(block.runs) ? guideRunsText(block.runs) : block.text;
    if (typeof text !== 'string' || !text.trim()) return [];
    const maxLevel = styled ? 6 : 4;
    const level = Number.isInteger(block.level) && block.level >= 2 && block.level <= maxLevel ? block.level : 2;
    const id = typeof block.id === 'string' ? block.id.trim().replace(/[\uD800-\uDFFF]/gu, '\uFFFD') : '';
    return [{index, id, label: text.trim(), level}];
  });
  const used = new Set(['guide-article-toc', ...reservedIds]);
  const reserved = new Set([...used, ...headings.map(section => section.id)]);
  let counter = 0;
  return headings.map(section => {
    let {id} = section;
    if (!id || used.has(id)) {
      do { id = `guide-section-${++counter}`; } while (reserved.has(id));
    }
    used.add(id);
    return {...section, id};
  });
}
