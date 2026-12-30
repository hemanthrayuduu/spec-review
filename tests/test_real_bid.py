"""The checks on real bids (2026-12-29): the clauses a real manufacturer objected to in writing, and a plant book whose
own table of contents says which sections are about our equipment. Each runs once."""

import csv
import json
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from scripts import run_real_checks
from scripts.run_real_checks import RealCheckError, guard
from spec_review.config import REPO_ROOT, Settings
from spec_review.eval.real_bid import (
    RealBid,
    RealClause,
    SectionLabel,
    clauses_listed,
    load_labels,
    load_real_bids,
    sections_read,
)
from spec_review.extract.text import norm_text
from spec_review.filter.relevance import decide, load_product_map
from spec_review.llm.client import LLMClient, RunBudget
from spec_review.llm.mock import FakeEmbedder
from spec_review.models import Candidate, CandidateDisposition, CandidateResult, ExtractResult, Requirement
from spec_review.pipeline import PackageOutputs, run_package
from spec_review.runs import RunWriter
from tests.block_fixtures import sec
from tests.llm_fakes import EchoProvider, RaisingProvider
from tests.pdf_fixtures import make_pdf

REAL = REPO_ROOT / "data/golden/real"
QUOTE = "liquidated damage of $500 per calendar day"


def _bid(quote: str = QUOTE, page: int = 5) -> RealBid:
    return RealBid(package_id="rfp", request_url="https://city.example/rfp.pdf", answer_url="https://city.example/a.pdf",
                   clauses=[RealClause(clause_id="c1", doc_id="rfp", page=page, quote=quote, exceptions=[12], about="damages")])


def _req(text: str, page: int = 5, doc: str = "rfp") -> Requirement:
    return Requirement(req_id=f"r-{page}", doc_id=doc, section_number=None, section_title="RFP", paragraph_path="1", page=page,
                       source_text=text, category="commercial", mandatory=True, confidence=0.9)


def _open(text: str, page: int = 5) -> tuple[CandidateResult, ExtractResult]:
    c = Candidate(candidate_id="k1", section_id="rfp#1", doc_id="rfp", paragraph_path="1", page=page, sentence=text,
                  triggers=["shall"])
    return (CandidateResult(package_id="rfp", candidates=[c]), ExtractResult(package_id="rfp", dispositions=[
        CandidateDisposition(candidate_id="k1", outcome="needs_engineer", reason="call failed")]))


NOTHING = CandidateResult(package_id="rfp")


def test_a_clause_is_listed_when_a_requirement_on_its_page_holds_the_quote() -> None:
    text = "The Vendor shall pay a LIQUIDATED damage of\n$500 per calendar  day with cap at 50%."  # broken over two lines
    got = clauses_listed(_bid(), ExtractResult(package_id="rfp", requirements=[_req(text)]), NOTHING)
    assert (got.listed, got.open, got.missed, got.items) == (["c1"], [], [], 1)


@pytest.mark.parametrize("req", [_req(QUOTE, page=6), _req(QUOTE, doc="other"), _req("liquidated damage of $500")])
def test_another_page_document_or_half_the_quote_is_a_miss(req: Requirement) -> None:
    got = clauses_listed(_bid(), ExtractResult(package_id="rfp", requirements=[req]), NOTHING)
    assert (got.listed, got.open, got.missed) == ([], [], ["c1"])


def test_a_clause_left_for_an_engineer_is_open_not_listed() -> None:
    cands, extract = _open(f"Vendor shall pay {QUOTE}.")
    assert clauses_listed(_bid(), extract, cands).open == ["c1"]
    settled = extract.model_copy(update={"dispositions": [
        CandidateDisposition(candidate_id="k1", outcome="not_requirement", reason="a note")]})
    assert clauses_listed(_bid(), settled, cands).missed == ["c1"]
    both = extract.model_copy(update={"requirements": [_req(QUOTE)]})
    got = clauses_listed(_bid(), both, cands)
    assert (got.listed, got.open) == (["c1"], [])


def test_the_answer_key_has_the_fourteen_clauses() -> None:
    bids = load_real_bids(REAL / "san_luis.json")
    assert [(b.package_id, len(b.clauses)) for b in bids] == [("san_luis_headworks_rfp", 12), ("san_luis_mbr_rfp", 2)]
    ids = [c.clause_id for b in bids for c in b.clauses]
    assert len(set(ids)) == 14 and set(bids[0].left_out) == {"1", "3", "8", "11", "15", "20"}
    comments = [n for c in bids[0].clauses for n in c.exceptions] + [int(n) for n in bids[0].left_out]
    assert sorted(comments) == list(range(1, 21))  # each of Hydro-Dyne's 20 comments is in the key or explained


