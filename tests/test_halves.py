"""The tune and check halves of the Lakeview labels (judge tuning, 2026-11-14): tune on one, report both."""

from spec_review.eval.halves import half_of, half_report

GOLDEN = [
    {"doc_id": "specs", "page": 3, "source_text": f"Requirement number {i} shall hold.", "expected_status": "comply"}
    for i in range(40)
]


def test_half_of_is_stable_and_splits_roughly_in_two() -> None:
    halves = [half_of(g["doc_id"], g["source_text"]) for g in GOLDEN]
    assert halves == [half_of(g["doc_id"], g["source_text"]) for g in GOLDEN]  # deterministic
    assert set(halves) == {"tune", "check"} and 10 <= halves.count("tune") <= 30


def test_half_report_counts_accuracy_and_wrong_comply_per_half() -> None:
    first = GOLDEN[0]
    wrong = [
        {"expected": "comply", "predicted": "needs_engineer", "doc_id": "specs", "page": 3,
         "text": first["source_text"]},
        {"expected": "needs_engineer", "predicted": "comply", "doc_id": "specs", "page": 3,
         "text": GOLDEN[1]["source_text"]},
        {"expected": "comply", "predicted": None, "doc_id": "specs", "page": 3, "text": GOLDEN[2]["source_text"]},
    ]
    report = half_report(wrong, GOLDEN)
    total = {k: report["tune"][k] + report["check"][k] for k in ("labeled", "missing", "matched", "wrong")}
    assert total == {"labeled": 40, "missing": 1, "matched": 39, "wrong": 2}
    assert report["tune"]["wrong_comply"] + report["check"]["wrong_comply"] == 1
    for half in ("tune", "check"):
        r = report[half]
        assert r["accuracy"] == round((r["matched"] - r["wrong"]) / r["matched"], 4)
