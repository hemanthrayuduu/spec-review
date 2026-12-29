"""Read PDF pages with PyMuPDF: text lines, blank and scanned pages, and Tesseract OCR (spec 8.1)."""

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pymupdf

from spec_review.models import BBox, Block, BlockOrigin, PageInfo, PageStatus
from spec_review.render import dpi_within_budget

if TYPE_CHECKING:
    from spec_review.ingest.azure_docintel import PageReader

MIN_TEXT_CHARS = 50  # fewer characters than this on a page with images means "scanned"
SCAN_COVERAGE = 0.8  # an image covering this share of the page is a scan, even with a typed stamp on it
STAMP_CHARS = 300  # most text a stamped scan carries (headers, received stamps)
OCR_DPI = 300
MOST_PAGE_BYTES = 4_000_000  # the free tier of Document Intelligence takes no larger file
SMALLER_DPI, SMALLER_PIXELS = 200, 6_000_000  # of a page over that. Even one of pure noise has 3.4 MB then
# Expand ligatures ("ﬂ" → "fl") so text matches what people type and what the quote check compares.
TEXT_FLAGS = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_LIGATURES & ~pymupdf.TEXT_PRESERVE_IMAGES
logger = logging.getLogger("spec_review.ingest")
TESSDATA_PATHS = (
    "/opt/homebrew/share/tessdata",
    "/opt/homebrew/opt/tesseract/share/tessdata",
    "/usr/local/share/tessdata",
    "/usr/share/tesseract-ocr/5/tessdata",
    "/usr/share/tesseract-ocr/4.00/tessdata",
)


@dataclass(frozen=True)
class RawLine:
    doc_id: str
    page: int
    bbox: BBox
    text: str
    size: float
    bold: bool
    origin: BlockOrigin


class UnreadablePdf(Exception):
    """The file can't be read as a PDF. The message is the reason recorded in IngestResult.skipped."""


def find_tessdata(configured: Path | None) -> Path | None:
    """The first tessdata folder holding eng.traineddata: configured, $TESSDATA_PREFIX, then usual installs."""
    candidates = [configured, os.environ.get("TESSDATA_PREFIX"), *TESSDATA_PATHS]
    for c in candidates:
        if c and (Path(c) / "eng.traineddata").is_file():
            return Path(c)
    return None


def _lines(text_dict: dict[str, Any], doc_id: str, page: int, origin: BlockOrigin) -> list[RawLine]:
    out = []
    for block in text_dict.get("blocks", []):
        for line in block.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip()]
            text = "".join(s["text"] for s in line["spans"]).strip()
            if not spans or not text:
                continue
            bbox = tuple(round(v, 2) for v in line["bbox"])
            out.append(RawLine(doc_id, page, bbox, text, round(max(s["size"] for s in spans), 2),  # type: ignore[arg-type]
                               all("Bold" in s["font"] for s in spans), origin))
    return out


def _image_coverage(page: pymupdf.Page) -> float:
    area = page.rect.width * page.rect.height
    covered = sum(abs(pymupdf.Rect(i["bbox"]) & page.rect) for i in page.get_image_info())
    return min(1.0, covered / area) if area else 0.0


def _open(path: Path) -> pymupdf.Document:
    try:
        doc = pymupdf.open(path, filetype="pdf")
    except Exception as e:  # PyMuPDF raises several types for damaged files
        raise UnreadablePdf(f"cannot open PDF: {e}") from e
    if doc.needs_pass and not doc.authenticate(""):
        doc.close()
        raise UnreadablePdf("encrypted PDF: needs a password")
    if doc.page_count == 0:
        doc.close()
        raise UnreadablePdf("PDF has no pages")
    return doc


def _as_picture(pg: pymupdf.Page) -> bytes:
    """The page as a PDF of the same size that holds only a gray picture of it."""
    dpi = dpi_within_budget(pg.rect.width, pg.rect.height, SMALLER_DPI, SMALLER_PIXELS)
    picture = pg.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY).tobytes("jpeg", jpg_quality=80)
    with pymupdf.open() as one:
        page = one.new_page(width=pg.rect.width, height=pg.rect.height)
        page.insert_image(page.rect, stream=picture)
        return bytes(one.tobytes(no_new_id=True))


