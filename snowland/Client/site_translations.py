from copy import deepcopy
from html import escape
from html.parser import HTMLParser
import re
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from .recruitment_models import RecruitmentForm
from .translation_models import SiteTranslation


LANGUAGES = ('zh-Hant', 'en', 'ja')
INTERFACE_SCOPES = ('ui', 'navigation')
CONTENT_KINDS = ('article', 'page', 'faq')
COURSES = {
    'category': (CourseCategory, 'client'),
    'type': (CourseType, 'category__client'),
    'template': (CourseTemplate, 'course_type__category__client'),
}
CONTENT_FIELDS = {'title': '標題', 'subtitle': '副標題', 'summary': '摘要', 'body': '正文'}


def course_rows(client, kind):
    model, owner = COURSES[kind]
    return model.objects.filter(**{owner: client})


def editable_content(query):
    return query.filter(content_type__in=CONTENT_KINDS).exclude(
        location_key__in=('membership.waiver', 'membership.insurance-notice', 'membership.assessment-rubric'),
    ).exclude(location_key__startswith='policy.').exclude(location_key__startswith='internal.')


def entries_for(client, scope):
    return SiteTranslation.objects.filter(client=client, scope=scope).values_list('entries', flat=True).first() or {}


def translated(entries, key, source, locale):
    row = entries.get(key, {})
    return (row.get('values', {}).get(locale) or source) if row.get('source') == source else source


class ArticleText(HTMLParser):
    """Index visible text, then escape replacements before restoring the source markup."""

    def __init__(self, visit, prefix='article.html'):
        super().__init__(convert_charrefs=True)
        self.visit = visit
        self.parts = []
        self.index = 0
        self.prefix = prefix

    def handle_starttag(self, tag, attrs):
        self.parts.append(self.get_starttag_text())

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        self.parts.append(f'</{tag}>')

    def handle_data(self, text):
        source = text.strip()
        if source:
            self.index += 1
            key = f'{self.prefix}.{self.index}'
            edited = self.visit(key, f'原版文章文字 {self.index}', source)
            offset = len(text) - len(text.lstrip())
            text = text[:offset] + edited + text[offset + len(source):]
        self.parts.append(escape(text, quote=False))