@pytest.mark.parametrize("bid", load_real_bids(REAL / "san_luis.json"), ids=lambda b: b.package_id)
def test_every_quote_is_on_its_page(bid: RealBid) -> None:
    pdf = REPO_ROOT / "data/raw/check" / bid.package_id / f"{bid.package_id}.pdf"
    if not pdf.is_file():
        pytest.skip("the city's request is not downloaded here")
    with pymupdf.open(pdf) as doc:
        for c in bid.clauses:
            assert norm_text(c.quote).casefold() in norm_text(doc[c.page - 1].get_text()).casefold(), c.clause_id


def test_the_section_labels_name_a_product_line_only_for_ours() -> None:
    labels = load_labels(REAL / "manor_sections.csv")
    lines = set(load_product_map().product_lines)
    assert len({r.number for r in labels}) == len(labels) > 80
    assert all((r.line in lines) if r.ours == "yes" else r.line is None for r in labels)
    assert all((r.ours == "terms") == r.number.startswith(("00", "01")) for r in labels)


def test_section_labels_are_scored_by_how_each_section_was_read() -> None:
    filler = ["B. Pipe shall be ductile iron."] * 100
    secs = [sec("46 21 00", "BAND SCREENS", ["A. Openings shall not exceed 6 mm."]), sec("43 23 13", "PUMPS", filler),
            sec("03 30 00", "CONCRETE", filler)]
    labels = [SectionLabel(number="46 21 00", title="Screens", ours="yes", line="screens"),
              SectionLabel(number="43 23 13", title="Pumps", ours="no", line=None),
              SectionLabel(number="03 30 00", title="Concrete", ours="no", line=None),
              SectionLabel(number="46 51 17", title="Aeration", ours="yes", line="aeration")]
    got = sections_read(labels, secs, decide(secs, [], load_product_map()))
    assert got == {"yes": {"in_full": ["46 21 00"], "in_part": [], "not_read": [], "not_found": ["46 51 17"]},
                   "unsure": {"in_full": [], "in_part": [], "not_read": [], "not_found": []},
                   "no": {"in_full": [], "in_part": ["43 23 13"], "not_read": ["03 30 00"], "not_found": []},
                   "terms": {"in_full": [], "in_part": [], "not_read": [], "not_found": []}}


def test_a_check_that_has_a_result_never_runs_again(tmp_path: Path) -> None:
    result = tmp_path / "real-checks.json"
    assert guard(["a", "b"], result, changed=[]) == ["a", "b"]
    result.write_text(json.dumps({"a": {}}))
    assert guard(["a", "b"], result, changed=[]) == ["b"]  # stopped halfway: only what has no result yet
    with pytest.raises(RealCheckError, match="already ran"):
        guard(["a"], result, changed=[])


def test_a_check_does_not_run_on_a_pipeline_changed_since_the_freeze(tmp_path: Path) -> None:
    with pytest.raises(RealCheckError, match="relevance.py"):
        guard(["manor"], tmp_path / "none.json", changed=["spec_review/filter/relevance.py"])


def test_the_labels_file_has_no_model_output_columns() -> None:
    with (REAL / "manor_sections.csv").open(encoding="utf-8") as f:
        assert next(csv.reader(f)) == ["number", "title", "ours", "line"]


def _small_bid(name: str) -> RealBid:
    return RealBid(package_id=name, request_url="https://city.example/rfp.pdf", answer_url="https://city.example/a.pdf",
                   clauses=[RealClause(clause_id="c1", doc_id=name, page=1, quote=QUOTE, exceptions=[1], about="damages"),
                            RealClause(clause_id="c2", doc_id=name, page=1, quote="a bond of ten percent", exceptions=[2], about="bond")])


