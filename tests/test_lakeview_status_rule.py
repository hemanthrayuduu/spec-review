"""Lakeview's dev labels follow the owner's comply rule (2026-11-14): a "comply" label rests on a guaranteed row.

A label whose named capability rows are all typical expects comply_with_clarification instead. Labels change only in
scripts/lakeview_status.py, and the golden file is regenerated from it (scripts/make_lakeview.py).
"""

import csv
import re
from pathlib import Path

from scripts.lakeview_status import STATUS

ROOT = Path(__file__).parents[1]


def test_lakeview_comply_labels_rest_on_a_guarantee() -> None:  # owner's comply rule, 2026-11-14
    with (ROOT / "data/knowledge/capabilities.csv").open(encoding="utf-8") as f:
        basis = {r["capability_id"]: r["basis"] for r in csv.DictReader(f)}
    bad = [key for key, (status, reason) in STATUS.items()
           if status == "comply" and (ids := [i for i in re.findall(r"\b[A-Z]{3}-\d{2}\b", reason) if i in basis])
           and not any(basis[i] == "guaranteed" for i in ids)]
    assert bad == []
