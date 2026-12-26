"""Document- and model-derived text is shown literally in the .md outputs (review 2026-12-02 item 17, remainder)."""

from pathlib import Path

from run_fixtures import R_DEVIATION, make_package, make_run
from open_fixtures import add_open
from spec_review.models import ExtractResult, ReviewDecision
from spec_review.outputs.addendum_diff import write_addendum_diff
from spec_review.outputs.cells import md_text
from spec_review.outputs.questions import write_questions
from spec_review.review.run_view import load_run
from spec_review.runs import RunWriter

import re


def live(text: str) -> str:
    """What a Markdown renderer would still treat as syntax: the text with every backslash-escaped character removed."""
    return re.sub(r"\\.", "", text)


EVIL_ID = "![x](https://evil.example/p.png) <img src=//evil.example/a>"


def test_md_text_neutralises_links_images_html_and_autolinks() -> None:
    out = md_text(EVIL_ID + " see http://evil.example and `code` *b* _i_")
    assert not any(x in live(out) for x in ("![", "[", "](", "<", "`", "*", "_", "://"))
    assert "\\`code\\`" in out
    assert md_text("Screens shall not exceed 6 mm.") == "Screens shall not exceed 6 mm."  # plain text stays readable


def _run_with_evil_req_id(tmp_path: Path, *, open_candidates: bool = False):  # type: ignore[no-untyped-def]
    run_dir = make_run(tmp_path / "runs", make_package(tmp_path))
    if open_candidates:
        add_open(run_dir)
    ex = ExtractResult.model_validate_json((run_dir / "extract.json").read_text())
    reqs = [r.model_copy(update={"req_id": EVIL_ID if r.req_id == R_DEVIATION else r.req_id}) for r in ex.requirements]
    RunWriter(run_dir.name, root=run_dir.parent).write("extract", ex.model_copy(update={"requirements": reqs}))
    return run_dir


def test_addendum_diff_escapes_req_id_and_text(tmp_path: Path) -> None:
    view = load_run(_run_with_evil_req_id(tmp_path), {})
    text = write_addendum_diff(view, tmp_path / "d.md").read_text()
    assert "evil.example" in text and not any(x in live(text) for x in ("![", "](https://evil", "<img"))


def test_questions_escape_notes_reasons_and_candidate_text(tmp_path: Path) -> None:
    run_dir = _run_with_evil_req_id(tmp_path, open_candidates=True)
    decision = ReviewDecision(req_id=EVIL_ID, final_status="needs_engineer", reviewer="hr",
                              note="see [here](https://evil.example/x)")
    view = load_run(run_dir, {EVIL_ID: decision})
    text = write_questions(view, tmp_path / "q.md").read_text()
    assert not any(x in live(text) for x in ("](https://evil", "<img", "![")) and "evil.example" in text


def test_addenda_page_escapes_the_req_id(tmp_path: Path) -> None:
    import sys
    from fastapi.testclient import TestClient
    from streamlit.testing.v1 import AppTest
    from api_fixtures import api_settings, fake_runner
    from spec_review.api.main import create_app

    root = Path(__file__).parents[1]
    sys.path.insert(0, str(root / "app"))
    from api_client import ApiClient
    settings = api_settings(tmp_path)
    _run_with_evil_req_id_in(settings.runs_dir, tmp_path)
    api = ApiClient("http://testserver", http=TestClient(create_app(settings, runner=fake_runner)))
    at = AppTest.from_file(str(root / "app/views/addenda.py"), default_timeout=60)
    at.session_state["api"], at.session_state["run_id"], at.session_state["reviewer"] = api, "run1", "hr"
    at.run()
    shown = "\n".join(m.value for m in at.markdown)
    assert "evil" in shown and not any(x in live(shown) for x in ("![", "](https://evil", "<img", "`"))


def _run_with_evil_req_id_in(runs: Path, tmp_path: Path) -> None:
    run_dir = make_run(runs, make_package(tmp_path))
    ex = ExtractResult.model_validate_json((run_dir / "extract.json").read_text())
    reqs = [r.model_copy(update={"req_id": EVIL_ID if r.req_id == R_DEVIATION else r.req_id}) for r in ex.requirements]
    RunWriter(run_dir.name, root=run_dir.parent).write("extract", ex.model_copy(update={"requirements": reqs}))
