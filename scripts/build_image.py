"""Put one of the public images together without Docker, and push it.

The two public images are the official Python image, packages from uv.lock and files of this repository. None of that
needs Docker's virtual machine, which can take half the memory of a small Mac (2026-12-25: 8 GB, and 4 GB of disk left).
So this follows the stage in the Dockerfile, fetches the same packages for Linux, and sends the layers to the registry.
Where Docker runs, `docker buildx build --platform linux/amd64 --target engine .` makes the same image.

It takes only files of the commit, checks every package and every layer against its hash, and stops at an instruction it
does not know. The same commit gives the same layers, so what the registry already has is not sent again.
scripts/deploy_public.py calls build(); there is no command line here.
"""

import gzip
import hashlib
import importlib.metadata
import json
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGES = "app/.venv/lib/python3.11/site-packages"
LINUX = "x86_64-manylinux_2_28"
MTIME = 1_577_836_800  # every file's date, so the same files give the same layer
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
READABLE = ", ".join((MANIFEST, "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.v2+json",
                      "application/vnd.docker.distribution.manifest.list.v2+json"))
HUB = "registry-1.docker.io"


def _stop(why: str) -> SystemExit:
    return SystemExit(f"build_image: {why}")


# ---- what the Dockerfile says ----

@dataclass(frozen=True)
class Recipe:
    base: str
    packages: tuple[str, ...]  # uv's flags for which packages
    copies: tuple[tuple[tuple[str, ...], str], ...]  # (files or folders of the repository, where below /app)
    env: Mapping[str, str]
    uid: int
    port: int
    command: tuple[str, ...]


def stages(dockerfile: str) -> dict[str, list[str]]:
    """The instructions by stage, each on one line, beginning with its FROM."""
    out: dict[str, list[str]] = {}
    lines: list[str] = []
    for line in (x.strip() for x in re.sub(r"\\\n\s*", "", dockerfile).splitlines()):
        if line.startswith("FROM "):
            lines = out[line.split(" AS ")[1]] = []
        if line and not line.startswith("#"):
            lines.append(line)
    return out


def _package_flags(lines: Sequence[str]) -> tuple[str, ...]:
    for line in lines:
        if line.startswith("RUN uv sync --locked "):
            return tuple(flag for flag in line.split()[4:] if flag != "--no-install-project")  # an export has no project anyway
    return ()


def recipe(stage: str, dockerfile: str) -> Recipe:
    found = stages(dockerfile)
    if stage not in found:
        raise _stop(f"the Dockerfile has no stage {stage}")
    lines, base = list[str](), stage
    while base in found:  # up to the image it all starts from
        lines, base = found[base][1:] + lines, found[base][0].split()[1]
    users: dict[str, int] = {}
    env: dict[str, str] = {}
    copies: list[tuple[tuple[str, ...], str]] = []
    packages, command = tuple[str, ...](), tuple[str, ...]()
    uid = port = 0
    for line in lines:
        word, _, rest = line.partition(" ")
        if m := re.fullmatch(r"RUN useradd --create-home --uid (\d+) (\w+) && mkdir /app", line):
            users[m[2]] = int(m[1])
        elif line in ("WORKDIR /app", "RUN python -m compileall -q spec_review"):
            continue  # always so here
        elif word == "ENV":
            env |= dict(part.split("=", 1) for part in shlex.split(rest))
        elif (m := re.fullmatch(r"COPY --from=([\w-]+) /app/\.venv \.venv", line)) and m[1] in found:
            packages = _package_flags(found[m[1]])
        elif word == "COPY" and "--" not in rest:
            *sources, where = rest.split()
            copies.append((tuple(sources), where))
        elif word == "USER" and rest in users:
            uid = users[rest]
        elif word == "EXPOSE" and rest.isdigit():
            port = int(rest)
        elif word == "CMD" and rest.startswith("["):
            command = tuple(json.loads(rest))
        else:
            raise _stop(f"cannot follow {line!r} in the Dockerfile's stage {stage}")
    said = {"packages": packages, "COPY": copies, "USER": uid, "EXPOSE": port, "CMD": command}
    if missing := [name for name, value in said.items() if not value]:
        raise _stop(f"the Dockerfile's stage {stage} has no {', '.join(missing)}")
    return Recipe(base, packages, tuple(copies), env, uid, port, command)


