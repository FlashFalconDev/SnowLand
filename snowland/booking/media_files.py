import os
import re
import uuid
from contextlib import nullcontext
from io import BytesIO
from struct import Struct, unpack_from
from struct import error as StructError

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.urls import reverse
from django.utils.http import content_disposition_header
from PIL import ExifTags, Image, ImageOps, UnidentifiedImageError
from storages.backends.s3 import S3Storage


HEIC_UPLOAD_ERROR = 'HEIC 格式暫不支援，請先在手機「設定 → 相機 → 格式」改為「最相容」，或轉成 JPG 後再上傳'
ALBUM_FORMAT_ERROR = '檔案內容無效或格式不支援。照片支援 JPEG、PNG、WebP、HEIC、HEIF，影片支援 MP4、MOV、WebM'
HEIC_DECODE_ERROR = '照片格式無法讀取，請重新選擇或改用 JPEG'
HEIC_MAX_PIXELS = 40_000_000
HEIC_BRANDS = {b'heic', b'heix', b'hevc', b'hevx', b'heim', b'heis', b'hevm', b'hevs', b'mif1', b'msf1'}
MP4_BRANDS = {b'isom', b'mp41', b'mp42', b'avc1', b'dash', b'M4V ', b'MSNV', b'hvc1', b'hev1', b'F4V '}
MP4_BRANDS.update(f'iso{version}'.encode() for version in range(1, 10))


class _LocalPrivateCourseMediaStorage(FileSystemStorage):
    @property
    def base_location(self):
        return getattr(settings, 'PRIVATE_COURSE_MEDIA_ROOT', settings.BASE_DIR / 'private_course_media')

    @property
    def location(self):
        return os.path.abspath(self.base_location)


_PrivateCourseMediaBackend = (
    S3Storage if settings.SNOWLAND_PRIVATE_MEDIA_BUCKET else _LocalPrivateCourseMediaStorage
)


class PrivateCourseMediaStorage(_PrivateCourseMediaBackend):
    if settings.SNOWLAND_PRIVATE_MEDIA_BUCKET:
        bucket_name = settings.SNOWLAND_PRIVATE_MEDIA_BUCKET
        location = 'private_course_media'
        default_acl = None
        querystring_auth = True
        # Do not inherit public static-file URLs or upload ACLs.
        custom_domain = None
        object_parameters = {}
        file_overwrite = False
        region_name = os.getenv('AWS_REGION')

    def url(self, name):
        raise ValueError('課程附件必須經登入權限檢查後讀取')


def course_media_url(media):
    if not media.file:
        return media.url
    return reverse('booking:api_course_media_file_client', kwargs={
        'client_code': media.evaluation.booking.reservation.group.client.internal_code,
        'media_id': media.pk,
    })


def _album_container_extension(upload):
    header = upload.read(4096)
    upload.seek(0)
    if len(header) >= 16 and header[4:8] == b'ftyp':
        box_size = int.from_bytes(header[:4], 'big')
        if box_size < 16 or box_size % 4 or box_size > len(header):
            raise ValueError(ALBUM_FORMAT_ERROR)
        brands = {header[8:12], *(header[i:i + 4] for i in range(16, box_size, 4))}
        if brands & HEIC_BRANDS:
            return '.heic'
        if b'qt  ' in brands:
            return '.mov'
        if brands & MP4_BRANDS:
            return '.mp4'
        raise ValueError(ALBUM_FORMAT_ERROR)
    if header.startswith(b'\x1aE\xdf\xa3'):
        if b'\x42\x82\x84webm' not in header:
            raise ValueError(ALBUM_FORMAT_ERROR)
        return '.webm'
    return None


def validate_course_upload(upload, *, album=False):
    video_ext = _album_container_extension(upload) if album and upload else None
    if video_ext == '.heic':
        raise ValueError(HEIC_UPLOAD_ERROR)
    return _validate_course_media(upload, video_ext, album=album)


