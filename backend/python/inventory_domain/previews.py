"""Image preview eligibility from raster headers, as in ``attachments/preview.ts``.

Names and declared media types are never trusted: only the PNG, GIF, WebP and
JPEG signatures with plausible dimensions qualify for inline display.
"""

from .errors import DomainError


# Stored size and decoded canvas size are bounded separately; header
# inspection never decodes the image.
MAX_PREVIEW_BYTES = 25 * 1024 * 1024
PREVIEW_HEADER_BYTES = 256 * 1024
MAX_PREVIEW_PIXELS = 40_000_000
MAX_PREVIEW_EDGE = 32768
# JPEG start-of-frame markers that carry the image dimensions.
JPEG_FRAMES = frozenset((0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF))


def preview_unavailable() -> DomainError:
    """Return the error for files that must not be shown inline."""
    return DomainError("attachment_preview_unavailable", "An image preview is not available for this file.")


def _jpeg_size(header: bytes) -> tuple[int, int]:
    """Walk the JPEG segments within the header up to the first frame marker."""
    def at(index: int) -> int | None:
        return header[index] if index < len(header) else None

    offset = 2
    while offset + 4 <= len(header):
        if at(offset) != 0xFF:
            break
        offset += 1
        while at(offset) == 0xFF:
            offset += 1
        marker = at(offset)
        offset += 1
        if marker is None or marker in (0xDA, 0xD9):
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if offset + 2 > len(header):
            break
        length = int.from_bytes(header[offset:offset + 2], "big")
        if length < 2 or offset + length > len(header):
            break
        if marker in JPEG_FRAMES and length >= 8:
            height = int.from_bytes(header[offset + 3:offset + 5], "big")
            width = int.from_bytes(header[offset + 5:offset + 7], "big")
            return width, height
        offset += length
    return 0, 0


def _webp_size(header: bytes) -> tuple[int, int]:
    """Read the canvas size of the lossy, lossless or extended WebP layout."""
    chunk = header[12:16]
    if chunk == b"VP8X" and int.from_bytes(header[16:20], "little") == 10:
        return 1 + int.from_bytes(header[24:27], "little"), 1 + int.from_bytes(header[27:30], "little")
    if chunk == b"VP8L" and header[20] == 0x2F:
        bits = int.from_bytes(header[21:25], "little")
        return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
    if chunk == b"VP8 " and header[23:26] == b"\x9d\x01\x2a":
        return int.from_bytes(header[26:28], "little") & 0x3FFF, int.from_bytes(header[28:30], "little") & 0x3FFF
    return 0, 0


def inspect_preview(header: bytes) -> str:
    """Return the image media type of a bounded file header.

    Args:
        header: The first bytes of the original, at most ``PREVIEW_HEADER_BYTES``.

    Returns:
        ``image/png``, ``image/gif``, ``image/webp`` or ``image/jpeg``.

    Raises:
        DomainError: ``attachment_preview_unavailable`` for other content,
            unreadable dimensions or images beyond the size limits.
    """
    media_type, width, height = "", 0, 0
    if (
        len(header) >= 33 and header[:8] == b"\x89PNG\r\n\x1a\n"
        and int.from_bytes(header[8:12], "big") == 13 and header[12:16] == b"IHDR"
    ):
        media_type = "image/png"
        width, height = int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")
    elif len(header) >= 13 and header[:6] in (b"GIF87a", b"GIF89a"):
        media_type = "image/gif"
        width, height = int.from_bytes(header[6:8], "little"), int.from_bytes(header[8:10], "little")
    elif len(header) >= 30 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        media_type = "image/webp"
        width, height = _webp_size(header)
    elif len(header) >= 4 and header[:3] == b"\xff\xd8\xff":
        media_type = "image/jpeg"
        width, height = _jpeg_size(header)
    if (
        not width or not height or width * height > MAX_PREVIEW_PIXELS
        or width > MAX_PREVIEW_EDGE or height > MAX_PREVIEW_EDGE
    ):
        raise preview_unavailable()
    return media_type
