"""Export a finished run as data for the public demo site (public demo plan, 2026-12-24).

    uv run python scripts/export_demo.py runs/demo-lakeview --slug lakeview --title "Lakeview plant upgrade" \\
        --kind synthetic --about "A fictional bid package with an addendum and planted traps."

Writes site/data/<slug>/ (review.json, pages/*.jpg, outputs/*) and refreshes site/data/index.json. The site is open
to anyone, so the export holds only what a visitor may see: the review, the pages it cites, and the drafted outputs.
Logs, local paths, knowledge files and brochure pages never leave this machine. The export stops before anything is
written if the run is not a fictional company's (data/packs/), if any evidence comes from a real manufacturer, or if a
file, Word, Excel and PDF included, holds a path from this machine.
"""

import argparse
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from zipfile import ZipFile

import pymupdf

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from spec_review.public.export import ExportError, ReviewInfo, write_review  # noqa: E402
from spec_review.review.run_view import RunView, load_run  # noqa: E402

SITE_DATA = REPO_ROOT / "site" / "data"
LOCAL = re.compile(r"(?<![\w.])/(?:Users|home|private)/[^\s\"'<]*|file:/+[^\s\"'<]*", re.IGNORECASE)  # not a web address's /home/
TEXT_SUFFIXES = (".json", ".md", ".csv", ".txt")


def readable_texts(f: Path) -> Iterator[str]:
    """Every text a visitor could read in an exported file, its properties included."""
    if f.suffix in TEXT_SUFFIXES:
        yield f.read_text(encoding="utf-8")
    elif f.suffix in (".docx", ".xlsx"):
        with ZipFile(f) as z:
            yield from (z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith((".xml", ".rels")))
    elif f.suffix == ".pdf":
        with pymupdf.open(f) as doc:
            yield json.dumps(doc.metadata) + (doc.get_xml_metadata() or "")
            for page in doc:
                yield page.get_text() + json.dumps([a.info for a in page.annots()])


def check_no_local_paths(folder: Path) -> None:
    for f in sorted(p for p in folder.rglob("*") if p.is_file()):
        for text in readable_texts(f):
            if hit := LOCAL.search(text):
                raise ExportError(f"{f.relative_to(folder)} holds a path from this machine: {hit.group(0)[:80]}")


def export_run(view: RunView, info: ReviewInfo, site_data: Path = SITE_DATA, *, run_dir: Path | None = None) -> Path:
    """site_data/<slug>/ from one finished run. Nothing is written if a file holds a path from this machine."""
    return write_review(view, info, site_data / info.slug, run_dir=run_dir, check=check_no_local_paths)


def write_index(site_data: Path = SITE_DATA) -> Path:
    """site_data/index.json: the packages the site offers, in the order of their titles."""
    rows = []
    for review in sorted(site_data.glob("*/review.json")):
        d = json.loads(review.read_text(encoding="utf-8"))
        rows.append({k: d[k] for k in ("slug", "title", "kind", "about", "company", "total", "counts", "run_date")})
    rows.sort(key=lambda r: r["title"])
    path = site_data / "index.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--slug", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--kind", choices=["synthetic", "public"], required=True)
    ap.add_argument("--about", required=True)
    ap.add_argument("--source-url")
    args = ap.parse_args()
    target = export_run(load_run(args.run_dir, {}), ReviewInfo(slug=args.slug, title=args.title, kind=args.kind,
                                                               about=args.about, source_url=args.source_url),
                        run_dir=args.run_dir)
    write_index()
    size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
    print(f"exported {target.relative_to(REPO_ROOT)}: {len(list((target / 'pages').iterdir()))} pages, "
          f"{len(list((target / 'outputs').iterdir()))} outputs, {size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
