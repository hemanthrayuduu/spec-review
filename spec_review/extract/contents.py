"""Table-of-contents entries settle as "not a requirement" before the model sees them (owner, 2026-11-16).

Every numbered line is a structural candidate, so a contents line such as "3.1.1 Cost Escalation ...... 27" went to the
model, which kept some as requirements (Avila Beach pp.4-5) and rejected others (p.3). An entry is a line that ends in
dot leaders, with or without its page number, on a page holding at least CONTENTS_MIN_ENTRIES of them whose page numbers never go
down. With no page number at all that order check proves nothing, so the page must carry a CONTENTS heading. A data list written the same way ("Number of trains ...... 8") rarely runs in page order, and a line
with a requirement word (shall, minimum, a number with a unit, ...) still goes to the model: recall first.
"""

import re
from collections.abc import Sequence

from spec_review.models import Block, Candidate, CandidateDisposition, Section, Trigger

CONTENTS_REASON = "Table of contents entry (a title with dot leaders to its page), not a requirement."
CONTENTS_MIN_ENTRIES = 3
# A page reference: 4, 13-2, B-1, ii, or a section page label such as 00700-5, 01 33 00-2 or 013301-1 (Sandy, Avila).
PAGE_REF = (r"(?:\d{2}[ _]?\d{2}[ _]?\d{2}(?:\.\d{2})?|\d{5}[A-Z]?)\s?-\s?\d{1,4}|[A-Z]{1,2}-?\d{1,4}"
            r"|\d{1,4}(?:-\d{1,4})?|[ivxlc]{1,6}")
# (?<![.…]) starts a run only at its first dot: without it the engine retries every offset of a long run (quadratic).
ENTRY_RE = re.compile(rf"(?<![.…])(?:\.{{4,}}|…+)\s*(?P<page>{PAGE_REF})?\s*$", re.IGNORECASE)
# The heading a contents page carries: "CONTENTS", "Table of Contents", "TABLE OF CONTENTS (continued)".
HEADING_RE = re.compile(r"\s*(?:table\s+of\s+)?contents\s*(?:\(continued\))?\s*:?\s*", re.IGNORECASE)
_ORDER_RE = re.compile(r"(?P<prefix>.*?)[\s-]*(?P<n>\d{1,4})")
# Triggers that say a line may be a requirement after all; structural and imperative alone do not.
REQUIREMENT_WORDS: frozenset[Trigger] = frozenset({"shall", "must", "required", "minimum", "maximum", "not_less_than",
                                                   "not_more_than", "number_with_unit", "preferred"})


def contents_pages(blocks: Sequence[Block]) -> set[tuple[str, int]]:
    """(doc_id, page) of each page that lists contents: enough entries, with page numbers in order."""
    refs: dict[tuple[str, int], list[str | None]] = {}
    headed: set[tuple[str, int]] = set()
    for b in blocks:
        if b.superseded_by is None and (m := ENTRY_RE.search(b.text)):
            refs.setdefault((b.doc_id, b.page), []).append(m.group("page"))
        elif b.superseded_by is None and HEADING_RE.fullmatch(b.text):
            headed.add((b.doc_id, b.page))
    pages = set()
    for key, found in refs.items():
        order = [k for k in map(_order, found) if k is not None]
        if not order and key not in headed:  # no page numbers: the order check is vacuous, so a heading must vouch
            continue
        if len(found) >= CONTENTS_MIN_ENTRIES and all(a <= b for a, b in zip(order, order[1:], strict=False)):
            pages.add(key)
    return pages


def _order(ref: str | None) -> tuple[str, int] | None:
    """Where a page reference sorts: 00700-12 before 00800-1, 4 before 13; None for a missing or roman one."""
    m = _ORDER_RE.fullmatch(ref) if ref else None
    return (re.sub(r"[\s_.\-]", "", m.group("prefix")).upper(), int(m.group("n"))) if m else None


def is_contents_line(block: Block, pages: set[tuple[str, int]]) -> bool:
    """An entry line of a contents page. Its heading lives in the body, so it is no paragraph's heading."""
    return (block.doc_id, block.page) in pages and ENTRY_RE.search(block.text) is not None


def is_contents_entry(candidate: Candidate, pages: set[tuple[str, int]]) -> bool:
    return ((candidate.doc_id, candidate.page) in pages and ENTRY_RE.search(candidate.sentence) is not None
            and not REQUIREMENT_WORDS & set(candidate.triggers))


def settle_contents_entries(sections: Sequence[Section], pairs: dict[str, list[tuple[int, Candidate]]]
                            ) -> tuple[dict[str, list[tuple[int, Candidate]]], list[CandidateDisposition]]:
    """(the candidates left for the model, by section; a not_requirement disposition for each contents entry)."""
    pages = contents_pages([b for s in sections for b in s.blocks])
    left: dict[str, list[tuple[int, Candidate]]] = {}
    settled: list[CandidateDisposition] = []
    for section_id, items in pairs.items():
        left[section_id] = []
        for i, c in items:
            if is_contents_entry(c, pages):
                settled.append(CandidateDisposition(candidate_id=c.candidate_id, outcome="not_requirement",
                                                    reason=CONTENTS_REASON))
            else:
                left[section_id].append((i, c))
    return left, settled
