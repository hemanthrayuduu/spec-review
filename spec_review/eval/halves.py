"""Two fixed halves of the dev labels, for tuning the judge without fooling ourselves (2026-11-14).

Prompt and rule changes are judged on the tune half and reported on both; a change that helps only the tune half is
fitting the labels, not the problem. The split hashes each label's document and text, so it never moves.
"""

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any


def half_of(doc_id: str, source_text: str) -> str:
    digest = hashlib.sha256(f"{doc_id}|{source_text[:60]}".encode()).hexdigest()
    return "tune" if int(digest, 16) % 2 == 0 else "check"


def _label_for(wrong: Mapping[str, Any], golden: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    text = wrong["text"]
    for g in golden:
        if g["doc_id"] == wrong["doc_id"] and g["page"] == wrong["page"] and (
                g["source_text"][:50] in text or text[:50] in g["source_text"]):
            return g
    return None


def half_report(wrong: Sequence[Mapping[str, Any]], golden: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per half: labeled, missing (not extracted), matched, wrong among matched, accuracy, and wrong comply calls.

    `wrong` is a scorecard's status.wrong list; `golden` the labeled requirements with expected_status.
    """
    counts: dict[str, dict[str, int]] = {h: {"labeled": 0, "missing": 0, "wrong": 0, "wrong_comply": 0}
                                         for h in ("tune", "check")}
    for g in golden:
        if g.get("expected_status"):
            counts[half_of(g["doc_id"], g["source_text"])]["labeled"] += 1
    for w in wrong:
        label = _label_for(w, golden)
        half = half_of(label["doc_id"], label["source_text"]) if label else half_of(w["doc_id"], w["text"])
        if w["predicted"] is None:
            counts[half]["missing"] += 1
            continue
        counts[half]["wrong"] += 1
        if w["predicted"] == "comply":
            counts[half]["wrong_comply"] += 1
    out: dict[str, dict[str, Any]] = {}
    for half, c in counts.items():
        matched = c["labeled"] - c["missing"]
        out[half] = {**c, "matched": matched,
                     "accuracy": round((matched - c["wrong"]) / matched, 4) if matched else None}
    return out
