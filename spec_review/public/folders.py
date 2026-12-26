"""The one folder the public engine writes to.

Visitors' uploads are deleted by age, so nothing else may ever be in the same place: on the owner's machine the usual
settings point at months of paid model replies. Whatever RUNS_DIR, LLM_CACHE_DIR and the others say, the engine works
under ENGINE_DIR, and the sweep deletes nowhere else.
"""

import errno
import os
import time
from collections.abc import Callable
from pathlib import Path

from spec_review.config import Settings

PUBLISHED = "published"  # what the gateway serves: a status and a review for each upload, and the budget
_FOR_A_MOMENT = (errno.EACCES, errno.EBUSY, errno.EPERM)


def caches(engine_dir: Path) -> dict[str, Path]:
    """By setting: the text read from uploaded pages, and the models' replies about it."""
    return {f"{name}_cache_dir": engine_dir / "cache" / name for name in ("llm", "ingest", "docintel")}


def in_own_folder(settings: Settings) -> Settings:
    root = settings.engine_dir.resolve()
    return settings.model_copy(update={"engine_dir": root, "runs_dir": root / "runs", "uploads_dir": root / "uploads",
                                       **caches(root)})


def move_in(tmp: Path, target: Path, wait: Callable[[float], None] = time.sleep) -> None:
    """Rename a finished folder to its place. A network share can refuse that for a moment, while one of the files in it
    is still being closed, so it is tried again for some seconds."""
    for seconds in (0.2, 0.5, 1, 2, 4, 8):
        try:
            return os.replace(tmp, target)
        except OSError as exc:
            if exc.errno not in _FOR_A_MOMENT:
                raise
            wait(seconds)
    os.replace(tmp, target)
