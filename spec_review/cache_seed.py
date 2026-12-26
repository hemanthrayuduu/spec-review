"""Copy the image's cached replies into the persistent caches (hosted: folders on the Azure file share).

The container's own disk is wiped on every deploy and every scale to zero, so the hosted caches live on the share.
The image still carries the cache this machine built (the Lakeview sample replays from it at $0); at start-up its
files are copied to the share, each one only if the share lacks it, so replies written by hosted runs are kept.
"""

import logging
import os
import shutil
import threading
import uuid
from pathlib import Path

from spec_review.config import Settings

THREAD_NAME = "cache-seed"
logger = logging.getLogger("spec_review.cache")


def seed_cache(seed: Path, target: Path) -> int:
    """Copy each file under seed that target lacks at the same relative path; return how many were copied.

    Half-written *.tmp files are skipped. Each copy is written aside and moved in whole, so a stop mid-copy never
    leaves a damaged reply behind. A file that fails to copy is logged and left for the next start.
    """
    by_folder: dict[Path, list[Path]] = {}
    for src in sorted(p for p in seed.rglob("*") if p.is_file() and p.suffix != ".tmp"):
        by_folder.setdefault(src.parent.relative_to(seed), []).append(src)
    copied, failed, first_error = 0, 0, ""
    for rel, files in by_folder.items():
        folder = target / rel
        # One listing per folder, not one lookup per file: on the share each lookup is a network round trip.
        have = {entry.name for entry in os.scandir(folder)} if folder.is_dir() else set()
        for src in (f for f in files if f.name not in have):
            dst = folder / src.name
            tmp = folder / f"{src.name}.{uuid.uuid4().hex}.tmp"
            try:
                folder.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, tmp)
                tmp.replace(dst)
                copied += 1
            except OSError as exc:
                failed += 1
                first_error = first_error or f"{src.name}: {exc}"
                tmp.unlink(missing_ok=True)
    if failed:
        logger.warning("cache seed: %d file%s from %s not copied to %s (first: %s); the next start tries again",
                       failed, "" if failed == 1 else "s", seed, target, first_error)
    return copied


def seed_caches(settings: Settings) -> dict[str, int]:
    """Seed the LLM and ingest caches from settings.cache_seed_dir/llm and /ingest. Files copied, by cache name."""
    seed = settings.cache_seed_dir
    if seed is None:
        return {}
    if not seed.is_dir():
        logger.warning("cache seed: CACHE_SEED_DIR %s is not a folder; nothing seeded", seed)
        return {}
    copied: dict[str, int] = {}
    for name, target in (("llm", settings.llm_cache_dir), ("ingest", settings.ingest_cache_dir)):
        src = seed / name
        if src.is_dir() and src.resolve() != target.resolve():
            copied[name] = seed_cache(src, target)
    logger.info("cache seed from %s done: %s", seed, copied)
    return copied


def start_cache_seed(settings: Settings) -> threading.Thread | None:
    """Seed in the background, so the API answers at once; None when no seed folder is set (local runs)."""
    if settings.cache_seed_dir is None:
        return None

    def run() -> None:
        try:
            seed_caches(settings)
        except OSError as exc:  # the share went away mid-seed: the API still serves, the next start tries again
            logger.warning("cache seed stopped: %s", exc)

    thread = threading.Thread(target=run, name=THREAD_NAME, daemon=True)
    thread.start()
    return thread
