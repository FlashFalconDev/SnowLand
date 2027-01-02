from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from Client.models import Client, SiteContent


class FaqCategoryTests(TestCase):
    section_url = '/api/admin/snowland/site-content/'
    public_url = '/booking/snowland/api/site-content/?location_key=guides.faq'

    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        self.other = Client.objects.create(name='Other School', internal_code='other')
        self.user = User.objects.create_user('faq-editor')
        self.profile = self.user.userprofile
        self.profile.is_manager = True
        self.profile.manager_client = self.tenant
        self.profile.role = 'web_editor'
        self.profile.admin_permissions = ['site_guides']
        self.profile.save()
        self.admin = APIClient()
        self.admin.force_authenticate(self.user)
        self.public = APIClient()

    def create_faq(self, **overrides):
        fields = {
            'client': self.tenant,
            'location_key': 'guides.faq',
            'content_type': 'faq',
            'title': '示範問答',
            'status': 'active',
        }
        return SiteContent.objects.create(**{**fields, **overrides})

    def test_editor_can_create_recategorize_and_reload_faq(self):
        metadata = {'section': '行前準備', 'answer_html': '<p>原有答案</p>'}
        response = self.admin.post(self.section_url, {
            'location_key': 'guides.faq', 'content_type': 'faq', 'title': '示範問答',
            'metadata': metadata, 'body': '原有正文', 'status': 'active',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        row_id = response.data['data']['id']
        url = f'{self.section_url}{row_id}/'
        for section in ('雪場選擇', '親子課程', '預訂課程時'):
            with self.subTest(section=section):
                changed = {**metadata, 'section': section}
                response = self.admin.patch(url, {'metadata': changed}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                saved = self.admin.get(url).data
                self.assertEqual(saved['metadata'], changed)
                self.assertEqual(saved['body'], '原有正文')
                self.assertEqual(self.public.get(self.public_url).data[0]['metadata'], changed)

    def test_legacy_tag_sections_unclassified_and_draft_remain_compatible(self):
        tag_only = self.create_faq(tags=['上課期間'], body='舊答案')
        unclassified = self.create_faq(title='舊未分類問答', body='需要補分類')
        self.create_faq(status='draft', metadata={'section': '親子課程'})
        self.create_faq(client=self.other, metadata={'section': '行前準備'})

        response = self.admin.patch(f'{self.section_url}{unclassified.pk}/', {
            'title': '改標題但未分類',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        rows = {row['id']: row for row in self.public.get(self.public_url).data}
        self.assertEqual(set(rows), {tag_only.pk, unclassified.pk})
        self.assertEqual(rows[tag_only.pk]['tags'], ['上課期間'])
        self.assertEqual(rows[tag_only.pk]['body'], '舊答案')
        self.assertEqual(rows[unclassified.pk]['metadata'], {})

    def test_permission_and_tenant_scope(self):
        own = self.create_faq()
        foreign = self.create_faq(client=self.other)
        payload = {'metadata': {'section': '親子課程'}}
        self.assertEqual(self.admin.patch(f'{self.section_url}{foreign.pk}/', payload, format='json').status_code, 404)
        other_url = self.section_url.replace('/snowland/', '/other/')
        self.assertEqual(self.admin.get(other_url).status_code, 403)
        self.profile.admin_permissions = ['analytics']
        self.profile.save()
        self.assertEqual(self.admin.patch(f'{self.section_url}{own.pk}/', payload, format='json').status_code, 403)
        self.assertEqual(self.admin.post(self.section_url, {
            **payload, 'location_key': 'guides.faq', 'content_type': 'faq', 'title': '不應新增',
        }, format='json').status_code, 403)
        own.refresh_from_db()
        foreign.refresh_from_db()
        self.assertEqual(own.metadata, {})
        self.assertEqual(foreign.metadata, {})