def _docintel_lines(doc: pymupdf.Document, pg: pymupdf.Page, doc_id: str, n: int,
                    docintel: "PageReader") -> list[RawLine]:
    """The lines where the service says they are, which is on the page as displayed. as_stored turns them back, after the
    lines were joined: that needs lines that run from left to right."""
    with pymupdf.open() as one:  # one page per request
        one.insert_pdf(doc, from_page=pg.number, to_page=pg.number)
        data = one.tobytes(no_new_id=True)  # the same page gives the same bytes, so its text is found in the cache
    if len(data) > MOST_PAGE_BYTES:  # a phone scan, or a picture that nobody compressed
        data = _as_picture(pg)
    return [RawLine(doc_id, n, bbox, text, round((bbox[3] - bbox[1]) * 0.8, 1), False, "ocr")
            for text, bbox in docintel.read_page(data) if text.strip()]


def as_stored(path: Path, blocks: list[Block]) -> list[Block]:
    """The blocks Document Intelligence read, with their place on the page as it is stored, like every other block. The two
    differ on a page that is stored sideways."""
    if not any(b.origin == "ocr" for b in blocks):
        return blocks
    with _open(path) as doc:
        turn = {n: doc[n - 1].derotation_matrix for n in {b.page for b in blocks if b.origin == "ocr"} if doc[n - 1].rotation}
    return [b.model_copy(update={"bbox": tuple(round(v, 2) for v in pymupdf.Rect(b.bbox) * turn[b.page])})
            if b.origin == "ocr" and b.page in turn else b for b in blocks]


def read_pdf(path: Path, doc_id: str, *, tessdata: Path | None, docintel: "PageReader | None" = None
             ) -> tuple[list[PageInfo], list[RawLine], dict[int, tuple[float, float]]]:
    """Pages with their status, every text line, and each page's (width, height).

    Scanned pages go to Document Intelligence when docintel is given, else to Tesseract when tessdata is.
    """
    pages: list[PageInfo] = []
    lines: list[RawLine] = []
    sizes: dict[int, tuple[float, float]] = {}
    with _open(path) as doc:
        for pg in doc:
            n = pg.number + 1
            sizes[n] = (round(pg.rect.width, 2), round(pg.rect.height, 2))
            found = _lines(pg.get_text("dict", flags=TEXT_FLAGS), doc_id, n, "text")
            chars = sum(len(x.text) for x in found)
            has_images = bool(pg.get_images())
            status: PageStatus = "text"
            if chars == 0 and not has_images:
                status = "blank"
            elif has_images and (chars < MIN_TEXT_CHARS
                                 or (chars < STAMP_CHARS and _image_coverage(pg) >= SCAN_COVERAGE)):
                status = "needs_ocr"  # typed text on the page (a stamp) is kept until OCR does better
                if docintel is not None or tessdata is not None:
                    try:
                        if docintel is not None:
                            ocr = _docintel_lines(doc, pg, doc_id, n, docintel)
                        else:
                            tp = pg.get_textpage_ocr(tessdata=str(tessdata), dpi=OCR_DPI, full=True)
                            ocr = _lines(pg.get_text("dict", textpage=tp, flags=TEXT_FLAGS), doc_id, n, "ocr")
                    except Exception as e:  # a failed OCR leaves the page needs_ocr, counted in coverage
                        logger.warning("OCR failed on %s page %d: %s", doc_id, n, e)
                        ocr = []
                    if sum(len(x.text) for x in ocr) > chars:
                        found, status = ocr, "ocr"
                        chars = sum(len(x.text) for x in ocr)
            pages.append(PageInfo(doc_id=doc_id, page=n, status=status, char_count=chars))
            lines.extend(found)
    return pages, lines, sizes
