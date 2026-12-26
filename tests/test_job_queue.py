"""The queue as the public engine uses it: the review's address is its run id, and a waiting visitor sees their place."""

import threading
from pathlib import Path

import pytest

from spec_review.api.jobs import JobManager
from spec_review.runs import RunWriter


def test_a_job_can_be_given_its_run_id(tmp_path: Path) -> None:
    seen: list[str] = []
    jobs = JobManager(tmp_path, lambda package_dir, writer: seen.append(writer.run_id))
    job = jobs.submit(tmp_path / "pkg", run_id="ab" * 16)
    jobs.wait(job.job_id, timeout=5)
    assert job.run_id == "ab" * 16 and seen == ["ab" * 16]
    assert jobs.submit(tmp_path / "pkg").run_id not in (None, "ab" * 16)  # without one, it still makes its own


def test_a_run_id_is_used_once(tmp_path: Path) -> None:
    jobs = JobManager(tmp_path, lambda package_dir, writer: None)
    jobs.wait(jobs.submit(tmp_path / "pkg", run_id="ab" * 16).job_id, timeout=5)
    with pytest.raises(ValueError, match="already"):
        jobs.submit(tmp_path / "pkg", run_id="ab" * 16)


def test_ahead_counts_the_jobs_before_this_one(tmp_path: Path) -> None:
    go = threading.Event()

    def runner(package_dir: Path, writer: RunWriter) -> None:
        go.wait(5)

    jobs = JobManager(tmp_path, runner)
    made = [jobs.submit(tmp_path / "pkg", run_id=name) for name in ("first", "second", "third")]
    assert [jobs.ahead(n) for n in ("first", "second", "third")] == [0, 1, 2] and jobs.in_queue() == 3
    go.set()
    for job in made:
        jobs.wait(job.job_id, timeout=5)
    assert [jobs.ahead(n) for n in ("first", "third", "unknown")] == [0, 0, 0] and jobs.in_queue() == 0
