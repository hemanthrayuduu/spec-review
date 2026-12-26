"""The dev no-regression gate (design 2026-11-14 section 8; CLAUDE.md rule 5).

Pipeline changes must not drop the dev scorecard below its recorded baseline. `eval dev` saves every real run's
scorecard to docs/scorecards/dev-lakeview.json, and the first test here fails when that committed scorecard regresses.
"""

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from spec_review.cli import app
from spec_review.eval.baseline import load_baseline, pipeline_digest, record_dev_run, regressions
from spec_review.eval.golden import GoldenPackage
from spec_review.eval.scorecard import Scorecard, eval_gates

ROOT = Path(__file__).parents[1]
DEV_FILE = ROOT / "docs/scorecards/dev-lakeview.json"
BASELINE = ROOT / "docs/scorecards/dev-baseline.json"
DEV = Scorecard.model_validate_json(DEV_FILE.read_text())


def mock_card() -> Scorecard:
    return DEV.model_copy(update={"llm": DEV.llm.model_copy(update={"provider": "mock"})})


def low_status(accuracy: float) -> Scorecard:
    assert DEV.status is not None
    return DEV.model_copy(update={"status": DEV.status.model_copy(update={"accuracy_matched": accuracy})})


def low_recall(recall: float) -> Scorecard:
    return DEV.model_copy(update={"requirement_recall": recall})


def copy_baseline(tmp_path: Path) -> Path:
    copy = tmp_path / "b.json"
    copy.write_text(BASELINE.read_text())
    return copy


def test_committed_dev_scorecard_does_not_regress() -> None:  # the gate CLAUDE.md rule 5 names
    assert regressions(DEV, load_baseline(BASELINE)) == []


def test_a_drop_beyond_the_tolerance_is_named() -> None:  # relative to whatever the baseline is today
    base = load_baseline(BASELINE)
    msgs = regressions(low_status(round(base.status_accuracy_matched - 0.05, 4)), base)
    assert len(msgs) == 1 and "status accuracy" in msgs[0] and f"{base.status_accuracy_matched:.3f}" in msgs[0]
    assert regressions(low_status(round(base.status_accuracy_matched - 0.005, 4)), base) == []  # within 0.01


def test_an_unmeasured_metric_is_a_regression() -> None:
    msgs = regressions(DEV.model_copy(update={"requirement_recall": None}), load_baseline(BASELINE))
    assert len(msgs) == 1 and "not measured" in msgs[0]


def test_mock_run_writes_neither_file(tmp_path: Path) -> None:  # plan Review Focus 4
    out = record_dev_run(mock_card(), "r1", scorecard_path=tmp_path / "s.json",
                         baseline_path=tmp_path / "b.json", set_baseline=None, today="2026-11-14")
    assert out == [] and not (tmp_path / "s.json").exists() and not (tmp_path / "b.json").exists()


def test_real_run_saves_the_scorecard_and_passes_at_baseline(tmp_path: Path) -> None:
    b = copy_baseline(tmp_path)
    assert record_dev_run(DEV, "r1", scorecard_path=tmp_path / "s.json", baseline_path=b,
                          set_baseline=None, today="2026-11-14") == []
    saved = Scorecard.model_validate_json((tmp_path / "s.json").read_text())
    assert saved.model_copy(update={"pipeline_sha256": None}) == DEV.model_copy(update={"pipeline_sha256": None})


def test_committed_dev_scorecard_passes_the_eval_gates() -> None:  # final review: a failing run is no baseline
    assert eval_gates(DEV) == []


def test_committed_dev_scorecard_was_measured_on_this_pipeline() -> None:  # final review: the gate sees changes
    assert DEV.pipeline_sha256 == pipeline_digest(), (
        "a prompt, rule, knowledge or pipeline file changed since docs/scorecards/dev-lakeview.json was measured: "
        "run `uv run specreview eval dev` (cached replies cost about $0) and commit the new scorecard")


def test_a_saved_scorecard_carries_the_pipeline_digest(tmp_path: Path) -> None:
    b = copy_baseline(tmp_path)
    record_dev_run(DEV, "r1", scorecard_path=tmp_path / "s.json", baseline_path=b, set_baseline=None,
                   today="2026-11-14")
    assert Scorecard.model_validate_json((tmp_path / "s.json").read_text()).pipeline_sha256 == pipeline_digest()


