"""The sample a visitor can upload when they have no bid at hand: 16 pages of the fictional Lakeview package.

    uv run python scripts/make_try_files.py

Writes site/data/try/: the RFP, the pages of the specifications that a screen and clarifier maker reads, and the
addendum. scripts/make_lakeview.py makes the whole package. After its first review the service answers this one from its
cache, so it costs next to nothing however many visitors try it.
"""

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

import pymupdf

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from scripts.export_demo import SITE_DATA, check_no_local_paths  # noqa: E402

LAKEVIEW = REPO_ROOT / "data" / "raw" / "dev" / "lakeview"
SECTIONS = ("SECTION 01 33 00", "SECTION 46 21 00", "SECTION 46 43 00")  # submittals, band screens, clarifiers
PAGES = 16  # in all, as the upload page says


def section_pages(doc: pymupdf.Document, wanted: tuple[str, ...]) -> list[int]:
    """The pages, from 0, of the sections that start with these lines. A section ends where the next one starts."""
    pages, on, found = [], False, set()
    for n, page in enumerate(doc):
        first = next((line.strip() for line in page.get_text().splitlines() if line.strip()), "")
        if first.startswith("SECTION "):
            on = first in wanted
            found.add(first)
        if on:
            pages.append(n)
    if missing := [s for s in wanted if s not in found]:
        sys.exit(f"nothing written: the specifications have no {', '.join(missing)}")
    return pages


def make(package: Path, out: Path) -> dict[str, int]:
    """The files in out, and how many pages each has. Nothing is written there until all of it is right."""
    counts = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("rfp.pdf", "specs.pdf", "addendum_1.pdf"):
            with pymupdf.open(package / name) as doc:
                if name == "specs.pdf":
                    doc.select([0, *section_pages(doc, SECTIONS)])  # the cover, then the sections
                doc.set_metadata({})  # first, because the next line keeps every field it doesn't name
                doc.set_metadata({"title": f"Lakeview, a fictional bid package: {Path(name).stem}"})
                doc.del_xml_metadata()
                doc.save(Path(tmp) / name, garbage=4, deflate=True)
                counts[name] = len(doc)
        if sum(counts.values()) != PAGES:
            sys.exit(f"nothing written: the sample has {sum(counts.values())} pages, and site/index.html says {PAGES}")
        check_no_local_paths(Path(tmp))
        shutil.copytree(tmp, out, dirs_exist_ok=True)
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--package", type=Path, default=LAKEVIEW)
    ap.add_argument("--out", type=Path, default=SITE_DATA / "try")
    args = ap.parse_args()
    counts = make(args.package, args.out)
    print(f"{args.out}: " + ", ".join(f"{name} {n} pages" for name, n in counts.items()) + f"; {sum(counts.values())} in all")


if __name__ == "__main__":
    main()
