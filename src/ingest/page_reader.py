"""The text on a photo or a scan, read on this computer: free, and nothing is sent anywhere.

This reader (RapidOCR) is not good enough to fill in a bill. It is here because it makes different
mistakes than the AI does, so what both of them saw is really on the page. See ``second_look``.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import threading
from collections.abc import Iterator, Sequence
from typing import Any

import pdfplumber

from src.ingest.second_look import SeenText, page_lines

log = logging.getLogger(__name__)

MAX_PAGES = 3  # the number, the date and the total of a scanned bill are on these
_LONG_SIDE = 2000
_PDF_DOTS_PER_INCH = 200
_one_at_a_time = threading.Lock()  # a page takes a lot of memory for a few seconds
# Two threads inside PDFium at once crash the whole program, and Lemon reads several files at
# the same time. So every call to it, closing included, holds this lock.
_pdfium = threading.Lock()
_engine: Any = None
# PDFium writes a random mark and the time into every file it saves.
_FILE_MARK_RE = re.compile(rb"/ID\[<[0-9A-F]{32}><[0-9A-F]{32}>\]")
_SAVED_AT_RE = re.compile(rb"(?<=/CreationDate\(D:)\d{14}")


def _reader() -> Any:
    """The reader, loaded with the first photo. Its model files are part of Lemon."""
    global _engine
    if _engine is None:
        from rapidocr import RapidOCR

        _engine = RapidOCR(
            params={
                "Global.log_level": "error",
                "Global.max_side_len": _LONG_SIDE,
                "Global.use_cls": False,  # text upside down: the photo is turned upright below
                "Rec.rec_batch_num": 1,  # half the memory, and no slower on these pages
                "EngineConfig.onnxruntime.intra_op_num_threads": max(
                    1, min(4, (os.cpu_count() or 2) // 2)
                ),
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            }
        )
    return _engine


def pages(
    file_bytes: bytes, mime_type: str, *, dots_per_inch: int = _PDF_DOTS_PER_INCH
) -> Iterator[Any]:
    """The first pages as pictures."""
    from PIL import Image, ImageOps

    if mime_type == "application/pdf":
        import pypdfium2

        with _pdfium:
            document = pypdfium2.PdfDocument(file_bytes)
            count = min(len(document), MAX_PAGES)
        try:
            for number in range(count):
                with _pdfium:
                    page = document[number]
                    drawn = page.render(scale=dots_per_inch / 72)
                    picture = drawn.to_pil().convert("RGB")
                    drawn.close()
                    page.close()
                yield picture
        finally:
            with _pdfium:
                document.close()
        return
    with Image.open(io.BytesIO(file_bytes)) as photo:
        # A phone saves the photo lying on its side, with a note on how to turn it.
        yield ImageOps.exif_transpose(photo).convert("RGB")


def pick_pages(pdf_bytes: bytes, parts: Sequence[Sequence[int]]) -> list[bytes]:
    """New PDFs with some of the pages of this one. The same pages always give the same bytes."""
    import pypdfium2

    found = []
    with _pdfium:
        document = pypdfium2.PdfDocument(pdf_bytes)
        try:
            for numbers in parts:
                part = pypdfium2.PdfDocument.new()
                part.import_pages(document, list(numbers))
                raw = io.BytesIO()
                part.save(raw)
                part.close()
                name = hashlib.md5(pdf_bytes + repr(list(numbers)).encode(), usedforsecurity=False)
                mark = name.hexdigest().upper().encode()
                plain = _FILE_MARK_RE.sub(b"/ID[<%b><%b>]" % (mark, mark), raw.getvalue())
                found.append(_SAVED_AT_RE.sub(b"20000101000000", plain))
        finally:
            document.close()
    return found


def _seen(page: Any, *, is_turned: bool = False) -> list[SeenText]:
    import numpy

    found = _reader()(numpy.asarray(page)[:, :, ::-1])
    if found.txts is None:
        return []
    pieces = []
    upright = 0
    for text, box in zip(found.txts, found.boxes, strict=True):
        across = [int(corner[0]) for corner in box]
        down = [int(corner[1]) for corner in box]
        pieces.append(SeenText(text, min(across), min(down), max(down) - min(down) + 1))
        upright += 1 if max(across) - min(across) >= max(down) - min(down) else -1
    if upright < 0 and not is_turned:
        return _seen(page.rotate(90, expand=True), is_turned=True)  # the page lies on its side
    return pieces


def is_scan_with_text(pdf_bytes: bytes) -> bool:
    """A PDF whose page is a picture with words added by a scanner app, which may be misread."""
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as document:
            page = document.pages[0]
            pictures = sum(one["width"] * one["height"] for one in page.images)
            return bool(pictures * 2 >= page.width * page.height)
    except Exception:  # a damaged file: the reading itself says so
        return False


def read_page_lines(
    file_bytes: bytes, mime_type: str, *, is_upside_down: bool = False
) -> list[str] | None:
    """The printed lines of the first pages. None when this file cannot be read here at all."""
    lines: list[str] = []
    try:
        with _one_at_a_time:
            for page in pages(file_bytes, (mime_type or "").strip().lower()):
                lines += page_lines(_seen(page.rotate(180) if is_upside_down else page))
    except Exception as exc:  # a damaged file or a missing part must never stop a bill
        log.warning("The free reader could not read a page: %s", type(exc).__name__)
        return None
    return lines


def read_letterhead(pdf_bytes: bytes) -> list[str]:
    """What is printed on the top quarter of the first page, pictures included, piece by piece."""
    try:
        with _one_at_a_time:
            page = next(pages(pdf_bytes, "application/pdf"))
            return [one.text for one in _seen(page.crop((0, 0, page.width, page.height // 4)))]
    except Exception as exc:  # a damaged file or a missing part must never stop a bill
        log.warning("The free reader could not read a letterhead: %s", type(exc).__name__)
        return []


def works() -> bool:
    """Read a small picture made on the spot. The packed app is tested with this."""
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("RGB", (900, 200), "white")
    ImageDraw.Draw(page).text(
        (40, 70), "Bill No: LEMON/2612/89", fill="black", font=ImageFont.load_default(size=48)
    )
    raw = io.BytesIO()
    page.save(raw, "PNG")
    return "LEMON/2612/89" in " ".join(read_page_lines(raw.getvalue(), "image/png") or [])
