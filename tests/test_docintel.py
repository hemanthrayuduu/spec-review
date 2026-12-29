import json
import os
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest

from spec_review.config import Settings
from spec_review.ingest import ingest_package
from spec_review.ingest.azure_docintel import DocIntelClient, DocIntelError, docintel_from_settings
from spec_review.llm.client import LLMConfigError

ENDPOINT = "https://di.cognitiveservices.azure.com/"


def fake_di(responses: list[httpx.Response], seen: list[httpx.Request], cache_dir: Path | None = None) -> DocIntelClient:
    it = iter(responses)

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return next(it)

    return DocIntelClient(ENDPOINT, "k", cache_dir=cache_dir, poll_seconds=0,
                          http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def analyze_result(lines: list[tuple[str, list[float]]], unit: str = "inch") -> dict[str, Any]:
    return {"status": "succeeded", "analyzeResult": {"pages": [
        {"pageNumber": 1, "unit": unit, "lines": [{"content": t, "polygon": p} for t, p in lines]}]}}


ACCEPTED = httpx.Response(202, headers={"Operation-Location": "https://di/op/1"})
TP_LINE = ("Total Phosphorus 0.1 mg/L", [1, 2, 4, 2, 4, 2.25, 1, 2.25])


def test_read_page_posts_polls_and_converts_inches() -> None:
    seen: list[httpx.Request] = []
    di = fake_di([ACCEPTED, httpx.Response(200, json={"status": "running"}),
                  httpx.Response(200, json=analyze_result([TP_LINE]))], seen)
    assert di.read_page(b"%PDF-1.7 page") == [("Total Phosphorus 0.1 mg/L", (72.0, 144.0, 288.0, 162.0))]
    assert str(seen[0].url) == ("https://di.cognitiveservices.azure.com/documentintelligence/documentModels/"
                                "prebuilt-read:analyze?api-version=2024-11-30")
    assert seen[0].method == "POST" and seen[0].content == b"%PDF-1.7 page"
    assert seen[0].headers["Ocp-Apim-Subscription-Key"] == "k"
    assert seen[0].headers["Content-Type"] == "application/pdf"
    assert [str(r.url) for r in seen[1:]] == ["https://di/op/1", "https://di/op/1"]


def test_failed_analysis_raises() -> None:
    di = fake_di([ACCEPTED, httpx.Response(200, json={"status": "failed", "error": {"message": "bad file"}})], [])
    with pytest.raises(DocIntelError, match="bad file"):
        di.read_page(b"x")


def test_rejected_request_raises() -> None:
    di = fake_di([httpx.Response(401, json={"error": {"message": "Access denied"}})], [])
    with pytest.raises(DocIntelError, match="401"):
        di.read_page(b"x")


def test_rate_limit_is_retried() -> None:
    seen: list[httpx.Request] = []
    di = fake_di([httpx.Response(429, headers={"Retry-After": "1"}), ACCEPTED,
                  httpx.Response(200, json=analyze_result([TP_LINE]))], seen)
    assert len(di.read_page(b"x")) == 1 and len(seen) == 3


def test_cache_hit_sends_no_request(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    first = fake_di([ACCEPTED, httpx.Response(200, json=analyze_result([TP_LINE]))], seen, tmp_path)
    lines = first.read_page(b"same page")
    again = fake_di([], seen, tmp_path)
    assert again.read_page(b"same page") == lines and len(seen) == 2
    assert json.loads(next(tmp_path.glob("*.json")).read_text())


def test_from_settings() -> None:
    assert docintel_from_settings(Settings(_env_file=None)) is None
    with pytest.raises(LLMConfigError, match="AZURE_DOCINTEL_KEY"):
        docintel_from_settings(Settings(_env_file=None, provider_ocr="azure", azure_docintel_endpoint=ENDPOINT))
    assert docintel_from_settings(Settings(_env_file=None, provider_ocr="azure", azure_docintel_endpoint=ENDPOINT,
                                           azure_docintel_key="k")) is not None


def test_the_page_cache_goes_where_the_settings_say(tmp_path: Path) -> None:
    """The public engine keeps the text of visitors' scanned pages in its own folder, which it empties by age."""
    def made(**where: Any) -> DocIntelClient:
        found = docintel_from_settings(Settings(_env_file=None, provider_ocr="azure", azure_docintel_endpoint=ENDPOINT,
                                                azure_docintel_key="k", **where))
        assert found is not None
        return found
    assert made(docintel_cache_dir=tmp_path).cache_dir == tmp_path
    assert made().cache_dir == Path(".cache/docintel")  # as before


def test_auth_failure_stops_further_requests() -> None:  # final review I4
    seen: list[httpx.Request] = []
    di = fake_di([httpx.Response(401, json={"error": {"message": "Access denied"}})], seen)
    with pytest.raises(DocIntelError, match="AZURE_DOCINTEL_KEY"):
        di.read_page(b"a")
    with pytest.raises(DocIntelError, match="AZURE_DOCINTEL_KEY"):
        di.read_page(b"b")
    assert len(seen) == 1


def test_a_used_up_quota_stops_further_requests() -> None:
    """The free tier reads 500 pages a month. Waiting for it page after page would hold the public engine, which runs one
    review at a time, for an hour."""
    seen: list[httpx.Request] = []
    di = fake_di([httpx.Response(429, headers={"Retry-After": "86400"})], seen)
    for page in (b"x", b"y"):
        with pytest.raises(DocIntelError, match="takes no more pages"):
            di.read_page(page)
    assert len(seen) == 1


def test_rate_limited_polling_still_stops_at_the_deadline() -> None:
    """Code review: a 429 on the poll skipped the deadline check, so a busy service meant an endless loop."""
    responses = iter([ACCEPTED] + [httpx.Response(429, headers={"Retry-After": "0"})] * 50)
    di = DocIntelClient(ENDPOINT, "k", cache_dir=None, poll_seconds=0, timeout_seconds=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: next(responses))))
    with pytest.raises(DocIntelError, match="rate limited"):
        di.read_page(b"x")


