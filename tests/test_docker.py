"""The images never carry secrets, local state or other raw packages (Phase 4, rules 1-2), and the two public ones carry
only what they need: strangers reach one of them and send their files to the other."""

import json
import socket
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest
import uvicorn

from scripts import build_image
from spec_review.public.http import KEY_HEADER

ROOT = Path(__file__).parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text()


def stages() -> dict[str, list[str]]:
    """The Dockerfile's instructions by stage. The last stage is the one built by default."""
    return build_image.stages(DOCKERFILE)


def copied(stage: str) -> list[str]:
    """What the stage copies from this repository."""
    return [source for sources, _ in build_image.recipe(stage, DOCKERFILE).copies for source in sources]


def test_dockerignore_keeps_secrets_state_and_other_packages_out() -> None:
    lines = [x.strip() for x in (ROOT / ".dockerignore").read_text().splitlines() if x.strip() and not x.startswith("#")]
    for path in (".env", ".git", ".claude/", "runs/", "data/uploads/", "data/knowledge/review_exceptions.csv", "data/raw/*"):
        assert path in lines, path
    assert {"!data/raw/dev/lakeview/", "!data/raw/knowledge/"} <= set(lines)  # the only raw folders in the image
    assert not [x for x in lines if x.startswith("!") and ("test" in x or "mountain" in x or ".env" in x)]


def test_compose_reads_env_at_run_time_and_points_the_app_at_the_api() -> None:
    text = (ROOT / "compose.yaml").read_text()
    assert "env_file:" in text and "required: false" in text and "API_URL: http://api:8000" in text
    assert "COPY .env" not in (ROOT / "Dockerfile").read_text()


def test_compose_publishes_its_ports_on_this_machine_only() -> None:
    """Review: "8000:8000" listens on every network, so anyone on the same Wi-Fi could spend the .env keys."""
    import yaml

    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    ports = [p for s in services.values() for p in s.get("ports", [])]
    assert ports and all(p.startswith("127.0.0.1:") for p in ports)


def test_dockerignore_keeps_every_env_copy_and_streamlit_secrets_out() -> None:
    """Review: only the root .env was excluded; a stray copy such as runs/.env or app/.env.bak would ship."""
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    assert "**/.env*" in lines and "**/.streamlit/secrets.toml" in lines


def test_large_data_has_its_own_layers_so_a_code_change_pushes_a_small_one() -> None:
    """2026-11-02: three pushes in a row failed through Docker Desktop's proxy, each re-sending the one layer that
    held the code together with 90 MB of cached replies and 66 MB of brochure pages."""
    lines = [x.strip() for x in (ROOT / "Dockerfile").read_text().splitlines()]
    copies = [x for x in lines if x.startswith("COPY --chown")]
    data = [i for i, x in enumerate(copies) if x.endswith((" .cach[e] .cache/", " data data"))]  # glob: optional
    code = [i for i, x in enumerate(copies) if x.endswith(" . .")]
    assert len(data) == 2 and len(code) == 1 and max(data) < code[0]
    assert "--exclude=.cache" in copies[code[0]] and "--exclude=data" in copies[code[0]]


def test_dockerignore_keeps_tool_caches_out() -> None:
    """2026-11-02: .mypy_cache (166 MB) was 94% of the code layer that every deploy re-pushed."""
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    assert {".mypy_cache", ".ruff_cache", "**/.DS_Store"} <= set(lines)


def test_the_gateway_image_holds_exactly_the_files_the_gateway_imports() -> None:
    """The internet reaches it, so no PDF code, no model code and no product data is there to be reached."""
    code = ("import sys, spec_review.public.gateway\n"
            "print('\\n'.join(m.__file__ for n, m in sys.modules.items() if n.split('.')[0] == 'spec_review'))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60)
    assert sorted(copied("gateway")) == sorted(Path(p).relative_to(ROOT).as_posix() for p in done.stdout.split())


def test_the_gateway_installs_only_its_own_packages_at_the_versions_of_the_rest() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert set(project["dependency-groups"]["gateway"]) <= set(project["project"]["dependencies"])
    assert any("--only-group gateway" in x for x in stages()["gateway-packages"])
    code = ("import sys, spec_review.public.gateway\n"
            "print(*[n for n in ('pymupdf', 'pdfplumber', 'openai', 'numpy', 'streamlit', 'docx', 'openpyxl') if n in sys.modules])")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60)
    assert done.stdout.strip() == ""


def test_the_engine_image_carries_the_fictional_company_and_nothing_else_of_the_data() -> None:
    """Brochures, cached replies and other packages stay out: a file that breaks into the engine finds none of them."""
    assert copied("engine") == ["spec_review", "data/packs/larkmere"]
    install = next(x for x in stages()["engine-packages"] if "uv sync" in x)
    assert "--no-default-groups" in install and "--locked" in install  # no test tools and no Streamlit


