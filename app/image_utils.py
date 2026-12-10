from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Tuple

_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

_SAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sniff_image_mime(data: bytes) -> Optional[str]:
    """Identify image MIME type from magic bytes. Rejects non-image or SVG payloads."""
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def sanitize_filename(filename: Optional[str], fallback_ext: str) -> str:
    """Produce a safe basename for display without path traversal characters."""
    raw_name = Path(filename).name if filename else ""
    cleaned = _SAFE_CHARS_RE.sub("_", raw_name).strip("._")
    if not cleaned:
        return f"photo{fallback_ext}"
    if "." not in cleaned:
        return f"{cleaned[:80]}{fallback_ext}"
    return cleaned[:100]


def validate_image_bytes(
    data: bytes,
    filename: Optional[str],
    max_bytes: int,
) -> Tuple[str, str, str]:
    """Validate uploaded image size and magic bytes.

    Returns (mime_type, extension, sanitized_filename) or raises ValueError.
    """
    if not data:
        raise ValueError("Uploaded file is empty.")
    if len(data) > max_bytes:
        raise ValueError(f"Uploaded file exceeds maximum allowed size of {max_bytes} bytes.")

    mime_type = sniff_image_mime(data)
    if mime_type is None:
        raise ValueError("Unsupported image format. Allowed formats: JPEG, PNG, GIF, WebP.")

    ext = _MIME_TO_EXT[mime_type]
    clean_name = sanitize_filename(filename, ext)
    return mime_type, ext, clean_name
