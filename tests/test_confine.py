"""What a process gives up when a stranger's PDF is opened in it, or next to it (security review, 2026-12-25)."""

import ctypes
import errno
import json
import os
import struct
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from public_fixtures import KEY, LARKMERE, TOKEN, engine_settings
from spec_review import config
from spec_review.api import confine
from spec_review.config import Settings
from spec_review.public import engine as engine_module
from spec_review.public import work
from spec_review.public.http import KEY_HEADER
from spec_review.public.work import Allowance, run_work

SECRETS = [name for name, field in Settings.model_fields.items() if isinstance(field.default, SecretStr)]


def _environment(_: str) -> str:
    return json.dumps(dict(os.environ))


def _writes(folder: str) -> str:
    try:
        (Path(folder) / "big.bin").write_bytes(bytes(3_000_000))
    except OSError as exc:
        return errno.errorcode[exc.errno or 0]
    return "written"


def _starts_another(_: str) -> str:
    try:
        if os.fork() == 0:
            os._exit(0)
    except OSError as exc:
        return errno.errorcode[exc.errno or 0]
    return "started"


def _fills_memory(_: str) -> str:
    held = []
    try:
        for _n in range(100):
            held.append(bytearray(10_000_000))
    except MemoryError:
        return f"stopped at {len(held) * 10} MB"
    return "had 1 GB"


def _tries_everything(own: str, other: str, target: str) -> str:
    """What code from a hostile PDF would do first: read another visitor's upload, change their review, empty the spend log."""
    import tempfile

    def works(do: Any) -> bool:
        try:
            do()
        except PermissionError:
            return False
        return True

    return json.dumps({
        "read its own upload": works(lambda: (Path(own) / "specs.pdf").read_bytes()),
        "write its result": works(lambda: (Path(target) / "made").mkdir()) and works(lambda: (Path(target) / "made" / "a.txt").write_text("x")),
        "move its result in": works(lambda: (Path(target) / "made").rename(Path(target) / "drafts")),
        "use a scratch file": works(lambda: tempfile.NamedTemporaryFile().write(b"x")),
        "load more of the program": works(lambda: __import__("xml.dom.minidom")),
        "change its own upload": works(lambda: (Path(own) / "specs.pdf").write_bytes(b"")),
        "read another's upload": works(lambda: (Path(other) / "specs.pdf").read_bytes()),
        "list the others": works(lambda: os.listdir(Path(other).parent)),
        "change another's upload": works(lambda: (Path(other) / "specs.pdf").write_bytes(b"")),
        "delete another's upload": works(lambda: (Path(other) / "specs.pdf").unlink())})


def test_no_child_inherits_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Code inside the process that only counts pages could read every key from its environment."""
    assert len(SECRETS) >= 4
    for name in SECRETS:
        monkeypatch.setenv(name.upper(), "made-up-secret")
    monkeypatch.setenv("azure_openai_key", "made-up-secret")  # settings are read in any case
    monkeypatch.setenv("IDENTITY_HEADER", "made-up-secret")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.invalid")
    confine.hide_keys()
    seen = json.loads(run_work(engine_settings(tmp_path, job_in_subprocess=True), _environment, "", allowed=Allowance(1, 500)))
    assert "made-up-secret" not in seen.values()
    assert seen["AZURE_OPENAI_ENDPOINT"] == "https://example.invalid"


def test_the_engine_hides_its_keys_once_it_has_read_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "ENV_FILE", None)
    for name, value in {"ENGINE_KEY": KEY, "ENGINE_DIR": str(tmp_path / "engine"), "KNOWLEDGE_DIR": str(LARKMERE)}.items():
        monkeypatch.setenv(name, value)
    hidden: list[bool] = []
    monkeypatch.setattr(confine, "hide_memory", lambda: hidden.append(True))
    client = TestClient(engine_module.app())
    assert "ENGINE_KEY" not in os.environ and hidden == [True]
    assert client.post(f"/public/reviews/{TOKEN}/drafts", json={"decisions": []}, headers={KEY_HEADER: KEY}).status_code == 404


def test_the_memory_of_a_process_with_keys_is_closed_to_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux every process of the same user could read it, and the first environment too, in /proc."""
    calls: list[tuple[int, ...]] = []
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: SimpleNamespace(prctl=lambda *args: calls.append(args) or 0))
    monkeypatch.setattr(sys, "platform", "darwin")
    confine.hide_memory()
    assert calls == []
    monkeypatch.setattr(sys, "platform", "linux")
    confine.hide_memory()
    assert calls == [(4, 0, 0, 0, 0)]  # PR_SET_DUMPABLE