def content_text(row, visit, *, include_body=True):
    """Walk the same fields for the Console and the public response."""
    def field(parent, name, path, label):
        value = parent.get(name)
        if isinstance(value, str) and value.strip():
            parent[name] = visit(path, label, value)

    def text_lines(parent, name, path, label):
        source = parent.get(name)
        if not isinstance(source, str):
            return
        parts = source.splitlines(keepends=True)
        for index, line in enumerate(parts, 1):
            text = line.rstrip('\r\n')
            if text.strip():
                parts[index - 1] = visit(f'{path}.{index}', f'{label} {index}', text) + line[len(text):]
        parent[name] = ''.join(parts)

    def blocks(values, prefix):
        if not isinstance(values, list):
            return
        for index, item in enumerate(values, 1):
            if not isinstance(item, dict):
                continue
            base = f'{prefix}.{index}'
            kind = {'heading': '標題', 'paragraph': '段落', 'image': '圖片說明', 'list': '清單'}.get(item.get('type'), '區塊')
            text_lines(item, 'text', base + '.text', f'{kind} {index}')
            field(item, 'alt', base + '.alt', f'圖片說明 {index}')
            items = item.get('items')
            if isinstance(items, list):
                for position, source in enumerate(items):
                    if isinstance(source, str) and source.strip():
                        items[position] = visit(f'{base}.items.{position}', f'清單 {index} · 項目 {position + 1}', source)

    def formatted_runs(values, path, label, legacy_key=None, legacy_lines=True):
        if not isinstance(values, list) or not values:
            return
        if not all(isinstance(run, dict) and isinstance(run.get('text'), str) for run in values):
            return
        legacy_source = None
        if legacy_key:
            legacy_source = ''.join(run['text'] for run in values)
            legacy_translation = {'text': legacy_source}
            legacy_field = text_lines if legacy_lines else field
            legacy_field(legacy_translation, 'text', legacy_key, label)
            if len(values) == 1:
                values[0]['text'] = legacy_translation['text']
                return
        changed = False
        for index, run in enumerate(values, 1):
            source = run['text']
            text_lines(run, 'text', f'{path}.{index}', f'{label} · 文字 {index}')
            changed |= run['text'] != source
        if legacy_key and not changed and legacy_translation['text'] != legacy_source:
            # A previous whole-line translation can still be displayed when the source
            # was only split by adding formatting. Segment translations take precedence.
            values[:] = [{'text': legacy_translation['text']}]

    def formatted_list(entries, path, label, legacy_base=None):
        if not isinstance(entries, list):
            return
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            item_key = f'{path}.{index}'
            old_key = f'{legacy_base}.items.{index}' if legacy_base else None
            formatted_runs(entry.get('runs'), item_key + '.runs', f'{label} · 項目 {index + 1}', old_key, legacy_lines=False)
            groups = entry.get('lists')
            if isinstance(groups, list):
                for group, nested in enumerate(groups, 1):
                    if isinstance(nested, dict):
                        formatted_list(nested.get('entries'), f'{item_key}.lists.{group}', label)

    def formatted_blocks(values, layouts):
        if not isinstance(values, list):
            return
        labels = {'heading': '標題', 'paragraph': '段落', 'highlight': '重點段落', 'image': '圖片', 'list': '清單', 'table': '表格'}
        for index, item in enumerate(values, 1):
            if not isinstance(item, dict) or not isinstance(item.get('type'), str) or item['type'] not in labels:
                continue
            block_id = item.get('id') if isinstance(item.get('id'), str) else str(index)
            path = f'guide.blocks.{block_id}'
            match = re.fullmatch(r'legacy-(\d{1,3})', block_id)
            legacy_base = f'blocks.{int(match[1]) + 1}' if match else None
            kind = item['type']
            label = f'{labels[kind]} {index}'
            if kind == 'image':
                alt_source = item.get('alt')
                field(item, 'alt', f'{legacy_base or path}.alt', f'{label} · 替代文字')
                caption_source = item.get('caption')
                field(item, 'caption', f'{path}.caption', f'{label} · 圖說')
                if legacy_base and caption_source and caption_source == alt_source == item.get('caption'):
                    item['caption'] = item.get('alt')
            elif kind == 'list':
                formatted_list(item.get('entries'), path + '.entries', label, legacy_base)
            elif kind == 'table':
                rows = item.get('rows')
                if isinstance(rows, list):
                    for row_index, cells in enumerate(rows, 1):
                        if isinstance(cells, list):
                            for column, cell in enumerate(cells, 1):
                                formatted_runs(cell, f'{path}.rows.{row_index}.{column}', f'{label} · 第 {row_index} 列第 {column} 欄')
            else:
                layout = layouts.get(block_id) if isinstance(layouts, dict) else None
                if isinstance(layout, dict) and layout.get('type') == 'coupon':
                    runs = item.get('runs')
                    if isinstance(runs, list) and len(runs) == 3 and isinstance(runs[2], dict):
                        field(runs[2], 'text', path + '.coupon.description', f'優惠碼 {index} · 說明')
                    continue
                old_key = 'body' if block_id == 'legacy-body' else f'{legacy_base}.text' if legacy_base else None
                if isinstance(layout, dict) and layout.get('type') == 'faq':
                    old_key = None
                    label = f'常見問題 {index}'
                formatted_runs(item.get('runs'), path + '.runs', label, old_key)

    result = deepcopy(row)
    for key, label in CONTENT_FIELDS.items():
        if key == 'body':
            if include_body:
                text_lines(result, key, key, label)
        else:
            field(result, key, key, label)
    metadata = result.get('metadata')
    if not isinstance(metadata, dict):
        return result

    if include_body:
        if 'guide_blocks' in metadata:
            formatted_blocks(metadata['guide_blocks'], metadata.get('guide_interactive_blocks'))
            field(metadata, 'cover_caption', 'guide.cover_caption', '封面圖說')
        else:
            blocks(metadata.get('blocks'), 'blocks')
        if isinstance(metadata.get('answer_html'), str):
            parser = ArticleText(visit, 'faq.answer')
            parser.feed(metadata['answer_html'])
            parser.close()
            metadata['answer_html'] = ''.join(parser.parts)
    field(metadata, 'question', 'faq.question', '問題')
    page = metadata.get('page')
    if isinstance(page, dict):
        for key in ('title', 'subtitle', 'summary'):
            field(page, key, f'page.{key}', '頁面' + CONTENT_FIELDS[key])
        if include_body:
            blocks(page.get('blocks'), 'page.blocks')
    layout = metadata.get('layout')
    if isinstance(layout, dict) and layout.get('page_key') in ('about', 'join-us') and isinstance(layout.get('values'), dict):
        from .about_pages import about_schema
        for section in about_schema(layout['page_key'])['sections']:
            for entry in section['fields']:
                if entry['kind'] == 'text':
                    key = entry['key']
                    text_lines(layout['values'], key, f'layout.{key}', entry['label'])
    article = metadata.get('article')
    if isinstance(article, dict):
        for key, label in (('title', '原版標題'), ('excerpt', '原版摘要'), ('description', '原版說明')):
            field(article, key, f'article.{key}', label)
        if include_body and isinstance(article.get('html'), str):
            parser = ArticleText(visit)
            parser.feed(article['html'])
            parser.close()
            article['html'] = ''.join(parser.parts)
        links = article.get('relatedLinks')
        if include_body and isinstance(links, list):
            for index, link in enumerate(links, 1):
                if isinstance(link, dict):
                    field(link, 'title', f'article.link.{index}', f'相關連結 {index}')
    return result


