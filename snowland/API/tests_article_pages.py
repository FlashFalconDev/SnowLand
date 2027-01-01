from copy import deepcopy
import json
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from Client.models import Client, SiteContent


class ArticlePageTests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        defaults = json.loads((Path(__file__).parents[1]/'Client/fixtures/site_content_defaults.json').read_text(encoding='utf-8'))
        original = next(row for row in defaults if row['location_key']=='guides.article-pages' and row['external_id']=='packing-checklist')
        self.row = SiteContent.objects.create(client=self.tenant, **original)
        self.original = deepcopy(self.row.metadata)
        self.api = APIClient()
        self.api.force_authenticate(User.objects.create_superuser('article-hq', password='qa-only'))
        self.url = f'/api/admin/snowland/site-content/{self.row.pk}/'

    def test_original_html_can_be_edited_without_changing_storage_or_other_metadata(self):
        metadata = deepcopy(self.original)
        metadata['article']['lead'] = '後台修改的開頭說明'
        response = self.api.patch(self.url, {'metadata':metadata}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.row.refresh_from_db()
        self.assertEqual(self.row.location_key, 'guides.article-pages')
        self.assertEqual(self.row.external_id, 'packing-checklist')
        self.assertEqual(self.row.metadata['article']['html'], self.original['article']['html'])
        public = APIClient().get('/booking/snowland/api/site-content/?location_key=guides.article-pages')
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.data[0]['metadata']['article']['lead'], '後台修改的開頭說明')
        self.assertEqual(SiteContent.objects.count(), 1)

    def test_invalid_html_images_or_structure_are_rejected_without_partial_write(self):
        variants = [None, [], {'title':{}},
                    {**self.original['article'],'heroImage':'javascript:alert(1)'},
                    {**self.original['article'],'html':'<script>alert(1)</script>'},
                    {**self.original['article'],'html':'<img src="/qa.svg" onerror="alert(1)">'},
                    {**self.original['article'],'html':'<img src="javascript:alert(1)">'},
                    {**self.original['article'],'html':'<img src="/qa.svg" srcset="javascript:alert(1) 2x">'},
                    {**self.original['article'],'html':'<a href="java&#x73;cript:alert(1)">bad</a>'},
                    {**self.original['article'],'html':'<img src="">'},
                    {**self.original['article'],'html':'<img src>'},
                    {**self.original['article'],'html':'<div style="background:url(javascript:alert(1))">x</div>'},
                    {**self.original['article'],'relatedLinks':[{'title':'bad','url':'javascript:alert(1)'}]}]
        title = self.row.title
        for article in variants:
            response = self.api.patch(self.url, {'title':'不得半寫','metadata':{'article':article}}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.row.refresh_from_db()
            self.assertEqual(self.row.title,title)
            self.assertEqual(self.row.metadata,self.original)

    def test_draft_can_be_incomplete_but_publishing_requires_content(self):
        self.assertEqual(self.api.patch(self.url, {'status':'draft','metadata':{'article':{}}}, format='json').status_code,200)
        self.assertEqual(self.api.patch(self.url, {'status':'active'}, format='json').status_code,400)

    def test_cannot_publish_unchanged_imported_html_with_missing_image_url(self):
        metadata = deepcopy(self.original)
        metadata['article']['html'] = (
            '<p>裝備清單</p><img src="/photos/helmet.jpg" alt="安全帽">'
            '<img src="" alt="雪鏡">'
        )
        draft = self.api.patch(self.url, {'status': 'draft', 'metadata': metadata}, format='json')
        self.assertEqual(draft.status_code, 200, draft.data)

        published = self.api.patch(self.url, {'status': 'active'}, format='json')
        self.assertEqual(published.status_code, 400, published.data)
        self.assertIn('第 2 張正文圖片', str(published.data['metadata']))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'draft')
        self.assertEqual(self.row.metadata, metadata)

        metadata['article']['html'] = metadata['article']['html'].replace('src=""', 'src="/photos/goggles.jpg"')
        revised = self.api.patch(self.url, {'metadata': metadata}, format='json')
        self.assertEqual(revised.status_code, 200, revised.data)
        published = self.api.patch(self.url, {'status': 'active'}, format='json')
        self.assertEqual(published.status_code, 200, published.data)

    def test_best_hokkaido_tree_runs_seed_can_be_saved_unchanged(self):
        fixtures = Path(__file__).parents[1] / 'Client/fixtures/site_content_defaults.json'
        seed = next(row for row in json.loads(fixtures.read_text(encoding='utf-8'))
                    if row.get('external_id') == 'best-hokkaido-tree-runs')
        article = SiteContent.objects.create(client=self.tenant, **seed)
        url = f'/api/admin/snowland/site-content/{article.pk}/'
        response = self.api.patch(url, seed, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        article.refresh_from_db()
        self.assertEqual(article.metadata, seed['metadata'])

    def test_unchanged_imported_html_does_not_block_title_status_and_sort(self):
        for location in ('guides.article-pages', 'guides.articles'):
            with self.subTest(location=location):
                metadata = deepcopy(self.original)
                metadata.update(category='裝備與技巧', article_mode='internal')
                metadata['article']['html'] = '<p data-original="retained">原文</p><!-- editorial note -->'
                article = SiteContent.objects.create(client=self.tenant, content_type='article', location_key=location,
                                                     title='原標題', status='draft', metadata=metadata)
                url = f'/api/admin/snowland/site-content/{article.pk}/'
                response = self.api.patch(url, {
                    'status': 'active', 'display_order': 12, 'title': '新版標題',
                }, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                metadata['article']['title'] = '新版原文標題'
                response = self.api.patch(url, {'metadata': metadata}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                changed = deepcopy(metadata)
                changed['article']['html'] += '<p>新增段落</p>'
                response = self.api.patch(url, {'metadata': changed, 'display_order': 99}, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                article.refresh_from_db()
                self.assertEqual(article.title, '新版標題')
                self.assertEqual(article.status, 'active')
                self.assertEqual(article.display_order, 12)
                self.assertEqual(article.metadata, metadata)

    def test_original_article_extensions_keep_html_and_plain_text_separate(self):
        metadata = {**self.original, 'guide_blocks': [
            {'id': 'extra', 'type': 'paragraph', 'runs': [{'text': '更新的裝備資訊', 'bold': True}]},
        ]}
        response = self.api.patch(self.url, {'metadata': metadata}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.row.refresh_from_db()
        self.assertEqual(self.row.metadata, metadata)
        self.assertEqual(self.row.body, '更新的裝備資訊')

    def test_rejects_comment_and_declaration_forms_in_imported_article(self):
        markers = (
            ('HTML comment', '<!-- editorial note -->'),
            ('alternate comment ending', '<!-- editorial note --!>'),
            ('CDATA declaration', '<![CDATA[editorial note]]>'),
        )
        for kind, marker in markers:
            with self.subTest(kind=kind):
                metadata = deepcopy(self.original)
                metadata['article']['html'] = f'<p>原文</p>{marker}<p>後續段落</p>'
                result = self.api.patch(self.url, {'metadata': metadata}, format='json')
                self.assertEqual(result.status_code, 400, result.data)
                self.assertIn('註解或宣告', str(result.data['metadata']))
                self.row.refresh_from_db()
                self.assertEqual(self.row.metadata, self.original)

    def test_foreign_tenant_and_review_only_staff_cannot_modify_article(self):
        other = Client.objects.create(name='Other',internal_code='other')
        self.assertEqual(self.api.patch(self.url.replace('/snowland/','/other/'), {'title':'bad'}, format='json').status_code,404)
        user = User.objects.create_user('review-only')
        profile=user.userprofile;profile.is_manager=True;profile.manager_client=self.tenant
        profile.admin_permissions=['reviews'];profile.save()
        self.api.force_authenticate(user)
        self.assertEqual(self.api.patch(self.url, {'title':'bad'}, format='json').status_code,403)
