"""Moving a finished folder into place on a network share."""

import errno
import os
from pathlib import Path

import pytest

from spec_review.public import folders


def _made(tmp_path: Path) -> tuple[Path, Path]:
    tmp = tmp_path / ".making"
    tmp.mkdir()
    (tmp / "review.json").write_text("{}")
    return tmp, tmp_path / "review"


@pytest.mark.parametrize("code", [errno.EACCES, errno.EBUSY, errno.EPERM])
def test_a_rename_the_share_refuses_for_a_moment_is_tried_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    """A network share refuses to rename a folder while one of its files is still being closed. A finished review would
    have shown as failed."""
    tmp, target = _made(tmp_path)
    real, refused, waits = os.replace, [code, code], []

    def replace(a: object, b: object) -> None:
        if refused:
            raise OSError(refused.pop(), "refused")
        real(a, b)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", replace)
    folders.move_in(tmp, target, wait=waits.append)
    assert (target / "review.json").is_file() and not tmp.exists() and len(waits) == 2


def test_a_rename_that_keeps_failing_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp, target = _made(tmp_path)
    waits: list[float] = []

    def replace(a: object, b: object) -> None:
        raise PermissionError(errno.EACCES, "refused")

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(PermissionError):
        folders.move_in(tmp, target, wait=waits.append)
    assert 5 <= sum(waits) <= 30


def test_another_kind_of_failure_is_not_tried_again(tmp_path: Path) -> None:
    waits: list[float] = []
    with pytest.raises(FileNotFoundError):
        folders.move_in(tmp_path / "nothing", tmp_path / "review", wait=waits.append)
    assert waits == []


def test_a_finished_review_and_its_drafts_are_moved_in_that_way() -> None:
    root = Path(folders.__file__).parent
    for name in ("export.py", "work.py"):
        text = (root / name).read_text()
        assert "move_in(" in text and "os.replace(" not in text, name
