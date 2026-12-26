"""The public engine over temporary folders, with a fake pipeline that leaves a finished run: no network, no model."""

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pymupdf
from fastapi.testclient import TestClient

from pdf_fixtures import make_pdf
from run_fixtures import match_report, requirements, segment
from spec_review.config import REPO_ROOT, Settings
from spec_review.models import Brief, ExtractResult, RunInfo
from spec_review.public.folders import PUBLISHED, in_own_folder
from spec_review.public.http import KEY_HEADER
from spec_review.public.status import ReviewStatus, read_status
from spec_review.runs import RunWriter

KEY = "e" * 64
TOKEN, OTHER, THIRD, FOURTH = ("0123456789abcdef" * 2, "f" * 32, "a" * 32, "b" * 32)
LARKMERE = REPO_ROOT / "data" / "packs" / "larkmere"


def engine_settings(tmp_path: Path, **changes: Any) -> Settings:
    fields: dict[str, Any] = {"engine_key": KEY, "engine_dir": tmp_path / "engine", "knowledge_dir": LARKMERE,
                              "job_in_subprocess": False, "llm_price_input_per_mtok": 0.25, "llm_price_output_per_mtok": 2.0}
    return in_own_folder(Settings(_env_file=None, **(fields | changes)))


def published(settings: Settings) -> Path:
    return settings.engine_dir / PUBLISHED


def two_pages(tmp_path: Path) -> bytes:
    """specs.pdf as review_runner cites it: three requirements on two pages."""
    return make_pdf(tmp_path / "made" / "specs.pdf",
                    ["<p>2.01 A. Screen openings shall not exceed 6 mm.</p><p>B. Membranes shall carry a warranty of "
                     "7 years.</p>", "<p>C. Effluent total phosphorus shall not exceed 0.1 mg/L.</p>"]).read_bytes()


def locked(tmp_path: Path) -> bytes:
    with pymupdf.open(stream=two_pages(tmp_path), filetype="pdf") as doc:
        return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="secret")


def review_runner(package_dir: Path, writer: RunWriter, company: str = "Larkmere (fictional demo company)") -> None:
    """What the pipeline leaves behind when it runs with a fictional company's pack."""
    writer.write("run", RunInfo(run_id=writer.run_id, package_id=package_dir.name, package_dir=str(package_dir),
                                created=datetime.now(UTC), provider="fake", company=company))
    writer.write("addenda", segment())
    writer.write("extract", ExtractResult(package_id=package_dir.name, requirements=requirements()))
    writer.write("brief", Brief(package_id=package_dir.name))
    report = match_report()
    writer.write("match", report.model_copy(update={"evidence": {
        k: e.model_copy(update={"origin": "synthetic", "ref": "synthetic_product_data"}) for k, e in report.evidence.items()}}))


def send(client: TestClient, token: str, *files: tuple[str, bytes], title: str = "Plant upgrade", key: str = KEY) -> Any:
    return client.post(f"/public/reviews/{token}", data={"title": title}, headers={KEY_HEADER: key},
                       files=[("files", (name, data, "application/pdf")) for name, data in files])


def status_of(settings: Settings, token: str) -> ReviewStatus | None:
    return read_status(published(settings), token, datetime.now(UTC))


def wait_for(settings: Settings, token: str, *states: str, timeout: float = 10.0) -> ReviewStatus:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        found = status_of(settings, token)
        if found is not None and found.state in (states or ("done", "failed")):
            return found
        time.sleep(0.01)
    raise AssertionError(f"the review is still {status_of(settings, token)}")


def on_disk(*folders: Path) -> list[str]:
    """Every file under the folders, except the budget the engine keeps."""
    return sorted(p.name for folder in folders if folder.is_dir() for p in folder.rglob("*")
                  if p.is_file() and p.name != "budget.json")
