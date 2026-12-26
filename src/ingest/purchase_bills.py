"""Deterministic purchase-bill intake helpers (digital PDF text + sample scattered pack)."""

from __future__ import annotations

import importlib
import io
from pathlib import Path

from src.ingest.bill_layout import without_dot_leaders
from src.paths import get_resource_root

import pdfplumber

_PDF_PASSWORD_INCORRECT: type[Exception]
try:
    _pdfdocument = importlib.import_module("pdfminer.pdfdocument")
    _PDF_PASSWORD_INCORRECT = _pdfdocument.PDFPasswordIncorrect
except (ImportError, AttributeError):  # pragma: no cover - fallback if pdfminer internals differ
    class _FallbackPDFPasswordIncorrect(Exception):
        pass

    _PDF_PASSWORD_INCORRECT = _FallbackPDFPasswordIncorrect

from src.schema import PurchaseBillSource

ROOT = get_resource_root()
SAMPLE_BILLS_DIR = ROOT / "datasets" / "sample_purchase_bills"

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 10
ALLOWED_UPLOAD_MIMES = frozenset(
    {
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/webp",
        "text/plain",
    }
)
ALLOWED_UPLOAD_EXTS = frozenset({".pdf", ".jpg", ".jpeg", ".png", ".webp", ".txt"})


def infer_mime_type(filename: str, content_type: str = "") -> str:
    """Resolve canonical MIME type from upload content-type or filename extension."""
    clean_ct = (content_type or "").split(";", 1)[0].strip().lower()
    if clean_ct in ALLOWED_UPLOAD_MIMES:
        return clean_ct
    ext = Path(filename or "").suffix.lower()
    ext_map = {
        ".pdf": "application/pdf",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".txt": "text/plain",
    }
    return ext_map.get(ext, clean_ct)


def inspect_pdf_bytes(pdf_bytes: bytes) -> tuple[str, int, bool]:
    """Read embedded text from a PDF and detect password-protected/encrypted PDFs (Rs 0 AI cost)."""
    if not pdf_bytes or len(pdf_bytes) > MAX_UPLOAD_BYTES:
        return "", 0, False
    try:
        chunks: list[str] = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            pages = pdf.pages[:MAX_PDF_PAGES]
            page_count = len(pages)
            for page in pages:
                txt = (without_dot_leaders(page).extract_text() or "").replace("\x00", "-")
                if txt.strip():
                    chunks.append(txt.strip())
        return "\n".join(chunks).strip(), page_count, False
    except _PDF_PASSWORD_INCORRECT:
        return "", 0, True
    except Exception as exc:
        err_l = str(exc).lower()
        if "password" in err_l or "encrypt" in err_l or b"/Encrypt" in pdf_bytes:
            return "", 0, True
        return "", 0, False


def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> tuple[str, int]:
    """Read embedded text from a digital PDF safely using pdfplumber (Rs 0 AI cost)."""
    text, page_count, _ = inspect_pdf_bytes(pdf_bytes)
    return text, page_count


def load_sample_purchase_bill_texts() -> list[dict[str, str]]:
    """Load the 6 built-in scattered sample D2C purchase bills in sorted order."""
    if not SAMPLE_BILLS_DIR.exists():
        return []
    items: list[dict[str, str]] = []
    for idx, path in enumerate(sorted(SAMPLE_BILLS_DIR.glob("*.txt")), start=1):
        source = (
            PurchaseBillSource.WHATSAPP_PHOTO.value
            if "whatsapp" in path.name.lower()
            else PurchaseBillSource.PDF_DIGITAL.value
        )
        items.append(
            {
                "bill_id": f"BILL-{idx:02d}",
                "filename": path.name,
                "source": source,
                "raw_text": path.read_text(encoding="utf-8"),
            }
        )
    return items
