"""Image format signatures shared by ``view_image`` and the inbound file channels."""

from __future__ import annotations

from pathlib import Path

# The file extension that names each format ``detect_image_mime`` recognizes.
IMAGE_MIME_TO_EXTENSION = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

# Every extension ``view_image`` accepts, mapped to the format its name claims.
IMAGE_EXTENSION_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def detect_image_mime(data: bytes) -> str | None:
    """Return the MIME type of the image format *data* starts with, else ``None``.

    Only the leading bytes decide, so a file that carries a known signature is
    reported as that format whether or not the rest of it is valid.
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def match_image_extension(filename: str, mime_type: str) -> str:
    """Return *filename* with a final extension that agrees with *mime_type*.

    A final extension that already names *mime_type* keeps its spelling and
    case (``photo.JPEG``), a missing one is appended, and any other final
    extension is replaced. ``view_image`` refuses a file whose extension
    disagrees with its contents, so both sides have to match.
    """
    extension = IMAGE_MIME_TO_EXTENSION.get(mime_type)
    if extension is None:
        return filename
    suffix = Path(filename).suffix
    if IMAGE_EXTENSION_TO_MIME.get(suffix.lower()) == mime_type:
        return filename
    if suffix:
        filename = filename[: -len(suffix)]
    return f"{filename}{extension}"