@pytest.fixture
def small(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The checks pointed at two small requests, with a fake model, so the paid run is not the first run of the code."""
    for name in ("first", "second"):
        make_pdf(tmp_path / f"raw/{name}/{name}.pdf", [f"<p>1. TERMS</p><p>1.1 Vendor shall pay {QUOTE}.</p>"])
    make_pdf(tmp_path / "raw/manor_wwtp_phase2/m.pdf", ["<p>SECTION 46 21 00</p><p>SCREENING EQUIPMENT</p><p>1.01 SCREENS</p>"
                                                        "<p>A. Openings shall not exceed 6 mm.</p>"])
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys/san_luis.json").write_text(json.dumps([_small_bid(n).model_dump() for n in ("first", "second")]))
    (tmp_path / "keys/manor_sections.csv").write_text("number,title,ours,line\n46 21 00,Screening Equipment,yes,screens\n")
    monkeypatch.chdir(tmp_path)  # .cache/ lands here
    monkeypatch.setattr(run_real_checks, "RAW", tmp_path / "raw")
    monkeypatch.setattr(run_real_checks, "KEYS", tmp_path / "keys")
    monkeypatch.setattr(run_real_checks, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(run_real_checks, "RESULT", tmp_path / "real-checks.json")
    monkeypatch.setattr(run_real_checks, "changed_since_freeze", lambda: [])
    monkeypatch.setattr(run_real_checks, "_git", lambda *args: "abc1234\n")
    _model(monkeypatch)
    return tmp_path


def _model(monkeypatch: pytest.MonkeyPatch, price: float = 0.0, fails_on: str = "") -> list[float]:
    """The fake model behind the checks. Returns the spending limits it was given, in order."""
    limits: list[float] = []

    def run(folder: Path, writer: RunWriter, settings: Settings) -> PackageOutputs:
        limits.append(settings.llm_run_limit_usd)
        provider = RaisingProvider(RuntimeError("no network")) if folder.name == fails_on else EchoProvider()
        log = writer.run_dir / "llm_calls.jsonl"
        return run_package(folder, writer, settings, cache_dir=None, client=LLMClient(
            provider, embedder=FakeEmbedder(), log_path=log, price_input_per_mtok=price, budget=RunBudget(settings.llm_run_limit_usd)))
    monkeypatch.setattr(run_real_checks, "run_package", run)
    return limits


def _found(small: Path) -> dict[str, Any]:
    return json.loads((small / "real-checks.json").read_text())  # type: ignore[no-any-return]


def test_both_checks_write_what_they_found_and_keep_each_other(small: Path) -> None:
    run_real_checks.main("san_luis")
    run_real_checks.main("manor")
    found = _found(small)
    assert set(found) == {"first", "second", "manor"}
    request = found["first"]
    assert (request["listed"], request["missed"], request["pages"], request["groups_failed"]) == (["c1"], ["c2"], 1, 0)
    assert request["models"] == ["echo", "fake-embed-64"] and request["stopped_by_ceiling"] is False and any(p.startswith("extract_") for p in request["prompts"])
    assert found["manor"]["sections"]["yes"]["in_full"] == ["46 21 00"] and found["manor"]["book"]["pages"] == 1
    rows = list(csv.reader((small / "keys/san_luis_sample.csv").open()))
    assert rows[0] == ["request", "page", "text", "counts"] and {r[0] for r in rows[1:]} == {"first", "second"}
    assert all(r[3] == "" for r in rows[1:])


def test_a_paid_result_survives_a_failure_in_the_next_request(small: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review 2026-12-29: the second request's failure threw the first one's result away."""
    _model(monkeypatch, fails_on="second")
    with pytest.raises(run_real_checks.typer.Exit):
        run_real_checks.main("san_luis")
    assert set(_found(small)) == {"first"}
    before = _found(small)["first"]
    limits = _model(monkeypatch)
    run_real_checks.main("san_luis")  # only the one without a result runs
    assert len(limits) == 1 and _found(small)["first"] == before and "second" in _found(small)
    assert (small / "keys/san_luis_sample.csv").is_file()


def test_the_first_request_cannot_use_up_the_money_of_the_second(small: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limits = _model(monkeypatch, price=6000.0)  # every call costs dollars
    run_real_checks.main("san_luis")
    found = _found(small)
    assert limits[0] == run_real_checks.CEILING_USD - run_real_checks.RESERVE_USD and limits[1] >= 0.01
    assert found["first"]["stopped_by_ceiling"] is True and found["second"]["pages"] == 1


def test_a_check_that_cannot_reach_a_model_records_nothing(small: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, fails_on="first")
    with pytest.raises(run_real_checks.typer.Exit):
        run_real_checks.main("san_luis")
    assert not (small / "real-checks.json").exists()


def test_a_missing_book_is_not_recorded_as_a_result(small: Path) -> None:
    (small / "raw/manor_wwtp_phase2/m.pdf").unlink()
    with pytest.raises(run_real_checks.typer.Exit):
        run_real_checks.main("manor")
    assert not (small / "real-checks.json").exists()