# ---- its files ----

def install(flags: Sequence[str], root: Path, into: Path) -> None:
    """The packages of uv.lock for Linux on x86-64, each checked against its hash in the lock."""
    with tempfile.TemporaryDirectory() as tmp:
        wanted = Path(tmp) / "requirements.txt"
        subprocess.run(["uv", "export", "--locked", *flags, "--no-emit-project", "--no-header", "--no-annotate", "-q", "-o", str(wanted)],
                       cwd=root, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["uv", "pip", "install", "-q", "--require-hashes", "--only-binary", ":all:", "--python-platform", LINUX,
                        "--python-version", "3.11", "--no-cache", "--link-mode", "copy", "--target", str(into), "-r", str(wanted)],
                       cwd=root, check=True)


def launcher(packages: Path, command: str) -> str:
    """The file that starts a package's command. The guard matters: every job of the engine is a process of its own, and
    each one runs this file again before its work."""
    entry = next((e for d in importlib.metadata.distributions(path=[str(packages)]) for e in d.entry_points
                  if e.group == "console_scripts" and e.name == command), None)
    if entry is None:
        raise _stop(f"no package of the image has the command {command}")
    return (f"#!/app/.venv/bin/python\nimport sys\nfrom {entry.module} import {entry.attr}\n"
            f'if __name__ == "__main__":\n    sys.exit({entry.attr}())\n')


def make_venv(root: Path, command: str, python: str) -> None:
    """Around the packages, the few files that make /app/.venv an environment: python, and the command the image starts."""
    packages, venv = root / PACKAGES, root / "app" / ".venv"
    shutil.rmtree(packages / "bin", ignore_errors=True)  # uv's commands, which look for this machine's Python
    starts = launcher(packages, command)
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to("/usr/local/bin/python3.11")
    (venv / "pyvenv.cfg").write_text(f"home = /usr/local/bin\ninclude-system-site-packages = false\nversion = {python}\n")
    (venv / "bin" / command).write_text(starts)
    (venv / "bin" / command).chmod(0o755)


def _compile(root: Path, strict: bool) -> None:
    """A container cannot write into its code, so without this every start would compile all of it again."""
    done = subprocess.run([sys.executable, "-m", "compileall", "-q", "-j", "2", "--invalidation-mode", "unchecked-hash", "-s", str(root),
                           "-p", "/", str(root)], stdout=subprocess.DEVNULL)
    if strict and done.returncode:
        raise _stop("a file of the commit does not compile")


def stage_files(wanted: Recipe, root: Path, into: Path) -> None:
    """The COPY lines, from the files of the commit only: nothing ignored, untracked or cached can come along."""
    tracked = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True, text=True).stdout.split("\0")
    for sources, where in wanted.copies:
        for source in sources:
            names = [n for n in tracked if n == source or n.startswith(f"{source}/")]
            if not names:
                raise _stop(f"{source} is missing from the commit")
            for name in names:
                inner = name.removeprefix(source).lstrip("/") or (Path(name).name if where.endswith("/") else "")
                target = into / "app" / where / inner
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / name, target)
    _compile(into, strict=True)
    (into / "home" / "app").mkdir(parents=True)


@dataclass(frozen=True)
class Layer:
    path: Path
    digest: str  # of the compressed file, its name in a registry
    diff_id: str  # of what is in it
    size: int


class _Counted:
    """A file that is written to, with the hash and the size of what went through."""

    def __init__(self, out: Any) -> None:
        self._out, self._sha, self.size = out, hashlib.sha256(), 0

    def write(self, data: bytes) -> int:
        self._sha.update(data)
        self.size += len(data)
        self._out.write(data)
        return len(data)

    def flush(self) -> None:
        self._out.flush()

    @property
    def digest(self) -> str:
        return f"sha256:{self._sha.hexdigest()}"


