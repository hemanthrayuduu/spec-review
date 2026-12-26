"""The public demo site's data, exported from a finished run (public demo plan, 2026-12-24).

The site is open to anyone, so the export writes only what a visitor may see: the review itself, the pages it cites,
and the drafted outputs. Local paths, logs, brochure pages and knowledge files stay on this machine.
"""

import json
from collections.abc import Callable
from pathlib import Path

import docx
import openpyxl
import pymupdf
import pytest

from run_fixtures import R_COMPLY, R_DEVIATION, make_package, make_run
from scripts.export_demo import LOCAL, check_no_local_paths, export_run
from spec_review.knowledge.corpus import build_corpus
from spec_review.public.export import ExportError, ReviewInfo, evidence_row
from spec_review.review.run_view import load_run
from test_knowledge import cap


def demo_run(tmp_path: Path, *, company: str | None = "Larkmere (fictional demo company)") -> Path:
    """A run made with a fictional company's pack: its name in run.json, and only fictional evidence."""
    run = make_run(tmp_path / "runs", make_package(tmp_path))
    info, match = json.loads((run / "run.json").read_text()), json.loads((run / "match.json").read_text())
    info["company"] = company
    for e in match["evidence"].values():
        e |= {"origin": "synthetic", "ref": "synthetic_product_data"}
    (run / "run.json").write_text(json.dumps(info))
    (run / "match.json").write_text(json.dumps(match))
    return run


@pytest.fixture
def exported(tmp_path: Path) -> Path:
    run = demo_run(tmp_path)
    info = ReviewInfo(slug="lakeview", title="Lakeview plant upgrade", kind="synthetic", about="A fictional bid package.")
    export_run(load_run(run, {}), info, tmp_path / "site/data")
    return tmp_path / "site/data/lakeview"


def test_items_carry_what_the_explorer_shows(exported: Path) -> None:
    data = json.loads((exported / "review.json").read_text())
    items = {i["id"]: i for i in data["items"]}
    comply = items[R_COMPLY]
    assert comply["status"] == "comply" and comply["text"] and comply["page"] == 1 and comply["doc"] == "specs"
    x, y, w, h = comply["box"]
    assert all(0 <= v <= 100 for v in (x, y, w, h)) and w > 0 and h > 0  # percent of the page, for an overlay
    [row] = items[R_DEVIATION]["evidence"]
    assert row["basis"] == "guaranteed" and row["fictional"] and "fictional" in row["source"]
    assert row["claim"] == "Membrane warranty: 10 years, full replacement for years 1 to 5." and row["quote"] is None
    assert data["counts"]["comply"] == 1 and data["total"] == 3 and data["title"] == "Lakeview plant upgrade"


def test_only_cited_pages_are_rendered_and_each_has_its_size(exported: Path) -> None:
    data = json.loads((exported / "review.json").read_text())
    cited = {(i["doc"], i["page"]) for i in data["items"]}
    pages = {(p["doc"], p["page"]): p for p in data["pages"]}
    assert cited <= set(pages) and len(pages) <= len(cited) + len(data["brief"]["deadlines"])
    for p in pages.values():
        image = exported / p["src"]
        assert image.is_file() and image.stat().st_size > 1000 and p["w"] > 0 and p["h"] > 0


def test_the_outputs_are_there_to_download(exported: Path) -> None:
    data = json.loads((exported / "review.json").read_text())
    names = {o["file"] for o in data["outputs"]}
    assert {"outputs/compliance_matrix.xlsx", "outputs/exceptions_and_clarifications.docx"} <= names
    assert all((exported / o["file"]).is_file() and o["bytes"] > 0 for o in data["outputs"])


def test_nothing_from_this_machine_is_exported(exported: Path) -> None:
    for f in exported.rglob("*"):
        if f.suffix in (".json", ".md"):
            assert "/Users/" not in f.read_text() and "/private/" not in f.read_text(), f
    assert not list(exported.rglob("*.jsonl")) and not list(exported.rglob("*capabilities*"))


def test_a_path_from_this_machine_stops_the_export(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    info = ReviewInfo(slug="x", title="Open /Users/someone/bids", kind="synthetic", about="")
    with pytest.raises(ExportError, match="/Users/"):
        export_run(load_run(run, {}), info, tmp_path / "site/data")
    assert not (tmp_path / "site/data/x").exists()  # nothing half-written is left to publish


def test_a_knowledge_row_splits_into_its_claim_and_its_quote() -> None:
    [e] = build_corpus([cap()], [], [])
    row = evidence_row(e)
    assert row["claim"].count(": ") == 1 and "synthetic" not in row["claim"] and "guaranteed" not in row["claim"]
    assert row["quote"] and '"' not in row["quote"] and row["source"].endswith("(fictional)") == (e.origin == "synthetic")


@pytest.mark.parametrize("company", [None, "Acme Pumps"])
def test_only_a_fictional_companys_run_can_be_exported(tmp_path: Path, company: str | None) -> None:
    """The site says the review is for a fictional company, so any other run would publish a real company's data under
    that label (branch review, 2026-12-24)."""
    view = load_run(demo_run(tmp_path, company=company), {})
    with pytest.raises(ExportError, match="fictional company"):
        export_run(view, ReviewInfo(slug="x", title="X", kind="synthetic", about=""), tmp_path / "site/data")


def test_a_real_manufacturers_evidence_stops_the_export(tmp_path: Path) -> None:
    run = demo_run(tmp_path)
    match = json.loads((run / "match.json").read_text())
    match["evidence"]["cap:SCR-02"]["origin"] = "public"
    (run / "match.json").write_text(json.dumps(match))
    with pytest.raises(ExportError, match="cap:SCR-02"):
        export_run(load_run(run, {}), ReviewInfo(slug="x", title="X", kind="synthetic", about=""), tmp_path / "site/data")
    assert not (tmp_path / "site/data/x").exists()


def _docx(path: Path) -> None:
    d = docx.Document()
    d.core_properties.comments = "from /Users/someone/bids"
    d.save(str(path))


def _xlsx(path: Path) -> None:
    wb = openpyxl.Workbook()
    wb.active["A1"] = "/Users/someone/bids"
    wb.save(path)


def _pdf(path: Path) -> None:
    with pymupdf.open() as d:
        d.new_page()
        d.set_metadata({"author": "/Users/someone"})
        d.save(path)


@pytest.mark.parametrize(("name", "write"), [("a.docx", _docx), ("a.xlsx", _xlsx), ("a.pdf", _pdf)])
def test_office_and_pdf_files_are_checked_inside(tmp_path: Path, name: str, write: Callable[[Path], None]) -> None:
    check_no_local_paths(tmp_path)  # an empty folder is fine
    write(tmp_path / name)
    with pytest.raises(ExportError, match=name):
        check_no_local_paths(tmp_path)


def test_a_web_address_is_not_a_local_path() -> None:
    assert not LOCAL.search("https://www.example.gov/home/showdocument/5") and LOCAL.search("at /home/me/x")


def test_the_exported_folder_is_readable_by_a_web_server(exported: Path) -> None:
    assert exported.stat().st_mode & 0o055 == 0o055  # it is built in a private temporary folder
