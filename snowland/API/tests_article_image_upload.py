from io import BytesIO
from unittest.mock import patch

from botocore.exceptions import ClientError
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image, ImageOps
from PIL.PngImagePlugin import PngInfo
from PIL.TiffImagePlugin import IFDRational
from rest_framework.test import APIClient

from API.coach_photo_storage import CoachPhotoError, validate_coach_photo
from Client.models import Client, SiteContent
from Control.models import TenantStaffMembership


@override_settings(ARTICLE_IMAGE_BUCKET='article-test', COACH_PHOTO_BUCKET='coach-test',
                   ARTICLE_IMAGE_REGION='ap-northeast-1', ARTICLE_IMAGE_PUBLIC_BASE_URL='',
                   COACH_PHOTO_MAX_BYTES=5 * 1024 * 1024)
class ArticleImageUploadTests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        self.other = Client.objects.create(name='Other', internal_code='other')
        self.api = APIClient()
        self.login_as_editor('site_guides')
        self.config_url = '/api/admin/snowland/site-content/article-image-config/'
        self.upload_url = '/api/admin/snowland/site-content/upload-article-image/'

    def login_as_editor(self, permission):
        user = User.objects.create_user(f'article-{permission}')
        TenantStaffMembership.objects.create(user=user, client=self.tenant, is_manager=True,
                                             role='web_editor', all_campuses=True, admin_permissions=[permission])
        self.api.force_authenticate(user)

    def picture(self, kind='PNG'):
        buffer = BytesIO()
        Image.new('RGB', (12, 12)).save(buffer, kind)
        return SimpleUploadedFile('wrong-extension.txt', buffer.getvalue(), 'text/plain')

    @patch('API.article_image_storage.boto3.client')
    def test_images_use_detected_type_and_tenant_key_without_writing_article(self, s3):
        def check_body(**put):
            self.assertEqual(put['Body'].tell(), 0)

        s3.return_value.put_object.side_effect = check_body
        for kind, suffix, content_type in [('PNG', 'png', 'image/png'), ('WEBP', 'webp', 'image/webp'), ('JPEG', 'jpg', 'image/jpeg')]:
            with self.subTest(kind=kind):
                response = self.api.post(self.upload_url, {'image': self.picture(kind), 'tenant_id': self.other.pk}, format='multipart')
                self.assertEqual(response.status_code, 200, response.data)
                put = s3.return_value.put_object.call_args.kwargs
                self.assertEqual(put['Bucket'], 'article-test')
                self.assertEqual(put['ContentType'], content_type)
                self.assertRegex(put['Key'], rf'^article-images/{self.tenant.pk}/[a-f0-9]{{32}}\.{suffix}$')
                self.assertEqual(response.data['data']['url'], f'https://article-test.s3.ap-northeast-1.amazonaws.com/{put["Key"]}')
        self.assertFalse(SiteContent.objects.exists())

    @patch('API.article_image_storage.boto3.client')
    def test_article_upload_removes_gps_and_keeps_orientation_and_pixels(self, s3):
        exif = Image.Exif()
        exif[274] = 6
        exif[34853] = {1: 'N', 2: (IFDRational(25), IFDRational(0), IFDRational(0))}
        png_info = PngInfo()
        png_info.add_text('Location', 'private-photo-location')
        photo = Image.new('RGB', (12, 6), 'orange')
        for kind, options in (
            ('JPEG', {'progressive': True, 'comment': b'private-photo-location'}),
            ('PNG', {'pnginfo': png_info}),
            ('WEBP', {'xmp': b'<description>private-photo-location</description>'}),
        ):
            with self.subTest(kind=kind):
                original_bytes = BytesIO()
                photo.save(original_bytes, kind, exif=exif, **options)
                original = Image.open(original_bytes)
                self.assertIn(34853, original.getexif())
                self.assertIn(b'private-photo-location', original_bytes.getvalue())
                response = self.api.post(self.upload_url, {
                    'image': SimpleUploadedFile('photo', original_bytes.getvalue()),
                }, format='multipart')
                self.assertEqual(response.status_code, 200, response.data)
                uploaded_bytes = s3.return_value.put_object.call_args.kwargs['Body']
                self.assertNotIn(b'private-photo-location', uploaded_bytes.getvalue())
                uploaded = Image.open(uploaded_bytes)
                self.assertEqual(dict(uploaded.getexif()), {274: 6})
                displayed = ImageOps.exif_transpose(uploaded)
                self.assertEqual(displayed.size, (6, 12))
                self.assertEqual(displayed.tobytes(), ImageOps.exif_transpose(original).tobytes())

    @patch('API.article_image_storage.boto3.client')
    def test_mpo_article_upload_keeps_only_the_primary_jpeg_and_strips_gps(self, s3):
        primary = Image.new('RGB', (12, 6), 'orange')
        extra = Image.new('RGB', (12, 6), 'blue')
        exif = Image.Exif()
        exif[274] = 6
        exif[34853] = {1: 'N', 2: (IFDRational(25), IFDRational(0), IFDRational(0))}
        contents = BytesIO()
        primary.save(contents, 'MPO', save_all=True, append_images=[extra], exif=exif)
        photo = Image.open(contents)
        self.assertEqual(photo.format, 'MPO')
        self.assertEqual(photo.n_frames, 2)
        self.assertIn(34853, photo.getexif())
        expected = ImageOps.exif_transpose(photo).tobytes()

        upload = SimpleUploadedFile('phone.jpg', contents.getvalue(), 'image/jpeg')
        with self.assertRaises(CoachPhotoError):
            validate_coach_photo(upload)
        response = self.api.post(self.upload_url, {'image': upload}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        put = s3.return_value.put_object.call_args.kwargs
        self.assertEqual(put['ContentType'], 'image/jpeg')
        self.assertTrue(put['Key'].endswith('.jpg'))
        self.assertNotIn(b'MPF\0', put['Body'].getvalue())
        saved = Image.open(put['Body'])
        self.assertEqual(saved.format, 'JPEG')
        self.assertEqual(dict(saved.getexif()), {274: 6})
        self.assertEqual(ImageOps.exif_transpose(saved).tobytes(), expected)

    @patch('API.article_image_storage.boto3.client')
    def test_preserves_animated_png_and_webp_frames(self, s3):
        for kind in ('PNG', 'WEBP'):
            with self.subTest(kind=kind):
                original_bytes = BytesIO()
                frame = Image.new('RGBA', (12, 6), 'red')
                frame.save(original_bytes, kind, save_all=True, duration=[130, 240], loop=2,
                           append_images=[Image.new('RGBA', (12, 6), 'blue')])
                response = self.api.post(self.upload_url, {
                    'image': SimpleUploadedFile('animation', original_bytes.getvalue()),
                }, format='multipart')
                self.assertEqual(response.status_code, 200, response.data)
                uploaded = Image.open(s3.return_value.put_object.call_args.kwargs['Body'])
                original = Image.open(original_bytes)
                self.assertEqual(uploaded.n_frames, 2)
                self.assertEqual(uploaded.info['loop'], original.info['loop'])
                for index in range(uploaded.n_frames):
                    uploaded.seek(index)
                    original.seek(index)
                    self.assertEqual(uploaded.tobytes(), original.tobytes())
                    self.assertEqual(uploaded.info['duration'], original.info['duration'])

    @patch('API.article_image_storage.boto3.client')
    def test_unrelated_permissions_and_foreign_tenants_cannot_upload(self, s3):
        self.assertEqual(self.api.get(self.config_url).status_code, 200)
        foreign = self.api.post(self.upload_url.replace('/snowland/', '/other/'), {'image': self.picture()}, format='multipart')
        self.assertEqual(foreign.status_code, 403, foreign.data)
        self.login_as_editor('site_coaches')
        self.assertEqual(self.api.get(self.config_url).status_code, 403)
        self.assertEqual(self.api.post(self.upload_url, {'image': self.picture()}, format='multipart').status_code, 403)
        s3.assert_not_called()

    @patch('API.article_image_storage.boto3.client')
    def test_rejects_missing_bogus_unsupported_truncated_and_oversize_images(self, s3):
        invalid = [None, SimpleUploadedFile('fake.png', b'<svg/>', 'image/png'), self.picture('GIF'),
                   SimpleUploadedFile('truncated.png', self.picture().read()[:60], 'image/png'),
                   SimpleUploadedFile('huge.jpg', b'0' * (5 * 1024 * 1024 + 1), 'image/jpeg')]
        for image in invalid:
            response = self.api.post(self.upload_url, {'image': image} if image else {}, format='multipart')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertTrue(response.data['msg'])
        s3.assert_not_called()

    @override_settings(ARTICLE_IMAGE_BUCKET='', ARTICLE_IMAGE_PUBLIC_BASE_URL='https://cdn.example.test/images/',
                       COACH_PHOTO_PREFIX='coach-photos', COACH_PHOTO_MAX_BYTES=1024 * 1024)
    @patch('API.article_image_storage.boto3.client')
    def test_bucket_fallback_uses_dedicated_key_and_optional_public_base(self, s3):
        self.assertEqual(self.api.get(self.config_url).data['data']['max_bytes'], 1024 * 1024)
        response = self.api.post(self.upload_url, {'image': self.picture()}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        put = s3.return_value.put_object.call_args.kwargs
        self.assertEqual(put['Bucket'], 'coach-test')
        self.assertTrue(put['Key'].startswith(f'article-images/{self.tenant.pk}/'))
        self.assertEqual(response.data['data']['url'], f'https://cdn.example.test/images/{put["Key"]}')

    @override_settings(ARTICLE_IMAGE_BUCKET='', COACH_PHOTO_PUBLIC_BASE_URL='https://existing-cdn.example.test')
    @patch('API.article_image_storage.boto3.client')
    def test_bucket_fallback_uses_existing_public_origin_when_article_base_is_empty(self, s3):
        response = self.api.post(self.upload_url, {'image': self.picture()}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        key = s3.return_value.put_object.call_args.kwargs['Key']
        self.assertEqual(response.data['data']['url'], f'https://existing-cdn.example.test/{key}')

    @override_settings(ARTICLE_IMAGE_BUCKET='', COACH_PHOTO_BUCKET='')
    @patch('API.article_image_storage.boto3.client')
    def test_unconfigured_upload_leaves_manual_urls_working(self, s3):
        config = self.api.get(self.config_url).data['data']
        self.assertFalse(config['enabled'])
        self.assertIn('貼上圖片網址', config['message'])
        response = self.api.post(self.upload_url, {'image': self.picture()}, format='multipart')
        self.assertEqual(response.status_code, 503, response.data)
        self.assertIn('貼上圖片網址', response.data['msg'])
        s3.assert_not_called()
        manual = self.api.post('/api/admin/snowland/site-content/', {
            'location_key': 'guides.articles', 'content_type': 'article', 'image_url': 'https://example.test/cover.png',
            'metadata': {'guide_blocks': [{'id': 'image', 'type': 'image', 'src': '/inside.png'}]},
        }, format='json')
        self.assertEqual(manual.status_code, 201, manual.data)

    @patch('API.article_image_storage.boto3.client')
    def test_storage_failure_explains_how_to_continue(self, s3):
        s3.return_value.put_object.side_effect = ClientError({'Error': {'Code': 'AccessDenied'}}, 'PutObject')
        with self.assertLogs('API.article_image_storage', level='ERROR'):
            response = self.api.post(self.upload_url, {'image': self.picture()}, format='multipart')
        self.assertEqual(response.status_code, 503, response.data)
        self.assertIn('貼上圖片網址', response.data['msg'])
        self.assertNotIn('AccessDenied', response.data['msg'])