def pack(root: Path, out: Path, owned_by_user: Mapping[str, int] | None = None) -> Layer:
    """One layer with everything below root. It belongs to root and only root can write to it, except owned_by_user."""
    with out.open("wb") as raw:
        packed = _Counted(raw)
        with gzip.GzipFile(filename="", fileobj=packed, mode="wb", compresslevel=6, mtime=0) as zipped:  # type: ignore[arg-type]
            plain = _Counted(zipped)
            with tarfile.open(fileobj=plain, mode="w|", format=tarfile.GNU_FORMAT) as tar:  # type: ignore[arg-type]
                for path in sorted(root.rglob("*")):
                    name = path.relative_to(root).as_posix()
                    info = tar.gettarinfo(path, name)
                    info.uid = info.gid = (owned_by_user or {}).get(name, 0)
                    info.uname = info.gname = ""
                    info.mtime = MTIME
                    info.mode = 0o755 if not info.isreg() or info.mode & 0o100 else 0o644
                    if info.isreg():
                        with path.open("rb") as data:
                            tar.addfile(info, data)
                    else:
                        tar.addfile(info)
    return Layer(out, packed.digest, plain.digest, packed.size)


def make_layers(stage: str, folder: Path) -> tuple[Recipe, list[Layer]]:
    """The packages, which rarely change, and the repository's own files."""
    wanted = recipe(stage, (REPO_ROOT / "Dockerfile").read_text())
    packages, files = folder / "packages", folder / "files"
    install(wanted.packages, REPO_ROOT, packages / PACKAGES)
    make_venv(packages, wanted.command[0], platform.python_version())
    _compile(packages, strict=False)  # packages may hold templates that are no valid Python
    stage_files(wanted, REPO_ROOT, files)
    layers = [pack(packages, folder / "packages.tar.gz"), pack(files, folder / "files.tar.gz", {"home/app": wanted.uid})]
    shutil.rmtree(packages)
    shutil.rmtree(files)
    return wanted, layers


# ---- the registries ----

def _in_parts(data: IO[bytes]) -> Iterator[bytes]:
    while part := data.read(1_000_000):
        yield part


class Registry:
    """The few calls of the registry API that a push needs."""

    def __init__(self, client: httpx.Client, host: str, repository: str, token: str) -> None:
        self._client, self._host, self._repository, self._token = client, host, repository, token

    def _ask(self, method: str, where: str, *, fine: Sequence[int] = (200, 201, 202), headers: Mapping[str, str] | None = None, **kw: Any
             ) -> httpx.Response:
        url = httpx.URL(f"https://{self._host}/v2/{self._repository}/").join(where)
        if url.host != self._host:
            raise _stop(f"{self._host} asked to send the image to {url.host}")
        reply = self._client.request(method, url, headers={"Authorization": f"Bearer {self._token}", **(headers or {})}, **kw)
        if reply.status_code not in fine:
            raise _stop(f"{self._host} answered {reply.status_code} to {method} {url.path}: {reply.text[:300]}")
        return reply

    def read(self, where: str, digest: str | None = None) -> bytes:
        data = self._ask("GET", where, headers={"Accept": READABLE}).content
        if digest is not None and f"sha256:{hashlib.sha256(data).hexdigest()}" != digest:
            raise _stop(f"{where} of {self._repository} is damaged: its hash is not its name")
        return data

    def has(self, digest: str) -> bool:
        return self._ask("HEAD", f"blobs/{digest}", fine=(200, 307, 404)).status_code != 404

    def upload(self, data: Path, digest: str) -> None:
        start = self._ask("POST", "blobs/uploads/")
        with data.open("rb") as body:
            sent = self._ask("PATCH", start.headers["Location"], content=_in_parts(body),
                             headers={"Content-Type": "application/octet-stream", "Content-Length": str(data.stat().st_size)})
        done = sent.headers["Location"]
        self._ask("PUT", f"{done}{'&' if '?' in done else '?'}digest={digest}")  # httpx's params= would replace the address's own

    def name(self, tag: str, manifest: Mapping[str, Any]) -> None:
        self._ask("PUT", f"manifests/{tag}", content=json.dumps(manifest).encode(), headers={"Content-Type": MANIFEST})


def _hub(client: httpx.Client, repository: str) -> Registry:
    reply = client.get("https://auth.docker.io/token", params={"service": "registry.docker.io", "scope": f"repository:{repository}:pull"})
    return Registry(client, HUB, repository, reply.raise_for_status().json()["token"])


