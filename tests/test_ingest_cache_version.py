"""A change to the PDF reader bumps INGEST_VERSION (2026-11-16).

Ingest results are cached by file, INGEST_VERSION and OCR engine. Since the hosted cache moved to the file share,
it outlives deploys, so a reader change without a version bump would serve old results for every PDF read before,
on this machine and on the hosted copy alike. The cache holds what these files produce: read_pdf's lines and pages,
the table rows and regions, and Document Intelligence lines (normalize.py runs after the cache and is not here).
"""

import hashlib
from pathlib import Path

from spec_review.ingest import INGEST_VERSION

ROOT = Path(__file__).resolve().parents[1]
READER = ("spec_review/ingest/__init__.py", "spec_review/ingest/pdf_local.py", "spec_review/ingest/tables.py",
          "spec_review/ingest/azure_docintel.py")
# INGEST_VERSION -> sha256 of READER. Bump the version when the reader's output can change; then add its digest.
KNOWN = {"1b-1": "045acd2007f5689941be7c9b9220db9ed7de0ac92804cffb997323146c733a51",
         # The same version since 2026-12-25, because what a page reads as did not change: the folder of Document
         # Intelligence's page cache became a setting, a used-up quota is asked once and not for every page, a scanned page
         # is found in that cache, each page is let go of after it was searched for tables, and one with far more lines than
         # any real drawing is not searched. On the 571 pages with ruled lines in 37 real documents, both readers gave the
         # same 8,210 rows. Since 2026-12-29 a scanned page over 4 MB is sent as a smaller picture (it could not be read before,
         # and a file with an unread page is not cached), and the lines of a sideways scan are turned after the cache.
         "1b-2": "f4e60598a76980f04d14bfd22338a36709536acc06c2c278e398e179cf4e2ee0"}


def reader_digest() -> str:
    digest = hashlib.sha256()
    for name in READER:
        digest.update(name.encode())
        digest.update((ROOT / name).read_bytes())
    return digest.hexdigest()


def test_a_reader_change_comes_with_a_new_ingest_version() -> None:
    assert KNOWN.get(INGEST_VERSION) == reader_digest(), (
        f"The PDF reader changed under INGEST_VERSION {INGEST_VERSION!r}. If its output can change, bump "
        f"INGEST_VERSION in spec_review/ingest/__init__.py so cached results are read again (they persist on the "
        f"hosted share); then record the digest here: {reader_digest()}")