def _validate_course_media(upload, video_ext, *, album):
    if not upload or not upload.size:
        raise ValueError('請選擇要上傳的照片或影片')
    if not album:
        header = upload.read(32)
        upload.seek(0)
        video_ext = '.mp4' if len(header) >= 12 and header[4:8] == b'ftyp' else '.webm' if header.startswith(b'\x1aE\xdf\xa3') else None
    if video_ext:
        limit = getattr(settings, 'COURSE_MEDIA_MAX_VIDEO_BYTES', 100 * 1024 * 1024)
        if upload.size > limit:
            raise ValueError(f'影片不可超過 {limit // (1024 * 1024)} MB')
        return 'video', video_ext
    limit = getattr(settings, 'COURSE_MEDIA_MAX_PHOTO_BYTES', 20 * 1024 * 1024)
    if upload.size > limit:
        raise ValueError(f'照片不可超過 {limit // (1024 * 1024)} MB')
    try:
        image = Image.open(upload)
        extension = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}.get(image.format)
        if not extension:
            raise ValueError(ALBUM_FORMAT_ERROR if album else '照片僅支援 JPEG、PNG、WebP；影片支援 MP4／MOV、WebM')
        image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError(ALBUM_FORMAT_ERROR if album else '檔案不是有效的照片或支援的影片格式')
    finally:
        upload.seek(0)
    return 'photo', extension


def _heif_boxes(data):
    offset = 0
    while offset < len(data):
        size, kind = unpack_from('>I4s', data, offset)
        header_size = 8
        if size == 1:
            size, = unpack_from('>Q', data, offset + header_size)
            header_size = 16
        elif size == 0:
            size = len(data) - offset
        end = offset + size
        if size < header_size or end > len(data):
            raise ValueError(HEIC_DECODE_ERROR)
        yield kind, data[offset + header_size:end]
        offset = end


def _heif_primary_has_orientation(data):
    # pillow-heif 0.22 applies HEIF transforms during decode without exposing
    # them. Look up rotation/mirroring properties associated with the primary item.
    meta = next((payload for kind, payload in _heif_boxes(memoryview(data)) if kind == b'meta'), None)
    if meta is None:
        return False
    items = dict(_heif_boxes(meta[4:]))  # Skip the FullBox version and flags.
    if b'pitm' not in items or b'iprp' not in items:
        return False
    primary = items[b'pitm']
    primary_id, = unpack_from('>H' if primary[0] == 0 else '>I', primary, 4)
    properties = items[b'iprp']
    property_container = next((payload for kind, payload in _heif_boxes(properties) if kind == b'ipco'), b'')
    orientation_indexes = {
        index for index, (kind, _) in enumerate(_heif_boxes(property_container), start=1)
        if kind in (b'irot', b'imir')
    }
    if not orientation_indexes:
        return False

    for kind, entries in _heif_boxes(properties):
        if kind != b'ipma':
            continue
        item_header = Struct('>HB' if entries[0] == 0 else '>IB')
        property_index = Struct('>H' if entries[3] & 1 else '>B')
        index_mask = 0x7fff if property_index.size == 2 else 0x7f
        entry_count, = unpack_from('>I', entries, 4)
        offset = 8
        for _ in range(entry_count):
            item_id, count = item_header.unpack_from(entries, offset)
            offset += item_header.size
            end = offset + count * property_index.size
            if end > len(entries):
                raise ValueError(HEIC_DECODE_ERROR)
            if item_id == primary_id:
                if any((index & index_mask) in orientation_indexes
                       for index, in property_index.iter_unpack(entries[offset:end])):
                    return True
                break
            offset = end
    return False


def _convert_album_heic(upload):
    limit = settings.COURSE_MEDIA_MAX_PHOTO_BYTES
    if upload.size > limit:
        raise ValueError(f'照片不可超過 {limit // (1024 * 1024)} MB')
    try:
        from pillow_heif import open_heif

        data = upload.read()
        container = open_heif(data)
        primary = container[container.primary_index]
        width, height = primary.size
    except ImportError:
        raise ValueError(HEIC_UPLOAD_ERROR) from None
    except (EOFError, IndexError, OSError, RuntimeError, SyntaxError, ValueError):
        raise ValueError(HEIC_DECODE_ERROR) from None

    pixel_limit = min(HEIC_MAX_PIXELS, Image.MAX_IMAGE_PIXELS or HEIC_MAX_PIXELS)
    if width <= 0 or height <= 0 or width * height > pixel_limit:
        raise ValueError(f'照片解析度過高（上限 {pixel_limit:,} 像素），請縮小後重新上傳')

    with BytesIO() as jpeg:
        try:
            decoded = primary.to_pillow()
            del primary, container
            with decoded as image:
                orientation = image.info.get('original_orientation')
                # libheif applies container rotation/mirroring during decode. Restore
                # EXIF-only orientation, which pillow-heif resets when making the Pillow image.
                if orientation and not _heif_primary_has_orientation(data):
                    image.getexif()[ExifTags.Base.Orientation] = orientation
                ImageOps.exif_transpose(image, in_place=True)
                # Preserve color rendering while excluding EXIF, GPS, XMP and other metadata.
                icc_profile = image.info.get('icc_profile')
                image.info.clear()
                with (nullcontext(image) if image.mode == 'RGB' else image.convert('RGB')) as rgb:
                    rgb.save(jpeg, format='JPEG', quality=90, icc_profile=icc_profile)
        except (EOFError, IndexError, OSError, RuntimeError, SyntaxError, TypeError, ValueError, StructError,
                Image.DecompressionBombError):
            raise ValueError(HEIC_DECODE_ERROR) from None
        if jpeg.tell() > limit:
            raise ValueError(f'照片轉為 JPEG 後超過 {limit // (1024 * 1024)} MB，請縮小後重新上傳')
        return SimpleUploadedFile(f'{os.path.splitext(upload.name)[0]}.jpg', jpeg.getvalue(), 'image/jpeg')