def _pdf() -> bytes:
    with pymupdf.open() as doc:
        doc.new_page().insert_text((72, 72), "SECTION 46 21 00\nBAND SCREENS\n\nPART 2 PRODUCTS\n\n2.01 SCREENS\nA. The screen shall have 6 mm openings.")
        return doc.tobytes()


def _soon(ready: Callable[[], Any], seconds: float = 60) -> Any:
    end = time.monotonic() + seconds
    while not (found := ready()) and time.monotonic() < end:
        time.sleep(0.1)
    return found


@pytest.mark.allow_hosts(["127.0.0.1"])
def test_the_engine_works_from_exactly_the_files_its_image_has_started_the_way_the_image_starts_it(tmp_path: Path) -> None:
    """2026-12-25, two faults only a real upload would have shown. The key that recognizes a package already paid for also
    read data/knowledge, which the image leaves out. And every job is a process of its own, which runs the start command's
    file again: without a guard that started a second server, so no PDF was ever opened. This upload counts as paid (the
    OCR provider) and costs nothing."""
    engine = build_image.recipe("engine", DOCKERFILE)
    build_image.stage_files(engine, ROOT, tmp_path / "stage")
    image, engine_dir, command = tmp_path / "stage" / "app", tmp_path / "engine", tmp_path / engine.command[0]
    command.write_text(build_image.launcher(Path(uvicorn.__file__).parents[1], engine.command[0]))
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": str(image), "ENGINE_KEY": "k" * 64, "ENGINE_DIR": str(engine_dir),
           "KNOWLEDGE_DIR": str(image / "data/packs/larkmere"), "PROVIDER_OCR": "azure", "AZURE_DOCINTEL_KEY": "none",
           "AZURE_DOCINTEL_ENDPOINT": "https://127.0.0.1:9"}
    token = "a" * 32
    status = engine_dir / "published" / token / "status.json"
    with (tmp_path / "log").open("w") as log, subprocess.Popen(
            [sys.executable, str(command), *engine.command[1:], "--host", "127.0.0.1", "--port", str(port)], cwd=image, env=env,
            stdout=log, stderr=log) as server, httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={KEY_HEADER: "k" * 64}, timeout=60) as gateway:
        try:
            def up() -> bool:
                try:
                    return gateway.get("/health").status_code == 200
                except httpx.HTTPError:
                    return False
            assert _soon(up), (tmp_path / "log").read_text()[-3000:]
            sent = gateway.post(f"/public/reviews/{token}", files=[("files", ("specs.pdf", _pdf(), "application/pdf"))])
            assert sent.status_code == 202, (tmp_path / "log").read_text()[-3000:]
            assert _soon(lambda: json.loads(status.read_text())["state"] in ("done", "failed")), "it never ended"
            assert json.loads(status.read_text())["state"] == "done", (tmp_path / "log").read_text()[-3000:]
            assert gateway.post(f"/public/reviews/{token}/drafts", json={"decisions": []}).status_code == 200
        finally:
            server.terminate()
    assert sorted(p.name for p in status.parent.iterdir()) == ["drafts", "review", "status.json"]
    assert sorted(p.name for p in image.iterdir()) == ["data", "spec_review"]  # and it writes only to its own folder


@pytest.mark.parametrize("stage", ["gateway", "engine"])
def test_a_public_image_runs_as_a_user_who_cannot_change_its_code(stage: str) -> None:
    lines = stages()[stage]
    assert [x for x in lines if x.startswith("USER ")] == ["USER app"]
    assert lines.index("USER app") > max(i for i, x in enumerate(lines) if x.startswith(("COPY ", "RUN ")))
    assert not [x for x in lines if "--chown" in x or "chmod" in x]  # so everything belongs to root
    assert not [x for x in lines if "/uv" in x or "apt-get" in x]  # no tool to fetch more programs with


def test_streamlit_is_installed_for_people_and_left_out_of_the_engine() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert not [d for d in project["project"]["dependencies"] if "streamlit" in d]
    assert set(project["tool"]["uv"]["default-groups"]) == {"dev", "app"}  # `uv sync` still gets the review app
    assert any("streamlit" in d for d in project["dependency-groups"]["app"])


def test_compose_still_builds_the_whole_image() -> None:
    last = list(stages())[-1]
    assert last == "full" and "target:" not in (ROOT / "compose.yaml").read_text()
    assert any('"specreview", "serve"' in x for x in stages()["full"])


def test_the_website_is_in_no_image() -> None:
    assert "site/" in (ROOT / ".dockerignore").read_text().splitlines()
