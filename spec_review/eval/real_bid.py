"""Scores on real bids. The answers come from what real people published, never from a model: a manufacturer's written
exceptions to a request (San Luis), and a plant book's own table of contents (Manor)."""

import csv
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from spec_review.extract.text import norm_text
from spec_review.models import CandidateResult, ExtractResult, Section, SectionDecision
from spec_review.segment.paths import section_key

Ours = Literal["yes", "unsure", "no", "terms"]  # terms: Divisions 00 and 01, which every supplier reads


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RealClause(_Row):
    clause_id: str
    doc_id: str
    page: int = Field(ge=1)  # PDF page of the request
    quote: str = Field(min_length=8)  # verbatim from the request
    exceptions: list[int] = Field(min_length=1)  # the manufacturer's own comment numbers
    about: str


class RealBid(_Row):
    package_id: str
    request_url: str
    answer_url: str
    clauses: list[RealClause]
    left_out: dict[str, str] = {}  # comment number: why it is not in the answer key


class RealBidResult(_Row):
    listed: list[str]  # a requirement from the clause's page holds its quote
    open: list[str]  # only a sentence left for an engineer does
    missed: list[str]
    items: int  # every requirement the tool listed, for scale


class SectionLabel(_Row):
    number: str
    title: str
    ours: Ours
    line: str | None = None


def load_real_bids(path: Path) -> list[RealBid]:
    return [RealBid.model_validate(b) for b in json.loads(path.read_text(encoding="utf-8"))]


def load_labels(path: Path) -> list[SectionLabel]:
    with path.open(encoding="utf-8", newline="") as f:
        return [SectionLabel.model_validate({**row, "line": row["line"] or None}) for row in csv.DictReader(f)]


def _folded(text: str) -> str:
    return norm_text(text).casefold()


def clauses_listed(bid: RealBid, extract: ExtractResult, candidates: CandidateResult) -> RealBidResult:
    found = [(r.doc_id, r.page, _folded(r.source_text)) for r in extract.requirements]
    waiting = {d.candidate_id for d in extract.dispositions if d.outcome == "needs_engineer"}
    left = [(c.doc_id, c.page, _folded(c.sentence)) for c in candidates.candidates if c.candidate_id in waiting]

    def holds(rows: list[tuple[str, int, str]], c: RealClause) -> bool:
        return any((doc, page) == (c.doc_id, c.page) and _folded(c.quote) in text for doc, page, text in rows)

    listed = [c.clause_id for c in bid.clauses if holds(found, c)]
    opened = [c.clause_id for c in bid.clauses if c.clause_id not in listed and holds(left, c)]
    return RealBidResult(listed=listed, open=opened, items=len(extract.requirements),
                         missed=[c.clause_id for c in bid.clauses if c.clause_id not in {*listed, *opened}])


def sections_read(labels: Sequence[SectionLabel], sections: Sequence[Section],
                  decisions: Sequence[SectionDecision]) -> dict[str, dict[str, list[str]]]:
    """For each kind of label, the section numbers read in full, in part, not at all, and never found in the book. A
    number the book holds twice counts by its best reading."""
    order = ("in_full", "in_part", "not_read")
    how: dict[str, str] = {}
    for s, d in zip(sections, decisions, strict=True):
        if s.number is None or s.superseded_by is not None:
            continue
        got = "not_read" if not d.keep else "in_part" if d.mentions_only else "in_full"
        key = section_key(s.number)
        how[key] = min(how.get(key, got), got, key=order.index)
    out: dict[str, dict[str, list[str]]] = {o: {k: [] for k in (*order, "not_found")} for o in ("yes", "unsure", "no", "terms")}
    for r in labels:
        out[r.ours][how.get(section_key(r.number), "not_found")].append(r.number)
    return out
