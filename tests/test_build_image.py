"""The public images put together without Docker: the Dockerfile's recipe, only files of the commit, checked layers."""

import gzip
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts import build_image as bi

DOCKERFILE = (Path(__file__).parents[1] / "Dockerfile").read_text()


def sha(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


# ---- the recipe ----

def test_the_recipe_is_the_dockerfiles() -> None:
    engine, gateway = bi.recipe("engine", DOCKERFILE), bi.recipe("gateway", DOCKERFILE)
    assert engine.base == gateway.base == "python:3.11-slim"
    assert engine.packages == ("--no-default-groups",) and gateway.packages == ("--only-group", "gateway")
    assert engine.copies == ((("spec_review",), "spec_review"), (("data/packs/larkmere",), "data/packs/larkmere"))
    assert "spec_review/public/gateway.py" in {f for files, _ in gateway.copies for f in files}
    assert (engine.uid, engine.port, engine.command[:2]) == (1000, 8000, ("uvicorn", "spec_review.public.engine:app"))
    assert (gateway.uid, gateway.port, gateway.command[:2]) == (1000, 8080, ("uvicorn", "spec_review.public.gateway:app"))
    assert engine.env["KNOWLEDGE_DIR"] == "/app/data/packs/larkmere" and engine.env["PYTHONUNBUFFERED"] == "1"
    assert engine.env["PATH"].startswith("/app/.venv/bin:")


@pytest.mark.parametrize("line", ["RUN apt-get install -y curl", "ADD https://x.example/a.tar /", "ENTRYPOINT [\"sh\"]", "COPY --chown=app x y",
                                  "COPY --from=nowhere /a /b", "USER root", "WORKDIR /elsewhere"])
def test_an_instruction_it_does_not_know_stops_it(line: str) -> None:
    """Leaving one out would push an image that is not the Dockerfile's."""
    changed = DOCKERFILE.replace("USER app\nEXPOSE 8000", f"{line}\nUSER app\nEXPOSE 8000")
    assert changed != DOCKERFILE
    with pytest.raises(SystemExit, match="build_image"):
        bi.recipe("engine", changed)


def test_a_stage_that_says_too_little_is_refused() -> None:
    with pytest.raises(SystemExit, match="CMD"):
        bi.recipe("engine", DOCKERFILE.replace('CMD ["uvicorn", "spec_review.public.engine:app"', '# CMD ["uvicorn", "spec_review.public.engine:app"'))
    with pytest.raises(SystemExit, match="no stage"):
        bi.recipe("other", DOCKERFILE)


# ---- the files ----

RECIPE = bi.Recipe(base="python:3.11-slim", packages=(), copies=((("app/a.py", "app/b.py"), "app/"), (("data",), "data")),
                   env={"PATH": "/app/.venv/bin:$PATH", "MODE": "x"}, uid=1000, port=8000, command=("hello", "--now"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for name, text in {"app/a.py": "A = 1\n", "app/b.py": "B = 2\n", "app/other.py": "", "data/x.csv": "1\n", "data/deep/y.csv": "2\n",
                       "data/private.csv": "secret\n", ".gitignore": "data/private.csv\n"}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    for command in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x"]):
        subprocess.run(["git", *command], cwd=root, check=True, capture_output=True)
    return root


def members(path: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(path) as tar:
        return {m.name: m for m in tar.getmembers()}


def test_the_image_gets_the_files_of_the_commit_and_nothing_else(repo: Path, tmp_path: Path) -> None:
    (repo / "data" / "notes.txt").write_text("not in the commit")
    bi.stage_files(RECIPE, repo, tmp_path / "stage")
    found = sorted(p.relative_to(tmp_path / "stage").as_posix() for p in (tmp_path / "stage").rglob("*") if p.is_file() and p.suffix != ".pyc")
    assert found == ["app/app/a.py", "app/app/b.py", "app/data/deep/y.csv", "app/data/x.csv"]
    assert len(list((tmp_path / "stage").rglob("*.pyc"))) == 2  # so a start does not compile first
    with pytest.raises(SystemExit, match="missing"):
        bi.stage_files(bi.Recipe(**vars(RECIPE) | {"copies": ((("app/missing.py",), "app/"),)}), repo, tmp_path / "again")


def test_layers_are_the_same_every_time_and_belong_to_root(repo: Path, tmp_path: Path) -> None:
    made = []
    for run in ("one", "two"):
        bi.stage_files(RECIPE, repo, tmp_path / run)
        made.append(bi.pack(tmp_path / run, tmp_path / f"{run}.tar.gz", owned_by_user={"home/app": 1000}))
    assert made[0].digest == made[1].digest and made[0].diff_id == made[1].diff_id
    data = made[0].path.read_bytes()
    assert (made[0].digest, made[0].diff_id, made[0].size) == (sha(data), sha(gzip.decompress(data)), len(data))
    found = members(made[0].path)
    assert {(m.uid, m.gid) for n, m in found.items() if n != "home/app"} == {(0, 0)} and found["home/app"].uid == 1000
    assert found["app/app/a.py"].mode == 0o644 and found["app/app"].mode == 0o755 and found["app/app"].isdir()


def test_the_command_starts_from_the_packages(tmp_path: Path) -> None:
    packages = tmp_path / "stage" / bi.PACKAGES
    (packages / "hello-1.0.dist-info").mkdir(parents=True)
    (packages / "hello.py").write_text("import sys\ndef main():\n    print('hello', *sys.argv[1:])\n    return 3\n")
    (packages / "hello-1.0.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: hello\nVersion: 1.0\n")
    (packages / "hello-1.0.dist-info" / "entry_points.txt").write_text("[console_scripts]\nhello = hello:main\n")
    (packages / "bin").mkdir()
    (packages / "bin" / "hello").write_text("#!/Users/someone/python\n")  # uv writes one for this machine
    bi.make_venv(tmp_path / "stage", "hello", "3.11.9")
    launcher = tmp_path / "stage" / "app/.venv/bin/hello"
    assert launcher.read_text().startswith("#!/app/.venv/bin/python\n") and launcher.stat().st_mode & 0o111
    done = subprocess.run([sys.executable, str(launcher), "there"], env={"PYTHONPATH": str(packages)}, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (3, "hello there\n")
    assert not (packages / "bin").exists()
    python = tmp_path / "stage" / "app/.venv/bin/python"
    assert python.is_symlink() and str(python.readlink()) == "/usr/local/bin/python3.11"
    assert "home = /usr/local/bin" in (tmp_path / "stage" / "app/.venv/pyvenv.cfg").read_text()
    layer = members(bi.pack(tmp_path / "stage", tmp_path / "x.tar.gz").path)
    assert layer["app/.venv/bin/python"].issym() and layer["app/.venv/bin/hello"].mode == 0o755
    with pytest.raises(SystemExit, match="goodbye"):
        bi.make_venv(tmp_path / "stage", "goodbye", "3.11.9")


# ---- the registry ----

def tar_gz(name: str, text: str) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(text)
        tar.addfile(info, io.BytesIO(text.encode()))
    return out.getvalue()


class FakeRegistries:
    """Docker Hub with one small Python image, and a private registry that starts empty."""

    def __init__(self, python: str = "3.11.14") -> None:
        self.base_layer = tar_gz("etc/os-release", "Linux")
        config = {"architecture": "amd64", "os": "linux", "config": {"Env": ["PATH=/usr/local/bin:/usr/bin", f"PYTHON_VERSION={python}"], "Cmd": ["python3"]},
                  "rootfs": {"type": "layers", "diff_ids": [sha(gzip.decompress(self.base_layer))]}, "history": [{"created_by": "debian"}]}
        self.config = json.dumps(config).encode()
        manifest = {"schemaVersion": 2, "mediaType": bi.MANIFEST, "config": {"mediaType": bi.CONFIG, "digest": sha(self.config), "size": len(self.config)},
                    "layers": [{"mediaType": bi.LAYER, "digest": sha(self.base_layer), "size": len(self.base_layer)}]}
        self.amd64 = json.dumps(manifest).encode()
        index = {"manifests": [{"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
                               {"digest": sha(self.amd64), "platform": {"os": "linux", "architecture": "amd64"}}]}
        self.hub: dict[str, bytes] = {"manifests/3.11-slim": json.dumps(index).encode(), f"manifests/{sha(self.amd64)}": self.amd64,
                                      f"blobs/{sha(self.config)}": self.config, f"blobs/{sha(self.base_layer)}": self.base_layer}
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[str, dict[str, Any]] = {}
        self.uploads: list[str] = []
        self._parts = b""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "auth.docker.io":
            return httpx.Response(200, json={"token": "hub-token"})
        if host == "registry-1.docker.io":
            assert request.headers["authorization"] == "Bearer hub-token"
            return httpx.Response(200, content=self.hub[path.removeprefix("/v2/library/python/")])
        assert host == "private.example.com"
        if path == "/oauth2/token":
            assert b"refresh_token=owner-token" in request.content and b"scope=repository%3Aspec-review-x%3Apull%2Cpush" in request.content
            return httpx.Response(200, json={"access_token": "push-token"})
        assert request.headers["authorization"] == "Bearer push-token"
        tail = path.removeprefix("/v2/spec-review-x/")
        if request.method == "HEAD":
            return httpx.Response(200 if tail.removeprefix("blobs/") in self.blobs else 404)
        if request.method == "POST":
            self._parts = b""
            return httpx.Response(202, headers={"Location": "/v2/spec-review-x/blobs/uploads/1?_state=a"})
        if request.method == "PATCH":
            assert request.url.params["_state"] == "a"
            self._parts += request.read()
            return httpx.Response(202, headers={"Location": "https://private.example.com/v2/spec-review-x/blobs/uploads/1?_state=b"})
        if tail.startswith("blobs/uploads/"):
            digest = request.url.params["digest"]
            assert request.url.params["_state"] == "b" and digest == sha(self._parts)
            self.blobs[digest] = self._parts
            self.uploads.append(digest)
            return httpx.Response(201)
        assert request.method == "PUT" and tail.startswith("manifests/")
        assert request.headers["content-type"] == bi.MANIFEST
        manifest = json.loads(request.content)
        assert all(part["digest"] in self.blobs for part in [manifest["config"], *manifest["layers"]])  # as the registry checks
        self.manifests[tail.removeprefix("manifests/")] = manifest
        return httpx.Response(201)


def pushed(fake: FakeRegistries, layers: list[bi.Layer], tmp_path: Path) -> dict[str, Any]:
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        bi.push(client, "private.example.com/spec-review-x:abc1234", "owner-token", RECIPE, layers, created="2026-12-25T20:00:00Z", folder=tmp_path)
    return fake.manifests["abc1234"]


@pytest.fixture
def layers(repo: Path, tmp_path: Path) -> list[bi.Layer]:
    bi.stage_files(RECIPE, repo, tmp_path / "stage")
    return [bi.pack(tmp_path / "stage", tmp_path / "files.tar.gz")]


def test_a_push_makes_a_whole_image_on_top_of_the_linux_base(layers: list[bi.Layer], tmp_path: Path) -> None:
    fake = FakeRegistries()
    manifest = pushed(fake, layers, tmp_path)
    assert [part["digest"] for part in manifest["layers"]] == [sha(fake.base_layer), layers[0].digest]
    config = json.loads(fake.blobs[manifest["config"]["digest"]])
    assert config["rootfs"]["diff_ids"] == [sha(gzip.decompress(fake.blobs[part["digest"]])) for part in manifest["layers"]]
    assert (config["architecture"], config["os"]) == ("amd64", "linux")
    run = config["config"]
    assert (run["User"], run["WorkingDir"], run["Cmd"], run["ExposedPorts"]) == ("1000:1000", "/app", ["hello", "--now"], {"8000/tcp": {}})
    env = dict(e.split("=", 1) for e in run["Env"])
    assert env == {"PATH": "/app/.venv/bin:/usr/local/bin:/usr/bin", "PYTHON_VERSION": "3.11.14", "MODE": "x", "HOME": "/home/app"}
    assert not run.get("Entrypoint")


def test_a_second_push_sends_no_layer_again(layers: list[bi.Layer], tmp_path: Path) -> None:
    fake = FakeRegistries()
    pushed(fake, layers, tmp_path)
    fake.uploads.clear()
    pushed(fake, layers, tmp_path)
    assert fake.uploads == []


def test_a_base_layer_that_is_not_what_its_name_says_is_refused(layers: list[bi.Layer], tmp_path: Path) -> None:
    fake = FakeRegistries()
    fake.hub[f"blobs/{sha(fake.base_layer)}"] = tar_gz("etc/os-release", "something else")
    with pytest.raises(SystemExit, match="damaged"):
        pushed(fake, layers, tmp_path)
    assert fake.manifests == {}


def test_a_base_with_another_python_is_refused(layers: list[bi.Layer], tmp_path: Path) -> None:
    """The packages and the compiled files are for the Python that runs this script."""
    with pytest.raises(SystemExit, match="3.12.1"):
        pushed(FakeRegistries(python="3.12.1"), layers, tmp_path)