def save_course_upload(evaluation, user, upload):
    from .models import CourseMedia
    media_type, extension = validate_course_upload(upload)
    media = CourseMedia(evaluation=evaluation, uploaded_by=user, media_type=media_type, is_public=False)
    try:
        media.file.save(f'{evaluation.pk}/{uuid.uuid4().hex}{extension}', upload, save=False)
        media.save()
    except Exception:
        if media.file.name:
            media.file.storage.delete(media.file.name)
        raise
    return media


def save_album_upload(booking, user, upload):
    from .models import CourseAlbumAsset

    prepared = upload
    try:
        container_extension = _album_container_extension(upload) if upload else None
        if container_extension == '.heic':
            prepared = _convert_album_heic(upload)
            media_type, extension = 'photo', '.jpg'
        else:
            media_type, extension = _validate_course_media(upload, container_extension, album=True)
    except ValueError as exc:
        if upload:
            raise ValueError(f'「{upload.name}」：{exc}') from exc
        raise
    asset = CourseAlbumAsset(booking=booking, uploaded_by=user, media_type=media_type)
    try:
        asset.file.save(f'{booking.pk}/{uuid.uuid4().hex}{extension}', prepared, save=False)
        asset.save()
    except Exception:
        if asset.file.name:
            asset.file.storage.delete(asset.file.name)
        raise
    finally:
        if prepared is not upload:
            prepared.close()
    return asset


def private_file_response(media, range_header=None, *, download_filename=None):
    content_types = {'.jpg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.mp4': 'video/mp4',
                     '.mov': 'video/quicktime', '.webm': 'video/webm'}
    extension = os.path.splitext(media.file.name)[1].lower()
    content_type = content_types.get(extension, 'application/octet-stream')
    stream = media.file.open('rb')
    size = media.file.size
    if range_header:
        match = re.fullmatch(r'bytes=(\d{0,20})-(\d{0,20})', range_header)
        start, end = 0, size - 1
        if match and any(match.groups()):
            first, last = match.groups()
            if first:
                start, end = int(first), min(int(last), size - 1) if last else size - 1
            else:
                start = max(size - int(last), 0)
        else:
            start = size
        if start > end or start >= size:
            stream.close()
            response = HttpResponse(status=416)
            response['Content-Range'] = f'bytes */{size}'
        else:
            stream.seek(start)
            class RangeReader:
                remaining = end - start + 1

                def __iter__(self):
                    return self

                def __next__(self):
                    data = stream.read(min(64 * 1024, self.remaining)) if self.remaining else b''
                    if not data:
                        self.close()
                        raise StopIteration
                    self.remaining -= len(data)
                    return data

                def close(self):
                    stream.close()

            response = StreamingHttpResponse(RangeReader(), status=206, content_type=content_type)
            response['Content-Range'] = f'bytes {start}-{end}/{size}'
            response['Content-Length'] = str(end - start + 1)
    else:
        response = FileResponse(
            stream, content_type=content_type, as_attachment=download_filename is not None,
            filename=download_filename or f'course-record{extension}',
        )
    if download_filename and response.status_code == 206:
        response['Content-Disposition'] = content_disposition_header(True, download_filename)
    response['Accept-Ranges'] = 'bytes'
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
