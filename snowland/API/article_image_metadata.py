"""Remove private metadata while keeping the encoded article image and its orientation."""
from io import BytesIO
from struct import error as StructError, pack, unpack_from
from zlib import crc32

from PIL import Image

from .coach_photo_storage import CoachPhotoError


PNG_CHUNKS = {
    b'IHDR', b'PLTE', b'IDAT', b'IEND', b'tRNS', b'cHRM', b'gAMA', b'iCCP',
    b'sBIT', b'sRGB', b'pHYs', b'bKGD', b'cICP', b'mDCv', b'cLLi',
    b'acTL', b'fcTL', b'fdAT',
}
WEBP_CHUNKS = {b'VP8 ', b'VP8L', b'ALPH', b'ICCP', b'ANIM', b'ANMF'}


def _jpeg_without_metadata(data, exif):
    parts = [data[:2]]
    if exif:
        parts.append(b'\xff\xe1' + pack('>H', len(exif) + 2) + exif)
    start = offset = 2
    while (marker := data.find(b'\xff', offset)) != -1:
        offset = marker + 1
        while offset < len(data) and data[offset] == 0xff:
            offset += 1
        if offset == len(data):
            break
        kind = data[offset]
        offset += 1
        if kind == 0xd9:
            parts.append(data[start:offset])
            return b''.join(parts)
        if kind in (0x00, 0x01) or 0xd0 <= kind <= 0xd7:
            continue
        size = unpack_from('>H', data, offset)[0]
        end = offset + size
        if size < 2 or end > len(data):
            break
        keep_app = (
            (kind == 0xe0 and data.startswith(b'JFIF\0', offset + 2, end))
            or (kind == 0xe2 and data.startswith(b'ICC_PROFILE\0', offset + 2, end))
            or (kind == 0xee and data.startswith(b'Adobe', offset + 2, end))
        )
        if kind == 0xfe or (0xe0 <= kind <= 0xef and not keep_app):
            parts.append(data[start:marker])
            start = end
        offset = end
    raise ValueError('Incomplete JPEG')


def _png_without_metadata(data, exif):
    parts = [data[:8]]
    offset = 8
    while offset + 12 <= len(data):
        size, kind = unpack_from('>I4s', data, offset)
        end = offset + 12 + size
        if end > len(data):
            break
        if kind in PNG_CHUNKS:
            parts.append(data[offset:end])
        if kind == b'IHDR' and exif:
            chunk = b'eXIf' + exif
            parts.append(pack('>I', len(exif)) + chunk + pack('>I', crc32(chunk)))
        if kind == b'IEND':
            return b''.join(parts)
        offset = end
    raise ValueError('Incomplete PNG')


def _webp_chunk(kind, payload):
    return pack('<4sI', kind, len(payload)) + payload + (b'\0' if len(payload) % 2 else b'')


def _webp_without_metadata(data, exif):
    parts = []
    offset = 12
    limit = unpack_from('<I', data, 4)[0] + 8
    if limit > len(data):
        raise ValueError('Incomplete WebP')
    while offset + 8 <= limit:
        kind, length = unpack_from('<4sI', data, offset)
        end = offset + 8 + length + length % 2
        if end > limit:
            raise ValueError('Incomplete WebP chunk')
        if kind == b'VP8X':
            payload = data[offset + 8:offset + 8 + length]
            # Clear EXIF and XMP flags before describing the new metadata.
            flags = (payload[0] & ~0x0c) | (0x08 if exif else 0)
            parts.append(_webp_chunk(kind, bytes([flags]) + payload[1:]))
        elif kind in WEBP_CHUNKS:
            parts.append(data[offset:end])
        offset = end
    if exif:
        parts.append(_webp_chunk(b'EXIF', exif))
    return b'RIFF' + pack('<I', 4 + sum(map(len, parts))) + b'WEBP' + b''.join(parts)


def article_image_for_upload(upload):
    data = upload.read()
    try:
        with Image.open(BytesIO(data)) as image:
            orientation = image.getexif().get(274)
            exif = Image.Exif()
            if isinstance(orientation, int) and 1 <= orientation <= 8:
                exif[274] = orientation
            exif_bytes = exif.tobytes() if exif else b''
            if image.format in ('JPEG', 'MPO'):
                # The first JPEG stream is the MPO primary image.
                cleaned = _jpeg_without_metadata(data, exif_bytes)
            elif image.format == 'PNG':
                cleaned = _png_without_metadata(data, exif_bytes[6:])
            else:
                cleaned = _webp_without_metadata(data, exif_bytes[6:])
    except (OSError, SyntaxError, ValueError, IndexError, StructError) as exc:
        raise CoachPhotoError('無法處理這張照片，請另存成新的照片檔後再試') from exc
    return BytesIO(cleaned)
