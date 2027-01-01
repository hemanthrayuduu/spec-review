"""The website's own files: what they point at exists, they run under the security headers they are served with, and
what they say about the review service is what the service does."""

import re
import shutil
import subprocess
from pathlib import Path
from typing import get_args

import pytest

from spec_review.models import BidPart, MatchStatus
from spec_review.public.limits import NOTE_CHARS, Limits
from spec_review.public.work import STEPS
from scripts.make_try_files import PAGES as SAMPLE_PAGES

SITE = Path(__file__).resolve().parents[1] / "site"
PAGE = (SITE / "index.html").read_text(encoding="utf-8")
SCRIPTS = {p.name: p.read_text(encoding="utf-8") for p in SITE.glob("*.js")}


def headers() -> dict[str, str]:
    lines = (SITE / "_headers").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "/*"  # every path, not just the first page
    return dict(line.strip().split(": ", 1) for line in lines[1:] if line.strip())


def policy() -> dict[str, str]:
    parts = (p.strip().partition(" ") for p in headers()["Content-Security-Policy"].split(";"))
    return {name: value for name, _, value in parts}


def test_the_page_may_only_run_and_load_its_own_files() -> None:
    csp = policy()
    assert csp["default-src"] == "'none'" and csp["script-src"] == "'self'"
    assert csp["frame-ancestors"] == "'none'" and csp["base-uri"] == "'none'"
    assert not [name for name, value in csp.items() if "*" in value or "http:" in value or "unsafe-eval" in value]
    assert headers()["X-Content-Type-Options"] == "nosniff"


def test_nothing_in_the_page_needs_a_header_the_policy_refuses() -> None:
    assert not re.findall(r"<script(?![^>]*\ssrc=)[^>]*>", PAGE)  # an inline script would be blocked
    assert not re.findall(r"\son[a-z]+\s*=", PAGE)  # and so would an inline handler


def test_every_local_file_the_page_names_is_there() -> None:
    css = (SITE / "styles.css").read_text(encoding="utf-8")
    named = re.findall(r'(?:src|href)="(?!https?:|#|data:)([^"]+)"', PAGE) + re.findall(r'url\("([^"]+)"\)', css)
    assert named and not [n for n in named if not (SITE / n).is_file()]


def test_every_module_a_script_imports_is_there() -> None:
    named = [n for text in SCRIPTS.values() for n in re.findall(r'from "\./([^"]+)"', text)]
    assert named and not [n for n in named if n not in SCRIPTS]


def test_the_scripts_never_put_text_on_the_page_as_html() -> None:
    """Everything in a review comes from a stranger's PDF."""
    for name, text in SCRIPTS.items():
        assert not re.findall(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", text), name


def test_the_waiting_page_shows_the_steps_the_engine_reports() -> None:
    listed = re.search(r"export const STEPS = \[(.*?)\];", SCRIPTS["upload.js"], re.DOTALL)
    assert listed is not None and tuple(re.findall(r'"([^"]+)"', listed.group(1))) == STEPS


def test_the_review_screen_knows_every_status() -> None:
    known = re.search(r"const STATUS = \{(.*?)\n\};", SCRIPTS["app.js"], re.DOTALL)
    assert known is not None
    assert set(re.findall(r"^  (\w+): \{", known.group(1), re.MULTILINE)) == {*get_args(MatchStatus), "not_matched"}


def test_the_page_promises_the_limits_the_service_has() -> None:
    limits = Limits(_env_file=None)  # type: ignore[call-arg]
    words = " ".join(re.sub(r"<[^>]+>", " ", PAGE).split())
    for said in (f"up to {limits.pages} pages", f"{limits.pages} pages take about", f"gets {limits.reviews_per_visitor} reviews a day",
                 f"At most {limits.files} PDFs, {limits.upload_mb} MB and {limits.pages} pages together",
                 f"deleted with the review after {limits.keep_days} days", f"Use {SAMPLE_PAGES} pages of the Lakeview bid"):
        assert said in words, said
    assert f"deleted after {limits.keep_days} days" in SCRIPTS["app.js"]
    assert f'maxlength: "{NOTE_CHARS}"' in SCRIPTS["app.js"] and f"data.items, {NOTE_CHARS})" in SCRIPTS["upload.js"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the site's own tests")
def test_the_rules_of_the_upload_pages() -> None:
    done = subprocess.run(["node", "--test", str(Path(__file__).parent / "site" / "upload.test.mjs")], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout[-3000:]


def test_the_review_screen_knows_every_part_of_the_bid() -> None:
    listed = re.search(r"const PARTS = \[(.*?)\];", SCRIPTS["app.js"])
    assert listed is not None and tuple(re.findall(r'"([^"]+)"', listed.group(1))) == get_args(BidPart)
    app = (SITE.parent / "app/views/common.py").read_text(encoding="utf-8")
    assert re.search(r"^PARTS = (\(.*\))  # models.BidPart$", app, re.MULTILINE).group(1) == str(get_args(BidPart)).replace("'", '"')  # type: ignore[union-attr]