def _own(client: httpx.Client, host: str, repository: str, owner_token: str) -> Registry:
    """With a token for this one repository, in exchange for the owner's."""
    reply = client.post(f"https://{host}/oauth2/token", data={"grant_type": "refresh_token", "service": host, "refresh_token": owner_token,
                                                              "scope": f"repository:{repository}:pull,push"})
    return Registry(client, host, repository, reply.raise_for_status().json()["access_token"])


def image_config(base: Mapping[str, Any], wanted: Recipe, layers: Sequence[Layer], created: str) -> dict[str, Any]:
    run = {k: v for k, v in base["config"].items() if k != "Entrypoint"}
    env = dict(e.split("=", 1) for e in run.get("Env", []))
    env |= {name: value.replace("$PATH", env.get("PATH", "")) for name, value in wanted.env.items()} | {"HOME": "/home/app"}
    run |= {"Env": [f"{k}={v}" for k, v in env.items()], "WorkingDir": "/app", "User": f"{wanted.uid}:{wanted.uid}", "Cmd": list(wanted.command),
            "ExposedPorts": {f"{wanted.port}/tcp": {}}}
    return {"architecture": "amd64", "os": "linux", "created": created, "config": run,
            "rootfs": {"type": "layers", "diff_ids": [*base["rootfs"]["diff_ids"], *(layer.diff_id for layer in layers)]},
            "history": [*base.get("history", []), *({"created": created, "created_by": "scripts/build_image.py"} for _ in layers)]}


def push(client: httpx.Client, ref: str, owner_token: str, wanted: Recipe, layers: Sequence[Layer], *, created: str, folder: Path) -> None:
    """The base for Linux on x86-64 and the layers on top of it, under ref."""
    base, base_tag = wanted.base.split(":")
    hub = _hub(client, f"library/{base}")
    index = json.loads(hub.read(f"manifests/{base_tag}"))
    digest = next(m["digest"] for m in index["manifests"] if m["platform"] == m["platform"] | {"os": "linux", "architecture": "amd64"})
    below = json.loads(hub.read(f"manifests/{digest}", digest))
    base_config = json.loads(hub.read(f"blobs/{below['config']['digest']}", below["config"]["digest"]))
    python = next((e.split("=", 1)[1] for e in base_config["config"]["Env"] if e.startswith("PYTHON_VERSION=")), "none")
    if python.split(".")[:2] != platform.python_version().split(".")[:2]:
        raise _stop(f"{wanted.base} has Python {python}, and the packages are for {platform.python_version()}")

    where, tag = ref.rsplit(":", 1)
    host, repository = where.split("/", 1)
    own = _own(client, host, repository, owner_token)
    for part in below["layers"]:
        if not own.has(part["digest"]):
            path = folder / "base-layer"
            path.write_bytes(hub.read(f"blobs/{part['digest']}", part["digest"]))
            own.upload(path, part["digest"])
    for layer in layers:
        if not own.has(layer.digest):
            own.upload(layer.path, layer.digest)
    data = json.dumps(image_config(base_config, wanted, layers, created)).encode()
    config = Layer(folder / "config.json", f"sha256:{hashlib.sha256(data).hexdigest()}", "", len(data))
    config.path.write_bytes(data)
    if not own.has(config.digest):
        own.upload(config.path, config.digest)
    own.name(tag, {"schemaVersion": 2, "mediaType": MANIFEST, "config": {"mediaType": CONFIG, "digest": config.digest, "size": config.size},
                   "layers": [*below["layers"], *({"mediaType": LAYER, "digest": x.digest, "size": x.size} for x in layers)]})


def build(stage: str, ref: str, owner_token: str) -> None:
    """The image of the commit that is checked out, pushed as ref."""
    created = subprocess.run(["git", "log", "-1", "--format=%cI"], cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout.strip()
    with tempfile.TemporaryDirectory() as tmp, httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0), follow_redirects=True) as client:
        wanted, layers = make_layers(stage, Path(tmp))
        push(client, ref, owner_token, wanted, layers, created=created, folder=Path(tmp))
