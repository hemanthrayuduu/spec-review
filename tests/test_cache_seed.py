"""The hosted caches live on the file share and start from the image's copy (2026-11-16).

On Azure the container's own disk is wiped on every deploy and every scale to zero (five idle minutes), so the
cached replies of a $7.67 Avila Beach run were gone before anyone ran it again. The LLM and ingest caches now
live on the share; the replies baked into the image (the Lakeview sample) are copied in at start-up.
"""

import logging
import shutil
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from spec_review import cache_seed
from spec_review.cache_seed import seed_cache, seed_caches, start_cache_seed
from spec_review.config import Settings


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _settings(tmp_path: Path, seed: Path) -> Settings:
    return Settings(_env_file=None, cache_seed_dir=seed, llm_cache_dir=tmp_path / "share/llm",  # type: ignore[call-arg]
                    ingest_cache_dir=tmp_path / "share/ingest")


def test_seed_copies_only_the_files_the_cache_lacks(tmp_path: Path) -> None:
    seed, target = tmp_path / "image", tmp_path / "share"
    _write(seed / "a.json", "baked a")
    _write(seed / "embed" / "e.json", "baked e")
    _write(target / "a.json", "written by a hosted run")
    assert seed_cache(seed, target) == 1
    assert (target / "a.json").read_text() == "written by a hosted run"
    assert (target / "embed" / "e.json").read_text() == "baked e"
    assert seed_cache(seed, target) == 0  # the next start copies nothing


def test_seed_skips_half_written_files_and_leaves_none_behind(tmp_path: Path) -> None:
    seed, target = tmp_path / "image", tmp_path / "share"
    _write(seed / "k.json", "reply")
    _write(seed / "k.0a1b.tmp", "half a reply")
    seed_cache(seed, target)
    assert sorted(p.name for p in target.rglob("*")) == ["k.json"]


def test_a_failed_copy_is_logged_and_the_others_still_land(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                           caplog: pytest.LogCaptureFixture) -> None:
    seed, target = tmp_path / "image", tmp_path / "share"
    _write(seed / "bad.json", "x")
    _write(seed / "good.json", "y")
    real = shutil.copyfile

    def flaky(src: Path, dst: Path) -> object:
        if Path(src).name == "bad.json":
            raise OSError("share unavailable")
        return real(src, dst)

    monkeypatch.setattr(cache_seed.shutil, "copyfile", flaky)
    with caplog.at_level(logging.WARNING, logger="spec_review.cache"):
        assert seed_cache(seed, target) == 1
    assert sorted(p.name for p in target.iterdir()) == ["good.json"]
    assert "1 file" in caplog.text and "share unavailable" in caplog.text


def test_seed_caches_fills_the_llm_and_ingest_caches_from_the_image(tmp_path: Path) -> None:
    seed = tmp_path / "image"
    _write(seed / "llm" / "r.json", "reply")
    _write(seed / "ingest" / "d-1b-1-noocr.json", "document")
    assert seed_caches(_settings(tmp_path, seed)) == {"llm": 1, "ingest": 1}
    assert (tmp_path / "share/llm/r.json").is_file() and (tmp_path / "share/ingest/d-1b-1-noocr.json").is_file()


def test_nothing_is_seeded_when_the_cache_is_the_image_copy(tmp_path: Path) -> None:
    seed = tmp_path / ".cache"
    _write(seed / "llm" / "r.json", "reply")
    same = Settings(_env_file=None, cache_seed_dir=seed, llm_cache_dir=seed / "llm",  # type: ignore[call-arg]
                    ingest_cache_dir=seed / "ingest")
    assert seed_caches(same) == {}
    assert start_cache_seed(Settings(_env_file=None)) is None  # type: ignore[call-arg]  # local: no seed folder


def test_a_missing_seed_folder_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="spec_review.cache"):
        assert seed_caches(_settings(tmp_path, tmp_path / "nowhere")) == {}
    assert "nowhere" in caplog.text


def test_the_seed_runs_in_the_background(tmp_path: Path) -> None:
    seed = tmp_path / "image"
    _write(seed / "llm" / "r.json", "reply")
    thread = start_cache_seed(_settings(tmp_path, seed))
    assert isinstance(thread, threading.Thread) and thread.daemon
    thread.join(10)
    assert (tmp_path / "share/llm/r.json").read_text() == "reply"


def test_serve_starts_seeding_the_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from spec_review.cli import app

    seed = tmp_path / "image"
    _write(seed / "ingest" / "d.json", "document")
    for name, value in (("CACHE_SEED_DIR", seed), ("LLM_CACHE_DIR", tmp_path / "share/llm"),
                        ("INGEST_CACHE_DIR", tmp_path / "share/ingest")):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    result = CliRunner().invoke(app, ["serve"])
    assert result.exit_code == 0, result.output
    for thread in [t for t in threading.enumerate() if t.name == cache_seed.THREAD_NAME]:
        thread.join(10)
    assert (tmp_path / "share/ingest/d.json").read_text() == "document"
