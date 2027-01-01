"""Validate editable imported articles without rewriting their original HTML."""
from html.parser import HTMLParser
from datetime import datetime
import json
import re
from urllib.parse import urlsplit


def safe_article_url(value, *, link=False):
    if not isinstance(value, str) or len(value) > 2000 or '\\' in value or any(ord(c) < 32 for c in value):
        return False
    if not value:
        return True
    if value.startswith('/'):
        return not value.startswith('//')
    if link and value.startswith('#'):
        return True
    try:
        parsed = urlsplit(value)
        return (parsed.scheme in ('http', 'https') and bool(parsed.netloc)) or (link and parsed.scheme == 'mailto' and '@' in parsed.path)
    except ValueError:
        return False


def youtube_embed(value):
    if not isinstance(value, str) or '\\' in value or any(ord(c) < 32 for c in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == 'https' and url.netloc == 'www.youtube.com' and bool(re.fullmatch(r'/embed/[A-Za-z0-9_-]{11}', url.path)) and not url.fragment
    except ValueError:
        return False


class _PublishedArticleImageValidator(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.image_number = 0

    def handle_starttag(self, tag, attrs):
        if tag != 'img':
            return
        self.image_number += 1
        if not (dict(attrs).get('src') or '').strip():
            raise ValueError(f'公開前請填寫每張圖片的網址（第 {self.image_number} 張正文圖片）')


class ArticleHTMLValidator(_PublishedArticleImageValidator):
    tags = {'p','div','span','h1','h2','h3','h4','h5','h6','ul','ol','li','strong','em','b','i','u','s','a','img','figure','figcaption','br','hr','table','thead','tbody','tfoot','tr','td','th','caption','blockquote','iframe'}
    attributes = {'id','class','style','href','src','alt','title','width','height','loading','decoding','aria-describedby','srcset','sizes','target','rel','colspan','rowspan','scope'}

    def __init__(self, published=False):
        super().__init__()
        self.published = published

    def feed(self, data):
        # Reject declaration openers before HTMLParser and browsers interpret their endings differently.
        if re.search(r'<[!?]', data):
            raise ValueError('原版文章含有不支援的 HTML 註解或宣告，請移除後再儲存。')
        super().feed(data)

    def handle_starttag(self, tag, attrs):
        if tag not in self.tags:
            raise ValueError('文章含不支援的內容，請只使用一般段落、圖片、連結與表格')
        if tag == 'iframe':
            if len(dict(attrs)) != len(attrs) or not youtube_embed(dict(attrs).get('src')) or any(name not in {'src','title','loading','allowfullscreen','width','height'} for name, _ in attrs):
                raise ValueError('影片只支援YouTube嵌入網址，不允許其他嵌入程式')
            return
        if self.published:
            super().handle_starttag(tag, attrs)
        for name, value in attrs:
            if name not in self.attributes:
                raise ValueError('文章含不安全的屬性，請重新檢查內容')
            value = value or ''
            if name in ('src', 'href') and not safe_article_url(value, link=name == 'href'):
                raise ValueError('圖片及連結請使用完整http/https網址或站內路徑')
            if name == 'srcset' and any(not safe_article_url(part.strip().split(' ')[0]) for part in value.split(',') if part.strip()):
                raise ValueError('圖片候選網址格式不正確')
            if name == 'style' and re.search(r'expression|url\s*\(|@import|javascript|[\\]', value, re.I):
                raise ValueError('文章樣式含不安全內容')

    def handle_endtag(self, tag):
        if tag not in self.tags:
            raise ValueError('文章含不支援的內容')


def validate_article_metadata(metadata, published, *, previous_metadata=None, data=None):
    if not isinstance(metadata, dict) or not isinstance(metadata.get('article'), dict):
        raise ValueError('請先填寫原文章內容')
    article = metadata['article']
    limits = {'title':500,'date':100,'heroImage':2000,'lead':20000,'html':200000}
    for key, limit in limits.items():
        if not isinstance(article.get(key, ''), str) or len(article.get(key, '')) > limit:
            raise ValueError('文章欄位格式或長度不正確')
    rich_text = validate_guide_block_metadata(metadata, published)
    if published and (not article.get('title','').strip() or not article.get('heroImage','').strip()
                      or not (article.get('html','').strip() or (rich_text or '').strip())):
        raise ValueError('公開前請填寫文章標題、首圖與內文')
    if not safe_article_url(article.get('heroImage', '')):
        raise ValueError('首圖請使用完整http/https網址或站內圖片路徑')
    html = article.get('html', '')
    previous_article = previous_metadata.get('article') if isinstance(previous_metadata, dict) else None
    unchanged_html = isinstance(previous_article, dict) and html == previous_article.get('html', '')
    if not unchanged_html or published:
        parser = _PublishedArticleImageValidator() if unchanged_html else ArticleHTMLValidator(published=published)
        parser.feed(html)
        parser.close()
    links = article.get('relatedLinks', [])
    if not isinstance(links, list) or len(links) > 100:
        raise ValueError('延伸閱讀連結格式不正確')
    for link in links:
        if not isinstance(link, dict) or not isinstance(link.get('title',''), str) or not safe_article_url(link.get('url',''), link=True):
            raise ValueError('延伸閱讀請填寫有效的名稱與網址')
    if data is not None and rich_text is not None:
        data['body'] = rich_text
        metadata = {key: value for key, value in metadata.items() if key != 'blocks'}
    return metadata


def _guide_runs_text(runs):
    if not isinstance(runs, list) or len(runs) > 500:
        raise ValueError('正文文字格式不正確')
    for run in runs:
        if (not isinstance(run, dict) or set(run) - {'text', 'bold', 'href'}
                or not isinstance(run.get('text'), str) or type(run.get('bold', False)) is not bool):
            raise ValueError('正文只支援文字、粗體與連結')
        if 'href' in run and (not run['href'] or not safe_article_url(run['href'], link=True)):
            raise ValueError('連結請使用 http://、https://、站內路徑、#段落或 mailto: 電郵地址')
    return ''.join(run['text'] for run in runs)


def _guide_list_text(entries, depth=1):
    if not isinstance(entries, list) or not 1 <= len(entries) <= 500 or depth > 8:
        raise ValueError('文章清單格式不正確，最多支援 8 層')
    lines = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {'runs', 'lists'}:
            raise ValueError('文章清單格式不正確')
        lines.append(_guide_runs_text(entry.get('runs')))
        lists = entry.get('lists', [])
        if not isinstance(lists, list) or len(lists) > 20:
            raise ValueError('文章清單格式不正確')
        for nested in lists:
            if not isinstance(nested, dict) or set(nested) != {'ordered', 'entries'} or type(nested['ordered']) is not bool:
                raise ValueError('文章清單格式不正確')
            lines.append(_guide_list_text(nested['entries'], depth + 1))
    return '\n'.join(lines)


def _guide_table_text(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100 or not isinstance(rows[0], list):
        raise ValueError('表格最多 100 列，第一列是表頭')
    width = len(rows[0])
    if not 1 <= width <= 25 or any(not isinstance(row, list) or len(row) != width for row in rows):
        raise ValueError('表格各列需要相同的欄數，最多 25 欄')
    return '\n'.join('\t'.join(_guide_runs_text(cell) for cell in row) for row in rows)


def _guide_blocks_text(blocks):
    fields = {
        'heading': {'runs', 'level'}, 'paragraph': {'runs'}, 'highlight': {'runs'},
        'image': {'src', 'alt', 'caption'}, 'list': {'ordered', 'entries'}, 'table': {'rows'},
    }
    sections = []
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get('type'), str) or block['type'] not in fields:
            raise ValueError('文章包含不支援的正文區塊')
        kind = block['type']
        block_id = block.get('id', '')
        if set(block) - fields[kind] - {'type', 'id'} or not isinstance(block_id, str) or len(block_id) > 100:
            raise ValueError('文章區塊欄位格式不正確')
        if kind in ('heading', 'paragraph', 'highlight'):
            if kind == 'heading' and (type(block.get('level')) is not int or not 2 <= block['level'] <= 6):
                raise ValueError('小標層級只能是 2 到 6')
            sections.append(_guide_runs_text(block.get('runs')))
        elif kind == 'list':
            if type(block.get('ordered')) is not bool:
                raise ValueError('文章清單格式不正確')
            sections.append(_guide_list_text(block.get('entries')))
        elif kind == 'table':
            sections.append(_guide_table_text(block.get('rows')))
        else:
            if not safe_article_url(block.get('src', '')):
                raise ValueError('文章圖片請使用完整 http/https 網址或站內路徑')
            for key in ('alt', 'caption'):
                if not isinstance(block.get(key, ''), str) or len(block.get(key, '')) > 2000:
                    raise ValueError('圖片說明及圖說請填寫 2000 字內的文字')
    if len(json.dumps(blocks, ensure_ascii=False)) > 400000:
        raise ValueError('文章內容太長，請縮短後再儲存')
    return '\n\n'.join(section for section in sections if section.strip())


def _validate_interactive_guide_blocks(layouts, blocks, published):
    error = '常見問題或優惠碼區塊的格式不正確，請重新加入該區塊'
    if not isinstance(layouts, dict) or len(layouts) > len(blocks):
        raise ValueError(error)

    def single_line(run, limit):
        return 'href' not in run and len(run['text']) <= limit and all(char not in run['text'] for char in '\r\n')

    seen = set()
    for block in blocks:
        block_id = block.get('id', '')
        if block_id not in layouts:
            continue
        layout = layouts[block_id]
        if not block_id or block_id in seen or block['type'] != 'paragraph' or not isinstance(layout, dict):
            raise ValueError(error)
        seen.add(block_id)
        runs = block['runs']
        if layout == {'type': 'coupon'}:
            if (len(runs) != 3 or runs[1] != {'text': '\n'}
                    or not single_line(runs[0], 128) or not single_line(runs[2], 300)):
                raise ValueError(error)
            if published and (not runs[0]['text'].strip() or not runs[2]['text'].strip()):
                raise ValueError('公開前請填寫優惠碼和說明，或移除空白的優惠碼區塊')
            continue
        if layout.get('type') != 'faq' or set(layout) != {'type', 'answer_lengths'}:
            raise ValueError(error)
        lengths = layout['answer_lengths']
        if not isinstance(lengths, list) or not 1 <= len(lengths) <= 20:
            raise ValueError(error)
        start = 0
        for index, length in enumerate(lengths, 1):
            if type(length) is not int or not 0 <= length <= len(runs):
                raise ValueError(error)
            end = start + 2 + length
            if (end > len(runs) or not single_line(runs[start], 200) or runs[start + 1] != {'text': '\n'}
                    or (index < len(lengths) and runs[end:end + 1] != [{'text': '\n\n'}])):
                raise ValueError(error)
            if published and (not runs[start]['text'].strip() or not _guide_runs_text(runs[start + 2:end]).strip()):
                raise ValueError(f'公開前請填寫常見問題第 {index} 組的問題及答案，或移除該組')
            start = end + (index < len(lengths))
        if start != len(runs):
            raise ValueError(error)
    if seen != layouts.keys():
        raise ValueError(error)


def validate_guide_block_metadata(metadata, published):
    caption = metadata.get('cover_caption', '')
    if not isinstance(caption, str) or len(caption) > 2000:
        raise ValueError('封面圖說請填寫 2000 字內的文字')
    if 'guide_blocks' not in metadata:
        if 'guide_interactive_blocks' in metadata:
            raise ValueError('常見問題和優惠碼需要對應的正文區塊')
        return None
    blocks = metadata['guide_blocks']
    if not isinstance(blocks, list) or len(blocks) > 500:
        raise ValueError('文章正文區塊格式不正確')
    body = _guide_blocks_text(blocks)
    if 'guide_interactive_blocks' in metadata:
        _validate_interactive_guide_blocks(metadata['guide_interactive_blocks'], blocks, published)
    if published and any(block['type'] == 'image' and not block.get('src', '').strip() for block in blocks):
        raise ValueError('公開前請填寫每張圖片的網址，或移除空白圖片')
    return body


def validate_guide_article(data, instance=None):
    """One CMS record owns a new article's card, category and complete body."""
    value = lambda key, default='': data.get(key, getattr(instance, key, default))
    original_metadata = instance.metadata if getattr(instance, 'location_key', None) == 'guides.articles' else None
    incoming_metadata = value('metadata', {})
    metadata = dict(incoming_metadata)
    category = metadata.get('category', (value('tags', []) or [''])[0])
    if not isinstance(category, str) or len(category) > 60 or category.strip() == 'All':
        raise ValueError('文章分類請填寫60字內的名稱')
    metadata['category'] = category.strip()
    date = metadata.get('date', '')
    if not isinstance(date, str):
        raise ValueError('文章日期格式不正確')
    if date:
        try:
            datetime.strptime(date.replace('.', '-'), '%Y-%m-%d')
        except ValueError:
            raise ValueError('文章日期請填寫有效的年月日')
    mode = metadata.get('article_mode') or ('external' if value('link_url') and not value('body') else 'internal')
    if mode not in ('internal', 'external'):
        raise ValueError('請選擇本站文章或連結既有文章')
    metadata['article_mode'] = mode
    published = value('status', 'draft') == 'active'
    has_text = bool(value('body').strip())
    rich_text = validate_guide_block_metadata(metadata, published and mode == 'internal')
    if rich_text is not None:
        has_text = bool(rich_text.strip())
        data['body'] = rich_text
        # The published frontend falls back to body only when it has no legacy block array.
        metadata.pop('blocks', None)
    elif 'blocks' in metadata:
        blocks = metadata['blocks']
        if not isinstance(blocks, list) or len(blocks) > 500:
            raise ValueError('文章正文區塊格式不正確')
        has_text = False
        for block in blocks:
            if not isinstance(block, dict) or block.get('type') not in ('heading','paragraph','image','list'):
                raise ValueError('請使用標題、文字、圖片或條列區塊')
            if block['type'] in ('heading','paragraph'):
                if not isinstance(block.get('text',''),str):
                    raise ValueError('正文必須是文字')
                has_text = has_text or bool(block.get('text','').strip())
            elif block['type'] == 'list':
                items = block.get('items', [])
                if not isinstance(items,list) or not all(isinstance(item,str) for item in items):
                    raise ValueError('條列清單格式不正確')
                has_text = has_text or any(item.strip() for item in items)
            else:
                if not isinstance(block.get('alt',''),str):
                    raise ValueError('圖片說明必須是文字')
                if not safe_article_url(block.get('src','')):
                    raise ValueError('文章圖片請使用完整http/https網址或站內路徑')
    if 'article' in metadata:
        validate_article_metadata(metadata, published and mode == 'internal', previous_metadata=original_metadata)
        has_text = bool((rich_text or '').strip()) or bool(re.sub(r'<[^>]+>', '', metadata['article'].get('html','')).strip())
    if not safe_article_url(value('image_url')) or not safe_article_url(value('link_url')):
        raise ValueError('封面與文章連結請使用完整http/https網址或站內路徑')
    if published:
        if not value('title').strip() or not metadata['category']:
            raise ValueError('公開前請填寫文章標題並選擇分類')
        if mode == 'internal' and not has_text:
            raise ValueError('公開前請至少填寫一段文章內文')
        if mode == 'external' and not value('link_url').strip():
            raise ValueError('請填寫既有文章的連結網址')
        if mode == 'internal' and rich_text is None and any(block.get('type') == 'image' and not block.get('src','').strip() for block in metadata.get('blocks', [])):
            raise ValueError('公開前請填寫每張圖片的網址，或移除空白圖片')
    if rich_text is None and incoming_metadata == original_metadata:
        return incoming_metadata
    return metadata


def validate_offer_metadata(metadata, published, image_url=''):
    """Keep the imported layout, validating only editable block data."""
    page=metadata.get('page', {})
    blocks=metadata.get('blocks', page.get('blocks', []) if isinstance(page,dict) else [])
    if not isinstance(blocks,list) or len(blocks)>500:
        raise ValueError('優惠正文區塊格式不正確')
    if not safe_article_url(image_url):
        raise ValueError('封面圖片請使用完整http/https網址或站內路徑')
    for block in blocks:
        if not isinstance(block,dict) or block.get('type') not in ('heading','paragraph','list','image'):
            raise ValueError('請使用標題、文字、條列或圖片區塊')
        kind=block['type']
        if kind in ('heading','paragraph') and not isinstance(block.get('text',''),str):
            raise ValueError('優惠標題及段落必須是文字')
        if kind=='heading' and (type(block.get('level',2)) is not int or block.get('level',2) not in (1,2,3,4)):
            raise ValueError('標題層級請使用1至4')
        if kind=='list' and (not isinstance(block.get('items'),list) or not all(isinstance(item,str) for item in block['items'])):
            raise ValueError('條列清單請每行填寫一段文字')
        if kind=='image':
            src=block.get('src','')
            if not isinstance(block.get('alt',''),str):
                raise ValueError('圖片說明必須是文字')
            if not safe_article_url(src) or (published and not src.strip()):
                raise ValueError('公開前請填寫有效圖片網址，或移除空白圖片')
    return metadata
