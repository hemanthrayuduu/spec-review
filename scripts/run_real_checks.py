"""The checks on real bids. Each one runs once, on the pipeline frozen at the tag real-check-freeze.

    uv run python scripts/run_real_checks.py san_luis   # two purchase requests, real model calls, at most $3 for both
    uv run python scripts/run_real_checks.py manor      # a 660-page plant book, filter only, $0

Each result goes to docs/scorecards/real-checks.json as soon as it comes out, so a failure in the second request cannot
lose the first one. A request or a book that has a result, or a pipeline or an answer key that changed since the tag, is
refused: a second run would turn a check into something to tune on.
"""

import csv
import json
import random
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import typer

from scripts.check_filter import measure
from spec_review.config import REPO_ROOT, Settings, get_settings
from spec_review.eval.baseline import PIPELINE
from spec_review.eval.real_bid import clauses_listed, load_labels, load_real_bids, sections_read
from spec_review.filter.relevance import product_map_for
from spec_review.llm.client import LLMCall
from spec_review.models import ExtractResult
from spec_review.pipeline import run_package, run_read
from spec_review.runs import RunWriter

TAG = "real-check-freeze"
RAW = REPO_ROOT / "data/raw/check"
KEYS = REPO_ROOT / "data/golden/real"
RESULT = REPO_ROOT / "docs/scorecards/real-checks.json"
RUNS = REPO_ROOT / "runs"
PACK = REPO_ROOT / "data/packs/larkmere"
CEILING_USD = 2.9  # for both requests: calls already under way when it is reached still finish, so $3 holds
RESERVE_USD = 1.0  # of it, for each request still to come: the first one cannot use up the money of the second
SAMPLE, SEED = 50, 7
FROZEN = (*(f"spec_review/{p}" for p in PIPELINE), "spec_review/pipeline.py", "spec_review/models.py", "spec_review/config.py",
          "spec_review/eval/real_bid.py", "data/knowledge", "data/packs", "data/golden/real/manor_sections.csv",
          "data/golden/real/san_luis.json", "scripts/run_real_checks.py", "scripts/check_filter.py")


class RealCheckError(RuntimeError):
    pass


def guard(names: list[str], result: Path, changed: list[str]) -> list[str]:
    """The names without a result yet. Refuses when all have one, or when anything the tag froze has changed."""
    known = json.loads(result.read_text(encoding="utf-8")) if result.is_file() else {}
    left = [n for n in names if n not in known]
    if not left:
        raise RealCheckError(f"{', '.join(names)} already ran, and it runs once: {result}")
    if changed:
        raise RealCheckError(f"changed since the tag {TAG}: {', '.join(changed)}")
    return left


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout


def changed_since_freeze() -> list[str]:
    """Tracked changes, committed or not, and new files, under what the tag froze. Fails when there is no tag."""
    new = _git("ls-files", "--others", "--exclude-standard", "--", *FROZEN)
    return sorted({*_git("diff", "--name-only", TAG, "--", *FROZEN).splitlines(), *new.splitlines()})


def _record(name: str, found: dict[str, Any]) -> None:
    known = json.loads(RESULT.read_text(encoding="utf-8")) if RESULT.is_file() else {}
    known[name] = {"ran_on": datetime.now(UTC).date().isoformat(), "pipeline": _git("rev-parse", "--short", f"{TAG}^{{commit}}").strip()} | found
    RESULT.write_text(json.dumps(known, indent=2) + "\n", encoding="utf-8")


def manor() -> None:
    guard(["manor"], RESULT, changed_since_freeze())
    settings = Settings(_env_file=None, provider_llm="mock", provider_ocr="local")  # type: ignore[call-arg]
    with TemporaryDirectory() as tmp:
        read = run_read(RAW / "manor_wwtp_phase2", RunWriter("manor", root=Path(tmp)), settings)
    if not read.ingest.pages:
        raise RealCheckError(f"no page was read under {RAW}")
    decisions = read.filter.decisions
    book = measure(read.segment, decisions, product_map_for(settings.knowledge_dir), len(read.ingest.pages))
    labels = load_labels(KEYS / "manor_sections.csv")
    _record("manor", {"book": book.model_dump(), "sections": sections_read(labels, read.segment.sections, decisions)})


def _run_dir(package_id: str) -> Path:
    return RUNS / f"real-{package_id}"


def _calls(package_id: str) -> list[LLMCall]:
    """Every call made for a request, a failed attempt's included."""
    log = _run_dir(package_id) / "llm_calls.jsonl"
    return [LLMCall.model_validate_json(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


def _write_sample(package_ids: list[str]) -> None:
    """Items for the owner to mark, without the tool's own verdict. counts: is this really a requirement, yes or no."""
    rows = []
    for pid in package_ids:
        extract = ExtractResult.model_validate_json((_run_dir(pid) / "extract.json").read_text(encoding="utf-8"))
        rows += [(pid, r.page, r.source_text) for r in extract.requirements]
    with (KEYS / "san_luis_sample.csv").open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        out.writerow(["request", "page", "text", "counts"])
        out.writerows([*r, ""] for r in random.Random(SEED).sample(rows, min(SAMPLE, len(rows))))


def san_luis() -> None:
    bids = load_real_bids(KEYS / "san_luis.json")
    names = [b.package_id for b in bids]
    left = guard(names, RESULT, changed_since_freeze())
    for bid in (b for b in bids if b.package_id in left):
        pid = bid.package_id
        left.remove(pid)
        before = _calls(pid)
        spent = sum(c.cost_usd for name in names for c in _calls(name))
        limit = max(CEILING_USD - spent - RESERVE_USD * len(left), 0.01)  # never 0: that means no limit
        # Search in memory: the shared index on Azure serves the live site.
        settings = get_settings().model_copy(update={"knowledge_dir": PACK, "judge_votes": 1, "provider_search": "memory",
                                                     "llm_run_limit_usd": limit})
        started = time.time()
        out = run_package(RAW / pid, RunWriter(f"real-{pid}", root=RUNS), settings)
        calls = _calls(pid)[len(before):]
        answered = [c for c in calls if c.ok]
        if out.provider == "mock" or not answered:
            raise RealCheckError(f"{pid}: no model answered, so nothing was measured: check .env")
        cost = sum(c.cost_usd for c in calls)
        _record(pid, clauses_listed(bid, out.extract, out.candidates).model_dump() | {
            "pages": out.read.coverage.pages_total, "candidates": len(out.candidates.candidates),
            "groups_failed": out.verify.groups_failed, "stopped_by_ceiling": cost >= limit,
            "cost_usd": round(cost, 3), "seconds": round(time.time() - started),
            "models": sorted({c.model for c in answered}), "prompts": sorted({c.prompt_id for c in answered})})
    _write_sample(names)


def main(name: Literal["san_luis", "manor"]) -> None:
    try:
        {"san_luis": san_luis, "manor": manor}[name]()
    except (RealCheckError, subprocess.CalledProcessError) as exc:
        typer.echo(f"Not run: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(RESULT.read_text(encoding="utf-8"))


if __name__ == "__main__":
    typer.run(main)