def recruitment_text(fields):
    for question in fields:
        key = question['id']
        yield f'{key}.label', '題目', question['label']
        for index, value in enumerate(question.get('options', [])):
            yield f'{key}.option.{index}', f'{question["label"]} · 選項 {index + 1}', value


def localize_content_rows(rows, client, locale, *, include_body=True):
    if locale not in LANGUAGES or not rows:
        return rows
    scopes = [f'content:{row["id"]}' for row in rows if row['content_type'] in CONTENT_KINDS and
              not row['location_key'].startswith('policy.') and row['location_key'] != 'membership.waiver']
    configured = dict(SiteTranslation.objects.filter(client=client, scope__in=scopes).values_list('scope', 'entries'))
    return [
        content_text(row, lambda key, _label, source: translated(entries, key, source, locale), include_body=include_body)
        if (entries := configured.get(f'content:{row["id"]}')) else row
        for row in rows
    ]


def public_translation_scopes(client):
    saved = dict(SiteTranslation.objects.filter(client=client).exclude(scope__startswith='content:').values_list('scope', 'entries'))
    result = {scope: saved[scope] for scope in INTERFACE_SCOPES if scope in saved}
    if 'recruitment' in saved:
        fields = RecruitmentForm.objects.filter(client=client, enabled=True).values_list('fields', flat=True).first()
        if fields:
            entries = saved['recruitment']
            result['recruitment'] = {key: entries[key] for key, _, source in recruitment_text(fields)
                                     if key in entries and entries[key].get('source') == source}
    for kind in COURSES:
        prefix = kind + ':'
        ids = [int(key[len(prefix):]) for key in saved if key.startswith(prefix)]
        if not ids:
            continue
        rows = course_rows(client, kind).filter(pk__in=ids)
        if kind == 'template':
            rows = rows.filter(is_active=True)
        for row_id, name in rows.values_list('pk', 'name'):
            key = f'{prefix}{row_id}'
            entry = saved[key].get('name')
            if entry and entry.get('source') == name:
                result[key] = {'name': entry}
    return result
