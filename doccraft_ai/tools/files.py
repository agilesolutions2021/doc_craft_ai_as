"""Files DocCraft AI accepts, and their preparation before they go to the AI.

PDFs go as they are. Pictures are turned upright, shrunk to a size the
providers read well (a phone photo of a receipt is often 4000 px wide, which
costs tokens and gains nothing) and converted to JPEG or PNG, the two formats
every provider accepts. Only Pillow is used, which Odoo itself requires.
"""

import base64
import io

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - Odoo always ships Pillow
    Image = ImageOps = None

MAX_BYTES = 15 * 1024 * 1024
MAX_SIDE = 2000
PDF = "application/pdf"
IMAGES = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/tiff", "image/bmp")
EXTENSIONS = {
    "pdf": PDF, "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
    "gif": "image/gif", "tif": "image/tiff", "tiff": "image/tiff", "bmp": "image/bmp",
}


def field_bytes(value):
    """Content of a binary field: a BinaryValue on Odoo 20, base64 before."""
    if not value:
        return b""
    content = getattr(value, "content", None)
    if content is not None:
        return content
    try:
        return base64.b64decode(value)
    except (TypeError, ValueError):
        return b""


def raw_bytes(value):
    """Content of an attachment's ``raw`` field: a BinaryValue on Odoo 20, bytes before."""
    if not value:
        return b""
    content = getattr(value, "content", None)
    return content if content is not None else bytes(value)


def to_field(raw):
    """Value to write in a binary field, on every Odoo version: base64 text."""
    return base64.b64encode(raw).decode() if raw else False


def pdf_text(raw, max_pages=10):
    """The text layer of a PDF ("" for scans and pictures), to check the AI's reading against it."""
    try:
        from odoo.tools.pdf import PdfFileReader
        reader = PdfFileReader(io.BytesIO(raw), strict=False)
        texts = []
        for number, page in enumerate(reader.pages):
            if number >= max_pages:
                break
            extract = getattr(page, "extract_text", None) or getattr(page, "extractText")
            texts.append(extract() or "")
        return "\n".join(texts)[:50000]
    except Exception:  # a damaged or encrypted PDF: the check is skipped, the reading still works
        return ""


class FileError(Exception):
    """The file cannot be read; ``str(error)`` explains why."""


def sniff(raw, filename=""):
    """Mimetype of a document from its first bytes (then its name), or ""."""
    head = raw[:16]
    if head.startswith(b"%PDF"):
        return PDF
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    if head[:2] == b"BM":
        return "image/bmp"
    extension = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    return EXTENSIONS.get(extension, "")


def is_supported(raw, filename=""):
    return sniff(raw, filename) in (PDF,) + IMAGES


def prepare(raw, filename=""):
    """The file as the providers receive it: ``{"name", "mimetype", "data"}``."""
    if not raw:
        raise FileError("The file is empty.")
    if len(raw) > MAX_BYTES:
        raise FileError("The file is larger than 15 MB.")
    mimetype = sniff(raw, filename)
    if mimetype == PDF:
        return {"name": filename or "document.pdf", "mimetype": PDF, "data": base64.b64encode(raw).decode()}
    if mimetype not in IMAGES:
        raise FileError("Only PDF files and pictures (JPEG, PNG, WebP, TIFF...) can be read.")
    if Image is None:
        raise FileError("Pictures cannot be read on this server.")
    try:
        image = Image.open(io.BytesIO(raw))
        image = ImageOps.exif_transpose(image)
        if max(image.size) > MAX_SIDE:
            image.thumbnail((MAX_SIDE, MAX_SIDE))
        out = io.BytesIO()
        if image.mode in ("RGBA", "LA", "P") and mimetype == "image/png":
            image.save(out, "PNG", optimize=True)
            mimetype = "image/png"
        else:
            image.convert("RGB").save(out, "JPEG", quality=88)
            mimetype = "image/jpeg"
    except Exception as exc:  # Pillow raises many kinds of errors on broken files
        raise FileError("The picture could not be opened.") from exc
    return {"name": filename or "document", "mimetype": mimetype, "data": base64.b64encode(out.getvalue()).decode()}
