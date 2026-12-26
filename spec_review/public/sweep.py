"""Deletes what visitors uploaded and what was made from it, on the date they were told.

A review's folders go together: the published review, the uploaded files, and the run. Of the run, only llm_calls.jsonl
stays for two months, because the monthly cap counts from it; it holds token counts and costs, and none of the
visitor's text. The caches hold page text and model replies, so their files go at the same age.

Everything here works inside one folder, the engine's own, and _delete refuses whatever is not in it.
"""

import logging
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from spec_review.api.spend import LLM_LOG
from spec_review.public.folders import PUBLISHED, caches
from spec_review.public.status import STATUS_FILE, ReviewStatus, is_token

COSTS_KEPT = timedelta(days=62)  # longer than any month a cap can still count
log = logging.getLogger("spec_review.public")


def _delete(path: Path, engine_dir: Path) -> None:
    """The only place that deletes. A link stays, and so does anything a link has led to outside the engine's folder."""
    if path.is_symlink() or not path.resolve().is_relative_to(engine_dir):
        return
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _review_folders(root: Path) -> Iterator[Path]:
    for path in list(root.iterdir()) if root.is_dir() else []:
        if is_token(path.name) and path.is_dir() and not path.is_symlink():
            yield path


def _changed(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, UTC)


def _is_due(folder: Path, published: Path, keep: timedelta, now: datetime) -> bool:
    """By the date in the review's status. Without a readable one, by the folder's own age. A folder that vanishes
    in this moment is an upload the engine just refused."""
    try:
        status = (published / folder.name / STATUS_FILE).read_text(encoding="utf-8")
        return now >= ReviewStatus.model_validate_json(status).expires
    except (OSError, ValueError):
        pass
    try:
        return now >= _changed(folder) + keep
    except OSError:
        return False


def _delete_run(run: Path, engine_dir: Path, now: datetime) -> None:
    costs = run / LLM_LOG
    if not costs.is_file() or now >= _changed(costs) + COSTS_KEPT:
        return _delete(run, engine_dir)
    for path in list(run.iterdir()):
        if path != costs:
            _delete(path, engine_dir)


def sweep(engine_dir: Path, keep: timedelta, now: datetime) -> int:
    """Delete what is past its date under engine_dir; returns how many reviews went. What cannot be deleted now waits
    for the next sweep: the gateway does not serve an expired review anyway."""
    engine_dir = engine_dir.resolve()
    published, uploads, runs = (engine_dir / name for name in (PUBLISHED, "uploads", "runs"))
    due = {folder.name for root in (published, uploads, runs) for folder in _review_folders(root)
           if _is_due(folder, published, keep, now)}
    gone = 0
    for token in sorted(due):
        was_there = (published / token).is_dir()
        try:
            _delete(uploads / token, engine_dir)
            if (runs / token).is_dir():
                _delete_run(runs / token, engine_dir, now)
            _delete(published / token, engine_dir)  # last: its status says when the rest is due
            gone += was_there
        except OSError as exc:
            log.warning("an expired review was not deleted; the next sweep tries again: %s", type(exc).__name__)
    for cache in caches(engine_dir).values():
        for path in list(cache.rglob("*")) if cache.is_dir() else []:
            try:
                if path.is_file() and now >= _changed(path) + keep:
                    _delete(path, engine_dir)
            except OSError as exc:
                log.warning("a cached file was not deleted; the next sweep tries again: %s", type(exc).__name__)
    return gone
