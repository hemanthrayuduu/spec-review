"""Background package jobs: one at a time, with stage-by-stage progress (spec 5, layer 2).

Each run folder keeps job.json, so whoever lists runs knows whether the job finished, failed, or was still
running when the API stopped; the job itself lives only in this process's memory.
"""

import json
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

from spec_review.api.keepawake import KeepAwake
from spec_review.pipeline import PIPELINE_STAGES
from spec_review.runs import RunWriter, new_run_id, write_atomic

Runner = Callable[[Path, RunWriter], object]
JOB_FILE = "job.json"
log = logging.getLogger(__name__)


class Job(BaseModel):
    job_id: str
    package_id: str
    status: Literal["queued", "running", "done", "failed"] = "queued"
    stage: str | None = None
    stages_done: int = 0
    stages_total: int = len(PIPELINE_STAGES)
    run_id: str | None = None
    error: str | None = None
    started: datetime | None = None
    finished: datetime | None = None
    estimated_cost_usd: float = 0.0  # the page-based estimate the spend cap used; 0 for mock runs
    degraded: bool = False  # finished, but some extraction groups failed: the run is incomplete
    degraded_reason: str | None = None


def degraded_reason(run_dir: Path) -> str | None:
    """Why a finished run is incomplete: verify.json counts extraction groups whose model call failed. A run
    without a readable verify.json (older runs, fake runners) is not called degraded."""
    try:
        failed = json.loads((run_dir / "verify.json").read_text(encoding="utf-8")).get("groups_failed", 0)
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(failed, int) or failed <= 0:
        return None
    return (f"{failed} extraction group{'' if failed == 1 else 's'} failed, so some requirements may be missing; "
            "their candidates are listed as needing an engineer.")


class JobManager:
    def __init__(self, runs_dir: Path, runner: Runner, keepawake: KeepAwake | None = None) -> None:
        self.runs_dir = runs_dir
        self._keepawake = keepawake  # hosted: keeps the API from scaling to zero while a job runs
        self.runner = runner
        self._jobs: dict[str, Job] = {}
        self._futures: dict[str, Future[None]] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="package-job")

    def submit(self, package_dir: Path, estimated_cost_usd: float = 0.0, replay_key: str = "",
               run_id: str | None = None) -> Job:
        """replay_key goes into the finished job's record, so the spend check knows this package was paid for. run_id
        names the run folder; the public engine passes the review's address."""
        job_id = uuid4().hex[:12]
        job = Job(job_id=job_id, package_id=package_dir.name, run_id=run_id or f"{new_run_id()}-{job_id[:6]}",
                  estimated_cost_usd=estimated_cost_usd)
        with self._lock:
            if any(j.run_id == job.run_id for j in self._jobs.values()):
                raise ValueError("this run id already has a job")
            self._jobs[job_id] = job
            self._futures[job_id] = self._pool.submit(self._run, job_id, package_dir, replay_key)
        if self._keepawake is not None:
            self._keepawake.start(self.active)
        return job.model_copy()

    def _update(self, job_id: str, **fields: object) -> None:
        with self._lock:
            self._jobs[job_id] = self._jobs[job_id].model_copy(update=fields)

    def _run(self, job_id: str, package_dir: Path, replay_key: str) -> None:
        seen: set[str] = set()

        def on_write(stage: str) -> None:
            seen.add(stage)
            self._update(job_id, stage=stage, stages_done=len(seen & set(PIPELINE_STAGES)))

        run_id = self._jobs[job_id].run_id
        assert run_id is not None
        try:
            self._update(job_id, status="running", started=datetime.now(UTC))
            self._record(run_id, status="running", job_id=job_id)
            self.runner(package_dir, RunWriter(run_id, root=self.runs_dir, on_write=on_write))
        except BaseException as exc:  # the job reports any failure; it must never take the API down or stay "running"
            log.exception("job %s (run %s) failed", job_id, run_id)
            error = f"{type(exc).__name__}: {exc}"
            self._update(job_id, status="failed", error=error, finished=datetime.now(UTC))
            self._try_record(run_id, status="failed", job_id=job_id, error=error)
            if not isinstance(exc, Exception):
                raise
        else:
            reason = degraded_reason(self.runs_dir / run_id)
            self._update(job_id, status="done", finished=datetime.now(UTC), degraded=reason is not None,
                         degraded_reason=reason)
            self._try_record(run_id, status="done", job_id=job_id, **({"replay_key": replay_key} if replay_key else {}))

    def _try_record(self, run_id: str, **fields: str) -> None:
        """The final job.json write: the in-memory status is already final, so a share hiccup is only logged."""
        try:
            self._record(run_id, **fields)
        except OSError:
            log.exception("could not write %s for run %s", JOB_FILE, run_id)

    def _record(self, run_id: str, **fields: str) -> None:
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(run_dir / JOB_FILE, json.dumps(fields))

    def active(self) -> bool:
        """Whether this process has any job queued or running."""
        with self._lock:
            return any(j.status in ("queued", "running") for j in self._jobs.values())

    def _unfinished(self) -> list[str | None]:
        """Run ids of the jobs queued or running, in the order they run."""
        return [j.run_id for j in self._jobs.values() if j.status in ("queued", "running")]

    def in_queue(self) -> int:
        """Jobs queued or running in this process."""
        with self._lock:
            return len(self._unfinished())

    def ahead(self, run_id: str) -> int:
        """Jobs that finish before this run's job does; 0 when it runs, is done, or is not known."""
        with self._lock:
            waiting = self._unfinished()
        return waiting.index(run_id) if run_id in waiting else 0

    def in_flight_estimates(self) -> dict[str, float]:
        """Run id to estimated cost, for every job queued or running in this process."""
        with self._lock:
            return {j.run_id: j.estimated_cost_usd for j in self._jobs.values()
                    if j.run_id and j.status in ("queued", "running")}

    def running(self, run_id: str) -> bool:
        """Whether this process has the run's job queued or running."""
        with self._lock:
            return any(j.run_id == run_id and j.status in ("queued", "running") for j in self._jobs.values())

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
        return job.model_copy() if job else None

    def wait(self, job_id: str, timeout: float) -> Job:
        self._futures[job_id].result(timeout=timeout)
        job = self.get(job_id)
        assert job is not None
        return job
