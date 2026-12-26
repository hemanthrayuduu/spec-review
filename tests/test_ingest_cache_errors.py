"""An I/O error on the ingest cache is a cache miss, never a skipped PDF (review 2026-12-02, item 5).

The cache lives on the file share in the hosted app. A PDF that parsed fine must not be listed as "read failed"
because the share hiccuped while the cache was read or written.
"""

from pathlib import Path

import pytest

from spec_review.ingest import ingest_package
from tests.pdf_fixtures import make_pdf


def _package(tmp_path: Path) -> Path:
    make_pdf(tmp_path / "pkg" / "a.pdf", ["<p>The pump shall be submersible.</p>"])
    return tmp_path / "pkg"


def test_an_unwritable_cache_does_not_skip_the_pdf(tmp_path: Path) -> None:
    blocker = tmp_path / "cache"
    blocker.write_text("a file where the cache folder should be")  # mkdir raises an OSError
    res = ingest_package(_package(tmp_path), tessdata=None, cache_dir=blocker)
    assert [d.doc_id for d in res.documents] == ["a"]
    assert res.skipped == [] and res.blocks


def test_an_unreadable_cache_file_is_read_again_from_the_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg, cache = _package(tmp_path), tmp_path / "cache"
    ingest_package(pkg, tessdata=None, cache_dir=cache)  # fills the cache
    real = Path.read_text

    def flaky(self: Path, *a: object, **k: object) -> str:
        if self.suffix == ".json":
            raise OSError(5, "Input/output error")
        return real(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", flaky)
    res = ingest_package(pkg, tessdata=None, cache_dir=cache)
    assert [d.doc_id for d in res.documents] == ["a"] and res.skipped == []
