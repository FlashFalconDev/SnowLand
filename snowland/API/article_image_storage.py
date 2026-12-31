"""Store public article images in a tenant-specific namespace."""
import logging
import uuid

import boto3
from django.conf import settings

from .article_image_metadata import article_image_for_upload
from .coach_photo_storage import validate_coach_photo


logger = logging.getLogger(__name__)
UPLOAD_DISABLED = '目前沒有設定文章圖片的儲存空間，請先貼上圖片網址。'


class ArticleImageUnavailable(RuntimeError):
    """A readable storage error for the article editor."""


def article_image_bucket():
    return settings.ARTICLE_IMAGE_BUCKET or settings.COACH_PHOTO_BUCKET


def upload_article_image(upload, *, tenant_id):
    bucket = article_image_bucket()
    if not bucket:
        raise ArticleImageUnavailable(UPLOAD_DISABLED)

    extension, content_type = validate_coach_photo(upload, allow_mpo=True)
    image = article_image_for_upload(upload)
    key = f'article-images/{tenant_id}/{uuid.uuid4().hex}{extension}'
    region = settings.ARTICLE_IMAGE_REGION or settings.COACH_PHOTO_REGION
    try:
        boto3.client('s3', region_name=region or None).put_object(
            Bucket=bucket,
            Key=key,
            Body=image,
            ContentType=content_type,
            CacheControl='public, max-age=31536000',
        )
    except Exception as exc:
        logger.exception('Article image upload failed for tenant %s', tenant_id)
        raise ArticleImageUnavailable('圖片上傳失敗，請稍後重試，或先貼上圖片網址。') from exc

    host = f'{bucket}.s3.{region}.amazonaws.com' if region else f'{bucket}.s3.amazonaws.com'
    coach_base = settings.COACH_PHOTO_PUBLIC_BASE_URL if not settings.ARTICLE_IMAGE_BUCKET else ''
    base = settings.ARTICLE_IMAGE_PUBLIC_BASE_URL or coach_base or f'https://{host}'
    return f'{base.rstrip("/")}/{key}'