def test_set_baseline_refuses_a_run_that_fails_the_gates(tmp_path: Path) -> None:  # final review, Important 1
    b = copy_baseline(tmp_path)
    before = b.read_text()
    out = record_dev_run(low_status(0.70), "r1", scorecard_path=tmp_path / "s.json", baseline_path=b,
                         set_baseline="probe", today="2026-11-14", gate_failures=["phosphorus trap is comply"])
    assert out and "eval gates" in out[0] and "phosphorus trap is comply" in out[0]
    assert b.read_text() == before and not (tmp_path / "s.json").exists()


def test_a_run_whose_llm_calls_failed_is_not_saved(tmp_path: Path) -> None:  # a bad key must not clobber the record
    b = copy_baseline(tmp_path)
    out = record_dev_run(DEV, "r1", scorecard_path=tmp_path / "s.json", baseline_path=b, set_baseline=None,
                         today="2026-11-14", gate_failures=["LLM calls failed"], llm_failed=True)
    assert out == [] and not (tmp_path / "s.json").exists()


def test_recall_may_not_drop_at_all(tmp_path: Path) -> None:  # final review, Important 2; design 8 keeps 0.966
    base = load_baseline(BASELINE)
    for metric in ("requirement_recall", "mandatory_recall"):
        card = DEV.model_copy(update={metric: round(getattr(base, metric) - 0.005, 4)})
        assert len(regressions(card, base)) == 1, metric
        b = copy_baseline(tmp_path)
        out = record_dev_run(card, "r1", scorecard_path=tmp_path / "s.json", baseline_path=b,
                             set_baseline="x", today="2026-11-14")
        assert out and metric.replace("_", " ") in out[0], metric


def test_real_run_below_baseline_is_saved_and_fails(tmp_path: Path) -> None:
    b = copy_baseline(tmp_path)
    out = record_dev_run(low_status(0.80), "r1", scorecard_path=tmp_path / "s.json", baseline_path=b,
                         set_baseline=None, today="2026-11-14")
    assert len(out) == 1 and (tmp_path / "s.json").exists()


def test_set_baseline_refuses_lower_recall(tmp_path: Path) -> None:  # plan Review Focus 5
    b = copy_baseline(tmp_path)
    before = b.read_text()
    out = record_dev_run(low_recall(0.90), "r1", scorecard_path=tmp_path / "s.json", baseline_path=b,
                         set_baseline="try", today="2026-11-14")
    assert out and "requirement recall" in out[0] and b.read_text() == before


def test_set_baseline_records_reason_run_and_date(tmp_path: Path) -> None:
    b = copy_baseline(tmp_path)
    assert record_dev_run(low_status(0.80), "r9", scorecard_path=tmp_path / "s.json", baseline_path=b,
                          set_baseline="comply rule", today="2026-11-14") == []
    new = load_baseline(b)
    assert (new.status_accuracy_matched, new.run_id, new.set_on, new.reason) == (0.80, "r9", "2026-11-14", "comply rule")


def test_cli_set_baseline_needs_a_real_run(tmp_path: Path, lakeview_pdfs: Path, lakeview_golden: GoldenPackage,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    from spec_review import cli
    shutil.copytree(lakeview_pdfs, tmp_path / "data/raw/dev/lakeview")
    (tmp_path / "data/golden/dev").mkdir(parents=True)
    (tmp_path / "data/golden/dev/lakeview.json").write_text(lakeview_golden.model_dump_json())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DEV_SCORECARD", tmp_path / "s.json")
    monkeypatch.setattr(cli, "BASELINE_FILE", tmp_path / "b.json")
    result = CliRunner().invoke(app, ["eval", "dev", "--set-baseline", "x"])
    assert result.exit_code == 1 and "real run" in result.output and not (tmp_path / "b.json").exists()


def test_eval_dev_judges_with_three_votes_and_records_them(tmp_path: Path, lakeview_pdfs: Path,
                                                         lakeview_golden: GoldenPackage,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:  # owner 2026-11-15
    import json
    shutil.copytree(lakeview_pdfs, tmp_path / "data/raw/dev/lakeview")
    (tmp_path / "data/golden/dev").mkdir(parents=True)
    (tmp_path / "data/golden/dev/lakeview.json").write_text(lakeview_golden.model_dump_json())
    monkeypatch.chdir(tmp_path)
    assert CliRunner().invoke(app, ["eval", "dev"]).exit_code == 0
    assert json.loads((tmp_path / "runs/latest/scorecard.json").read_text())["llm"]["judge_votes"] == 3
    assert CliRunner().invoke(app, ["eval", "dev", "--votes", "1"]).exit_code == 0
    assert json.loads((tmp_path / "runs/latest/scorecard.json").read_text())["llm"]["judge_votes"] == 1
