"""Turn any accepted upload into the smallest input the AI can read accurately.

- JPG / PNG / WEBP / TIFF  -> fix rotation, resize to MAX_IMAGE_SIDE, compress to JPEG
- Digital PDF (text layer) -> send the text only: no image tokens at all
- Scanned PDF              -> render page 1 straight at the target size, then as above
"""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from ..config import settings

# Refuse absurdly large images (decompression bombs). Pillow raises an error only above
# 2x this value (it just warns below that), so this caps images at 80M pixels.
Image.MAX_IMAGE_PIXELS = 40_000_000

# Detected from the file's first bytes, not trusted from the file name.
KIND_BY_MAGIC = (
    (b"\xff\xd8\xff", "jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"%PDF-", "pdf"),
    (b"II*\x00", "tiff"),
    (b"MM\x00*", "tiff"),
)
MIME = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "pdf": "application/pdf", "tiff": "image/tiff"}
EXT = {"jpeg": "jpg", "png": "png", "webp": "webp", "pdf": "pdf", "tiff": "tiff"}
ACCEPTED_LABEL = "JPG, PNG, WEBP, PDF or TIFF"


class FileRejected(Exception):
    """The file cannot be processed; the message is shown to the user."""


@dataclass
class PreparedInput:
    input_kind: str            # image | tiff | scanned_pdf | digital_pdf
    jpeg: bytes | None         # what is sent to the AI (and shown as preview)
    text: str | None           # for digital PDFs: text sent instead of an image
    preview_jpeg: bytes        # always set, for the UI
    note: str | None = None    # e.g. "PDF has 3 pages; page 1 used"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def detect_kind(data: bytes) -> str:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    for magic, kind in KIND_BY_MAGIC:
        if data.startswith(magic):
            return kind
    raise FileRejected(f"Unsupported file type. Please upload {ACCEPTED_LABEL}.")


def validate_upload(data: bytes) -> str:
    if not data:
        raise FileRejected("The file is empty.")
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise FileRejected(f"File is larger than {settings.max_upload_mb} MB.")
    return detect_kind(data)


def _to_jpeg(img: Image.Image) -> bytes:
    img = ImageOps.exif_transpose(img)  # phone photos: apply the EXIF rotation
    if img.mode not in ("RGB", "L"):
        # Flatten transparency onto white, otherwise transparent areas turn black.
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            background = Image.new("RGB", img.size, "white")
            background.paste(img, mask=img.getchannel("A"))
            img = background
        else:
            img = img.convert("RGB")
    img.thumbnail((settings.max_image_side, settings.max_image_side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=settings.jpeg_quality, optimize=True)
    return out.getvalue()


def _prepare_image(data: bytes, kind: str) -> PreparedInput:
    try:
        with Image.open(io.BytesIO(data)) as img:
            note = None
            if kind == "tiff" and getattr(img, "n_frames", 1) > 1:
                note = f"TIFF has {img.n_frames} pages; page 1 used."
                img.seek(0)
            jpeg = _to_jpeg(img)
    except Image.DecompressionBombError as exc:
        raise FileRejected("Image is too large to process.") from exc
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise FileRejected("The image file is damaged or could not be read.") from exc
    return PreparedInput("tiff" if kind == "tiff" else "image", jpeg, None, jpeg, note)


def _prepare_pdf(data: bytes) -> PreparedInput:
    import pymupdf  # imported lazily: only needed for PDFs

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # pymupdf raises several exception types for broken files
        raise FileRejected("The PDF is damaged or could not be read.") from exc
    with doc:
        if doc.needs_pass:
            raise FileRejected("The PDF is password-protected.")
        if doc.page_count == 0:
            raise FileRejected("The PDF has no pages.")
        page = doc[0]
        note = f"PDF has {doc.page_count} pages; page 1 used." if doc.page_count > 1 else None

        # Render straight at the size the AI needs (no 300-DPI render that we then shrink).
        zoom = settings.max_image_side / max(page.rect.width, page.rect.height)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        with Image.open(io.BytesIO(pix.tobytes("png"))) as img:
            jpeg = _to_jpeg(img)

        text = page.get_text("text").strip()
        if len(text) >= settings.min_pdf_text_chars:
            # Digital PDF: the text layer is exact and costs a fraction of an image.
            return PreparedInput("digital_pdf", None, text[:6000], jpeg, note)
        return PreparedInput("scanned_pdf", jpeg, None, jpeg, note)


def prepare(data: bytes, kind: str) -> PreparedInput:
    if kind == "pdf":
        return _prepare_pdf(data)
    return _prepare_image(data, kind)