@pytest.mark.parametrize("where", ["analyze", "poll"])
def test_retry_after_may_be_an_http_date(where: str) -> None:
    """Code review: Retry-After: <HTTP date> went through float() and raised ValueError."""
    busy = httpx.Response(429, headers={"Retry-After": "Fri, 31 Oct 2026 07:28:00 GMT"})
    done = httpx.Response(200, json=analyze_result([TP_LINE]))
    di = fake_di([busy, ACCEPTED, done] if where == "analyze" else [ACCEPTED, busy, done], [])
    assert len(di.read_page(b"x")) == 1


def test_a_damaged_page_cache_is_read_again(tmp_path: Path) -> None:
    """Code review: a half-written cache file raised on every later read, so the page stayed needs_ocr."""
    import hashlib
    (tmp_path / f"{hashlib.sha256(b'page').hexdigest()}.json").write_text('[["Total Phos')
    di = fake_di([ACCEPTED, httpx.Response(200, json=analyze_result([TP_LINE]))], [], tmp_path)
    assert len(di.read_page(b"page")) == 1
    assert json.loads(next(tmp_path.glob("*.json")).read_text())  # rewritten whole


def test_a_crash_while_caching_leaves_no_half_written_page_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Code review: the page cache was written in place, so a crash left a damaged file behind."""
    real = Path.write_text

    def crash(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        real(self, data[: len(data) // 2], *args, **kwargs)
        raise OSError("disk full")

    di = fake_di([ACCEPTED, httpx.Response(200, json=analyze_result([TP_LINE]))], [], tmp_path)
    monkeypatch.setattr(Path, "write_text", crash)
    with pytest.raises(OSError, match="disk full"):
        di.read_page(b"page")
    assert not list(tmp_path.glob("*.json"))


def test_a_scanned_page_is_paid_for_once(tmp_path: Path) -> None:
    """2026-12-25: the cache never hit. Each time a scanned page was cut out of its file it got a new file id, so its bytes
    were new and the service read it again."""
    from pdf_fixtures import make_scanned_pdf
    (tmp_path / "pkg").mkdir()
    make_scanned_pdf(tmp_path / "pkg" / "scan.pdf", "Total Phosphorus 0.1 mg/L")
    seen: list[httpx.Request] = []
    di = fake_di([ACCEPTED, httpx.Response(200, json=analyze_result([TP_LINE]))], seen, cache_dir=tmp_path / "docintel")
    for _ in range(2):
        read = ingest_package(tmp_path / "pkg", tessdata=None, cache_dir=None, docintel=di)
        assert read.pages[0].status == "ocr" and "Total Phosphorus" in read.blocks[0].text
    assert [r.method for r in seen] == ["POST", "GET"]


class Desk:
    """The service, which says where a line is on the page as displayed."""

    def __init__(self, *lines: tuple[str, tuple[float, float, float, float]]) -> None:
        self.lines, self.pages = list(lines), []

    def read_page(self, pdf_bytes: bytes) -> list[tuple[str, Any]]:
        self.pages.append(pdf_bytes)
        return self.lines


def _scan(folder: Path, *, noise: bool = False, rotation: int = 0) -> None:
    """One page that is only a picture: gray, or colour noise that nothing compresses."""
    folder.mkdir()
    side = 1300 if noise else 50
    picture = pymupdf.Pixmap(pymupdf.csRGB, side, side, os.urandom(3 * side * side) if noise else bytes(3 * side * side), False)
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_image(page.rect, pixmap=picture)
        page.set_rotation(rotation)
        doc.save(folder / "scan.pdf")


def test_a_scan_too_big_for_the_service_is_sent_as_a_smaller_picture(tmp_path: Path) -> None:
    """Live check, 2026-12-26: the free tier takes 4 MB a file, a phone scan can have more, and nobody read such a page."""
    _scan(tmp_path / "pkg", noise=True)
    assert (tmp_path / "pkg" / "scan.pdf").stat().st_size > 5_000_000
    desk = Desk(("Total Phosphorus 0.1 mg/L", (72.0, 144.0, 288.0, 162.0)))
    read = ingest_package(tmp_path / "pkg", tessdata=None, cache_dir=None, docintel=desk)
    assert read.pages[0].status == "ocr" and read.blocks[0].bbox == (72.0, 144.0, 288.0, 162.0)
    [sent] = desk.pages
    assert len(sent) <= 4_000_000
    with pymupdf.open(stream=sent, filetype="pdf") as doc:
        assert len(doc) == 1 and tuple(doc[0].rect) == (0, 0, 612, 792)  # the same size, so the lines are where it says
        assert len(set(doc[0].get_pixmap(dpi=30).samples)) > 10  # and the picture is on it


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_a_line_of_a_rotated_scan_is_where_the_page_shows_it(tmp_path: Path, rotation: int) -> None:
    """2026-12-26, three real calls: the service gives positions as displayed, and everything that draws on a page expects
    them as stored. The red box of a page scanned sideways was in the wrong place."""
    _scan(tmp_path / "pkg", rotation=rotation)
    shown = [("A. Screen openings shall not exceed 6 mm and the screen", (72.0, 100.0, 360.0, 112.0)),
             ("shall be built of stainless steel.", (72.0, 114.0, 250.0, 126.0)),
             ("B. The warranty shall be 5 years.", (72.0, 150.0, 260.0, 162.0))]
    read = ingest_package(tmp_path / "pkg", tessdata=None, cache_dir=None, docintel=Desk(*shown))
    assert [b.text for b in read.blocks] == [f"{shown[0][0]} {shown[1][0]}", shown[2][0]]  # joined as on an upright page
    with pymupdf.open(tmp_path / "pkg" / "scan.pdf") as doc:
        back = [tuple(round(v, 1) for v in pymupdf.Rect(b.bbox) * doc[0].rotation_matrix) for b in read.blocks]
    assert back == [(72.0, 100.0, 360.0, 126.0), (72.0, 150.0, 260.0, 162.0)]
