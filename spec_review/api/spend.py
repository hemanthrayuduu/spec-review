"""Spend caps (review 2026-12-02 item 9): Azure budgets only notify, and the student credit ends the subscription.

Enforced only when a paid provider is active (Azure OpenAI or Azure Document Intelligence); mock runs cost nothing.
A package is refused before any money is spent when its page-based estimate is over the per-run cap, and new jobs
are refused once today's or this month's total (calls already logged, plus the estimate for jobs in flight) would pass
the daily or the monthly cap (owner, 2026-12-24: $10 and $20). Days and months are UTC. A cap of 0 turns that cap off.
A package that already ran to the end under the same settings counts as $0: its replies are cached.

The estimate only decides who gets in: pages say little about cost. What keeps the caps is run_limit, the money a job
may spend, which the model client enforces at every call.
"""

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from spec_review.api.job_child import package_page_count
from spec_review.api.jobs import JOB_FILE, degraded_reason
from spec_review.config import Settings
from spec_review.eval.baseline import pipeline_digest
from spec_review.ingest import package_pdfs

log = logging.getLogger(__name__)
LLM_LOG = "llm_calls.jsonl"
# The settings and knowledge files that change what the models are asked, beside the pipeline's own files.
ASKED_WITH = ("provider_llm", "provider_ocr", "provider_search", "azure_search_index", "azure_openai_chat_deployment",
              "azure_openai_embed_deployment", "azure_openai_judge_deployment", "azure_openai_reasoning_effort",
              "azure_openai_judge_reasoning_effort", "azure_openai_max_completion_tokens",
              "azure_openai_judge_max_completion_tokens", "judge_votes", "match_max_requirements")
KNOWLEDGE_FILES = ("capabilities.csv", "past_exceptions.csv", "company.json", "product_map.yaml")
LEAST_USD = 0.05  # a job with less than this left would hand every item to an engineer, so it is refused instead
REPLAY_USD = 0.01  # what a package that was already paid for may still spend


class SpendRefused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def paid_provider(settings: Settings) -> bool:
    return settings.provider_llm == "azure" or settings.provider_ocr == "azure"


def estimate_cost(pages: int, settings: Settings) -> float:
    return round(pages * settings.estimated_cost_per_page_usd, 2)


def logged_cost(run_dir: Path, period: str | None = None) -> float:
    """Dollars logged in the run's llm_calls.jsonl, only for calls in the UTC period if given: a day (YYYY-MM-DD) or
    a month (YYYY-MM)."""
    path = run_dir / LLM_LOG
    total = 0.0
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    call = json.loads(line)
                    if period is None or str(call["timestamp"]).startswith(period):
                        total += float(call.get("cost_usd", 0.0))
                except (ValueError, KeyError, TypeError):
                    continue  # one bad line never hides the rest
    except OSError:
        pass
    return total


def spent_in(runs_dir: Path, in_flight: dict[str, float], period: str) -> float:
    """Logged cost of the period's calls in every run, but for a run still running, the larger of its estimate and
    what is logged so far, because its remaining calls are not logged yet."""
    total = 0.0
    for log_file in runs_dir.glob(f"*/{LLM_LOG}") if runs_dir.is_dir() else []:
        run_id = log_file.parent.name
        if run_id in in_flight:
            continue
        try:
            if datetime.fromtimestamp(log_file.stat().st_mtime, UTC).strftime("%Y-%m-%d")[:len(period)] < period:
                continue  # last written before the period: no call in it
        except OSError:
            continue
        total += logged_cost(log_file.parent, period)
    for run_id, estimate in in_flight.items():
        total += max(estimate, logged_cost(runs_dir / run_id, period))
    return total


def spent_today(runs_dir: Path, in_flight: dict[str, float], now: datetime | None = None) -> float:
    return spent_in(runs_dir, in_flight, (now or datetime.now(UTC)).strftime("%Y-%m-%d"))