@pytest.mark.parametrize(("does", "allowed", "answer"), [
    (_writes, Allowance(1, 500, file_mb=2), "EFBIG"), (_writes, Allowance(1, 500, file_mb=4), "written"),
    (_starts_another, Allowance(1, 500), "EAGAIN"),
    pytest.param(_fills_memory, Allowance(1, 400), "stopped at", marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux only"))])
def test_a_process_that_opens_a_strangers_pdf_has_limits(tmp_path: Path, does: Any, allowed: Allowance, answer: str) -> None:
    settings = engine_settings(tmp_path, job_in_subprocess=True)
    # On Linux it may write only to a folder it was given, so without that the limits would never be reached.
    assert run_work(settings, does, str(tmp_path), allowed=allowed, writes=[tmp_path]).startswith(answer)


def test_the_limits_are_set_before_anything_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    did: list[Any] = []
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(work, "limit_this_process", lambda memory_mb, file_mb: did.append((memory_mb, file_mb)))
    monkeypatch.setattr(work, "only_these_folders", lambda reads, writes: did.append((reads, writes)))
    work._child(SimpleNamespace(put=did.append), False, Allowance(1, 500, file_mb=20), ["/its/upload"], ["/its/review"], "/scratch",
                lambda text: f"opened {text}", "it")
    assert did == [(500, 20), (["/its/upload"], ["/its/review", "/scratch"]), ("done", "opened it")]
    assert tempfile.gettempdir() == "/scratch"


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock is part of Linux")
def test_a_process_that_opens_a_strangers_pdf_reaches_only_that_package(tmp_path: Path) -> None:
    for name in ("own", "other", "target"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "specs.pdf").write_bytes(b"%PDF-")
    own, other, target = (str(tmp_path / name) for name in ("own", "other", "target"))
    did = json.loads(run_work(engine_settings(tmp_path, job_in_subprocess=True), _tries_everything, own, other, target,
                              allowed=Allowance(1, 500), reads=[own], writes=[target]))
    assert [what for what, worked in did.items() if worked] == list(did)[:5]
    assert (tmp_path / "other" / "specs.pdf").read_bytes() == b"%PDF-"


class _Kernel:
    """Landlock's three calls, as Linux takes them (landlock(7))."""

    def __init__(self, version: int) -> None:
        self.version, self.calls = version, []

    def syscall(self, number: Any, *args: Any) -> int:
        plain = [getattr(a, "value", a) for a in args]
        if number.value == 444 and plain[0] is None:
            return self.version
        self.calls.append((number.value, *plain))
        return 7

    def prctl(self, *args: int) -> int:
        self.calls.append(("prctl", *args))
        return 0


@pytest.mark.parametrize(("version", "rights"), [(1, 2**13 - 1), (2, 2**14 - 1), (3, 2**15 - 1), (6, 2**15 - 1)])
def test_the_folders_are_named_to_the_kernel_and_then_the_door_is_shut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       version: int, rights: int) -> None:
    kernel, opened, shut = _Kernel(version), [], []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "O_PATH", 0, raising=False)
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: kernel)
    monkeypatch.setattr(confine, "SYSTEM", ("/usr", "/not/there"))
    monkeypatch.setattr(os, "open", lambda path, flags: opened.append(str(path)) or 100 + len(opened))
    monkeypatch.setattr(os, "close", shut.append)
    confine.only_these_folders([str(tmp_path)], ["/usr/lib"])
    monkeypatch.undo()
    assert opened == ["/usr", str(tmp_path), "/usr/lib"] and shut == [101, 102, 103, 7]
    read = 0b1101  # run a file, read one, list a folder
    rules = [(call[1], *struct.unpack("=Qi", call[3])) for call in kernel.calls if call[0] == 445]
    assert rules == [(7, read, 101), (7, read, 102), (7, rights, 103)]
    assert kernel.calls[-2:] == [("prctl", 38, 1, 0, 0, 0), (446, 7, 0)]


def test_an_older_kernel_is_said_and_the_other_limits_stay(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    kernel = _Kernel(-1)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: kernel)
    confine.only_these_folders([], [])
    assert kernel.calls == [] and "Landlock" in caplog.text
