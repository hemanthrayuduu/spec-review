"""scripts/deploy_site.py: the website as it goes to Netlify, with the review service's address in it (2026-12-25)."""

import json
from pathlib import Path

import pytest

from scripts.deploy_site import NotReady, check_api, stage

SITE = Path(__file__).resolve().parents[1] / "site"
API = "https://ca-specreview-gateway.example-123.canadacentral.azurecontainerapps.io"


@pytest.fixture
def site(tmp_path: Path) -> Path:
    """The real page and headers with stand-ins for the exported files, which are not in git."""
    folder = tmp_path / "site"
    (folder / "data" / "lakeview").mkdir(parents=True)
    (folder / "data" / "try").mkdir()
    for name in ("index.html", "app.js", "dom.js", "upload.js", "styles.css", "_headers", "config.json", "README.md"):
        (folder / name).write_bytes((SITE / name).read_bytes())
    (folder / "data" / "lakeview" / "review.json").write_text("{}")
    for name in ("rfp.pdf", "specs.pdf", "addendum_1.pdf"):
        (folder / "data" / "try" / name).write_bytes(b"%PDF-1.7")
    (folder / ".DS_Store").write_text("x")
    return folder


def csp(folder: Path) -> dict[str, str]:
    line = next(x for x in (folder / "_headers").read_text().splitlines() if "Content-Security-Policy" in x)
    return dict(part.strip().split(" ", 1) for part in line.split(": ", 1)[1].split(";"))


def test_the_live_site_knows_the_service_and_may_only_talk_to_that_one(site: Path, tmp_path: Path) -> None:
    out = stage(site, tmp_path / "out", API)
    assert json.loads((out / "config.json").read_text()) == {"api": API}
    before, now = csp(site), csp(out)
    assert now["connect-src"] == f"'self' {API}" and now["img-src"] == f"'self' data: {API}"
    assert {k: v for k, v in now.items() if k not in ("connect-src", "img-src")} == {k: v for k, v in before.items() if k not in ("connect-src", "img-src")}


def test_a_site_without_a_service_is_the_site_as_it_is(site: Path, tmp_path: Path) -> None:
    out = stage(site, tmp_path / "out", "")
    assert json.loads((out / "config.json").read_text()) == {"api": ""} and csp(out) == csp(site)


def test_only_what_the_site_serves_goes_out(site: Path, tmp_path: Path) -> None:
    out = stage(site, tmp_path / "out", API)
    names = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    assert "README.md" not in names and ".DS_Store" not in names
    assert {"index.html", "_headers", "data/lakeview/review.json", "data/try/specs.pdf"} <= names


@pytest.mark.parametrize("missing", ["data/lakeview/review.json", "data/try/rfp.pdf"])
def test_it_does_not_publish_a_site_without_its_exported_files(site: Path, tmp_path: Path, missing: str) -> None:
    """They are not in git, so a fresh clone has none, and the site would go live with an empty sample."""
    (site / missing).unlink()
    with pytest.raises(NotReady, match=missing.split("/")[1]):
        stage(site, tmp_path / "out", API)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("api", [
    "http://gateway.example", "https://gateway.example/reviews", "https://gateway.example; script-src *", "https://gateway.example *",
    "https://*.example", "javascript:alert(1)", "gateway.example", "https://user:pw@gateway.example.com", "https://gateway.example\n  X: y"])
def test_an_odd_address_never_reaches_the_policy(api: str) -> None:
    with pytest.raises(NotReady):
        check_api(api)


def test_the_service_on_this_machine_is_fine_for_a_trial() -> None:
    assert check_api("http://127.0.0.1:8102") == "http://127.0.0.1:8102" and check_api(f"{API}/") == API


def test_the_copy_in_git_has_no_service_behind_it() -> None:
    """Whoever clones the repository must not send their uploads to the owner's service."""
    assert json.loads((SITE / "config.json").read_text()) == {"api": ""}
    assert "azurecontainerapps" not in "".join(p.read_text(encoding="utf-8") for p in SITE.iterdir() if p.is_file() and p.suffix != ".png")