def replay_key(package_dir: Path, settings: Settings) -> str:
    """Names every question the models would be asked about this package: its PDFs (by name and content), the
    pipeline's files, the knowledge rows and the model settings."""
    h = hashlib.sha256(pipeline_digest().encode())
    h.update(json.dumps({k: str(getattr(settings, k)) for k in ASKED_WITH}, sort_keys=True).encode())
    files = [(f.name, f) for name in KNOWLEDGE_FILES if (f := settings.knowledge_dir / name).is_file()]
    files += [(pdf.relative_to(package_dir).as_posix(), pdf) for pdf in package_pdfs(package_dir)]
    for name, path in files:
        with path.open("rb") as stream:
            h.update(name.encode() + b"\0" + hashlib.file_digest(stream, "sha256").digest())
    return h.hexdigest()


def _json(path: Path) -> dict[str, Any]:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def already_paid(runs_dir: Path, key: str) -> bool:
    """Whether a job with this key finished with nothing left to ask. A run that missed calls does not count: the
    next one would pay for them."""
    for job_file in runs_dir.glob(f"*/{JOB_FILE}") if runs_dir.is_dir() else []:
        job = _json(job_file)
        if job.get("status") != "done" or job.get("replay_key") != key or degraded_reason(job_file.parent):
            continue
        match = _json(job_file.parent / "match.json")
        if match and not (match.get("skipped") or match.get("judge_failed") or match.get("search_failed")):
            return True
    return False


def check_spend(package_dir: Path, settings: Settings, in_flight: dict[str, float], key: str = "", *,
                pages: int | None = None) -> float:
    """The package's cost estimate, $0 when its replay key was already paid for; raises SpendRefused (400 per run,
    429 daily or monthly) when a cap would be passed. pages: the count, for a caller that knows it, so this process
    does not have to open a stranger's PDFs."""
    if not paid_provider(settings) or (key and already_paid(settings.runs_dir, key)):
        return 0.0
    pages = package_page_count(package_dir) if pages is None else pages
    estimate = estimate_cost(pages, settings)
    per_run = settings.spend_cap_run_usd
    if per_run and estimate > per_run:
        raise SpendRefused(400, f"Refused: this package has {pages} pages, an estimated ${estimate:.2f} to run, over the "
                                f"per-run cap of ${per_run:.2f} (SPEND_CAP_RUN_USD). Split it into smaller packages, or "
                                "ask the owner to raise the cap.")
    daily = settings.spend_cap_daily_usd
    if daily:
        so_far = spent_today(settings.runs_dir, in_flight)
        if so_far + estimate > daily:
            raise SpendRefused(429, f"Refused: today's spend is ${so_far:.2f} (jobs in progress counted at their "
                                    f"estimates) and this package would add about ${estimate:.2f}, passing the daily cap "
                                    f"of ${daily:.2f} (SPEND_CAP_DAILY_USD). New jobs resume tomorrow (UTC), or ask the "
                                    "owner to raise the cap.")
    monthly = settings.spend_cap_monthly_usd
    if monthly:
        so_far = spent_in(settings.runs_dir, in_flight, datetime.now(UTC).strftime("%Y-%m"))
        if so_far + estimate > monthly:
            raise SpendRefused(429, f"Refused: this month's spend is ${so_far:.2f} (jobs in progress counted at their "
                                    f"estimates) and this package would add about ${estimate:.2f}, passing the monthly "
                                    f"cap of ${monthly:.2f} (SPEND_CAP_MONTHLY_USD). New jobs resume next month (UTC), or "
                                    "ask the owner to raise the cap.")
    return estimate


def run_limit(package_dir: Path, settings: Settings) -> float:
    """What a job starting now may spend: the least of the per-run cap and what is left of today and of this month.
    0 means no limit. Jobs run one at a time, so everything spent before this one is already logged."""
    if not paid_provider(settings):
        return 0.0
    now = datetime.now(UTC)
    left = [settings.spend_cap_run_usd] if settings.spend_cap_run_usd else []
    for cap, period in ((settings.spend_cap_daily_usd, now.strftime("%Y-%m-%d")),
                        (settings.spend_cap_monthly_usd, now.strftime("%Y-%m"))):
        if cap:
            left.append(cap - spent_in(settings.runs_dir, {}, period))
    if not left:
        return 0.0
    if min(left) >= LEAST_USD:
        return min(left)
    if already_paid(settings.runs_dir, replay_key(package_dir, settings)):
        return REPLAY_USD
    raise SpendRefused(429, "Refused: the money for model calls was used up while this package waited. New jobs resume "
                            "when the daily or the monthly cap has room again (UTC).")
