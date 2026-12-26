"""The dev no-regression gate (design 2026-11-14 section 8): it replaced the Phase 4 freeze on 2026-11-14.

Every real `eval dev` run saves its scorecard (docs/scorecards/dev-lakeview.json), and its metrics are compared
with the recorded baseline (docs/scorecards/dev-baseline.json). A new baseline is recorded only on purpose,
with a reason, and never one with lower recall than the current one.
"""

import hashlib
from collections.abc import Sequence
from pathlib import Path

from spec_review.config import REPO_ROOT
from spec_review.eval.scorecard import Scorecard
from spec_review.models import ContractModel

METRICS = ("requirement_recall", "mandatory_recall", "status_accuracy_matched")
RECALL_METRICS = ("requirement_recall", "mandatory_recall")
TOLERANCE = 0.01  # status accuracy only, about 2 of 224 matched Lakeview items: fresh replies vary between runs
# Everything that shapes pipeline results (the scoring code in spec_review/eval is left out on purpose). A committed
# dev scorecard measured on other files than these no longer vouches for the pipeline.
PIPELINE = ("ingest", "segment", "filter", "extract", "match", "brief", "knowledge", "llm")


def pipeline_files(root: Path = REPO_ROOT) -> list[Path]:
    files = [p for pkg in PIPELINE for p in (root / "spec_review" / pkg).rglob("*")
             if p.is_file() and "__pycache__" not in p.parts and not p.name.startswith(".")]
    files += [root / "spec_review/pipeline.py", root / "spec_review/models.py"]
    # The public engine's image has no reference rows: it works with a company pack only.
    files += [p for name in ("capabilities.csv", "past_exceptions.csv") if (p := root / "data/knowledge" / name).is_file()]
    return sorted(files)


def pipeline_digest(root: Path = REPO_ROOT) -> str:
    h = hashlib.sha256()
    for p in pipeline_files(root):
        h.update(p.relative_to(root).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


class Baseline(ContractModel):
    requirement_recall: float
    mandatory_recall: float
    status_accuracy_matched: float
    run_id: str
    set_on: str  # ISO date
    reason: str


def load_baseline(path: Path) -> Baseline:
    return Baseline.model_validate_json(path.read_text(encoding="utf-8"))


def _label(metric: str) -> str:
    return metric.removesuffix("_matched").replace("_", " ")


def _value(card: Scorecard, metric: str) -> float | None:
    if metric == "status_accuracy_matched":
        return card.status.accuracy_matched if card.status is not None else None
    value: float | None = getattr(card, metric)
    return value


def regressions(card: Scorecard, baseline: Baseline, metrics: tuple[str, ...] = METRICS,
                tolerance: float = TOLERANCE) -> list[str]:
    """One message per metric that is unmeasured or below its baseline.

    Recall may not drop at all (design section 8: requirement recall keeps its baseline): extraction replies are
    cached, so an unchanged extractor gives the same recall. The tolerance applies to status accuracy only.
    """
    out = []
    for metric in metrics:
        value, base = _value(card, metric), getattr(baseline, metric)
        allowed = 0.0 if metric in RECALL_METRICS else tolerance
        if value is None:
            out.append(f"{_label(metric)} was not measured")
        elif value < base - allowed:
            out.append(f"{_label(metric)} {value:.3f} is below the baseline {base:.3f} (run {baseline.run_id})")
    return out


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def record_dev_run(card: Scorecard, run_id: str, *, scorecard_path: Path, baseline_path: Path,
                   set_baseline: str | None, today: str, gate_failures: Sequence[str] = (),
                   llm_failed: bool = False) -> list[str]:
    """Save a real dev run's scorecard and gate it on the baseline, or record it as the new baseline.

    A mock run writes nothing: mock metrics are never accuracy. A run whose LLM calls failed is not saved either,
    so a bad key never replaces the record. A run that fails the eval gates never becomes the baseline. The saved
    scorecard carries the pipeline digest it was measured on. Returns the failure messages.
    """
    if card.llm.provider == "mock":
        return ["a baseline needs a real run"] if set_baseline is not None else []
    if llm_failed:
        return []  # the caller already reports the LLM failure among the gate failures
    current = load_baseline(baseline_path)
    stamped = card.model_copy(update={"pipeline_sha256": pipeline_digest()})
    if set_baseline is not None:
        if gate_failures:
            return [f"a baseline needs a run that passes the eval gates ({'; '.join(gate_failures)})"]
        values = {m: _value(card, m) for m in METRICS}
        problems = regressions(card, current, RECALL_METRICS)  # status accuracy may move; recall may not drop
        problems += [f"{_label(m)} was not measured" for m in METRICS if m not in RECALL_METRICS and values[m] is None]
        if problems:
            return problems
        new = Baseline.model_validate({**values, "run_id": run_id, "set_on": today, "reason": set_baseline})
        _write(scorecard_path, stamped.model_dump_json(indent=2) + "\n")
        _write(baseline_path, new.model_dump_json(indent=2) + "\n")
        return []
    _write(scorecard_path, stamped.model_dump_json(indent=2) + "\n")
    return regressions(card, current)
