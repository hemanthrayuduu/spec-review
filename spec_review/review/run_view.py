"""One run as the engineer reviews it: each requirement with its match result and its newest decision.

The final status is the engineer's decision when there is one, else the AI's status, which outputs mark as a draft
(CLAUDE.md rule 4). A run with no match.json, or a skipped match, still loads: its items read "not matched".
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from spec_review.extract.mentions import OUTSIDE_REASON
from spec_review.filter.mentions import WATER_EQUIPMENT
from spec_review.match.context import section_id_of
from spec_review.models import (
    BidPart,
    AddendumChange,
    Brief,
    CandidateResult,
    CoverageReport,
    Evidence,
    ExtractResult,
    FilterResult,
    MatchReport,
    MatchResult,
    MatchStatus,
    RejectedRecord,
    Requirement,
    ReviewDecision,
    RunInfo,
    Section,
    SectionDecision,
    SegmentResult,
    VerifyReport,
)
from spec_review.segment.paths import section_key

CODES: dict[str, str] = {"comply": "C", "comply_with_clarification": "R", "deviation": "D", "needs_engineer": "?",
                         "not_applicable": ""}
M = TypeVar("M", bound=BaseModel)


@dataclass
class Item:
    req: Requirement
    result: MatchResult | None
    decision: ReviewDecision | None
    evidence: list[Evidence] = field(default_factory=list)
    part: BidPart | None = None  # which part of the bid its section belongs to; None: this review has no parts

    @property
    def final_status(self) -> MatchStatus | None:
        if self.decision is not None:
            return self.decision.final_status
        return self.result.status if self.result is not None else None

    @property
    def reviewed(self) -> bool:
        return self.decision is not None

    @property
    def code(self) -> str:
        return CODES[self.final_status] if self.final_status else ""


CANDIDATE_PREFIX = "candidate:"  # a decision on an open candidate is stored under this prefix plus its candidate id
MANDATORY_WORD = re.compile(r"\b(shall|must)\b", re.IGNORECASE)
NO_CITATION = "no citation: this candidate is not in candidates.json, so its document, page and text are unknown"


@dataclass
class OpenCandidate:
    """A candidate sentence that extraction settled as needs_engineer. It is not an Item (no requirement record
    exists), so the Checklist, the letter and the questions list it from here. doc_id, page and text stay None when
    candidates.json does not hold the candidate: nothing is invented."""

    candidate_id: str
    reason: str
    doc_id: str | None = None
    page: int | None = None
    paragraph_path: str | None = None
    text: str | None = None
    decision: ReviewDecision | None = None

    @property
    def key(self) -> str:
        return CANDIDATE_PREFIX + self.candidate_id

    @property
    def cited(self) -> bool:
        return self.doc_id is not None and self.page is not None

    @property
    def final_status(self) -> MatchStatus:
        return self.decision.final_status if self.decision else "needs_engineer"

    @property
    def is_open(self) -> bool:
        return self.final_status == "needs_engineer"

    @property
    def where(self) -> str:
        return f"{self.doc_id} p.{self.page}" + (f", paragraph {self.paragraph_path}" if self.paragraph_path else "") \
            if self.cited else NO_CITATION


@dataclass
class DismissedCandidate:
    """A candidate dismissed as "not a requirement" whose sentence contains shall or must (review item 18)."""

    candidate_id: str
    reason: str
    doc_id: str
    page: int
    paragraph_path: str
    text: str


@dataclass
class RunView:
    run_id: str
    info: RunInfo | None
    items: list[Item]
    brief: Brief
    addenda: list[AddendumChange]
    sections: list[Section]
    match: MatchReport | None
    evidence: dict[str, Evidence]
    partial_rejects: list[RejectedRecord] = field(default_factory=list)  # failed a check; a sibling record passed
    coverage: CoverageReport | None = None  # skipped files and needs-OCR pages (review 2026-12-02, item 5)
    candidates: list[OpenCandidate] = field(default_factory=list)  # every needs_engineer candidate, decided or not
    dismissed_shall: list[DismissedCandidate] = field(default_factory=list)
    groups_failed: int = 0  # extraction groups whose model call failed (verify.json)
    candidates_known: bool = False  # candidates.json was readable, so dismissed sentences could be checked
    partly_read: list[Section] = field(default_factory=list)  # about something else: read where they name our equipment
    not_read: list[Section] = field(default_factory=list)  # left out by the filter
    # Water equipment (Division 46) read in full whose title names none of our products, so its items are under "Other
    # sections". The product map cannot know every name, so an engineer is told (review 2026-12-31: Manor's thickener).
    maybe_ours: list[str] = field(default_factory=list)

    @property
    def unreviewed(self) -> int:
        return sum(not i.reviewed for i in self.items)

    @property
    def open_candidates(self) -> list[OpenCandidate]:
        """Candidates still needing an engineer: no decision yet, or a decision that leaves them needs_engineer."""
        return [c for c in self.candidates if c.is_open]

    @property
    def decided_candidates(self) -> list[OpenCandidate]:
        return [c for c in self.candidates if not c.is_open]

    @property
    def open_count(self) -> int:
        """Everything still open: items without an engineer's answer, plus open candidates."""
        return sum(i.final_status in (None, "needs_engineer") for i in self.items) + len(self.open_candidates)

    @property
    def draft_banner(self) -> str | None:
        n, k = self.unreviewed, len(self.open_candidates)
        parts = []
        if n:
            parts.append(f"{n} of {len(self.items)} items not yet reviewed by an engineer")
        if k:
            parts.append(f"{k} candidate{'' if k == 1 else 's'} still need{'s' if k == 1 else ''} an engineer and "
                         f"{'is' if k == 1 else 'are'} not in the checklist")
        return f"DRAFT: {'; '.join(parts)}." if parts else None

    @property
    def match_state(self) -> str:
        """"none" (no match.json), "failed" (matching broke), "skipped" (size guard) or "matched"."""
        if self.match is None:
            return "none"
        return "failed" if self.match.failed else "skipped" if self.match.skipped else "matched"

    @property
    def match_notes(self) -> list[str]:
        """Why items read "not matched" or "needs_engineer" without a judge: the match stage's notes."""
        return list(self.match.notes) if self.match is not None else []

    def item(self, req_id: str) -> Item:
        for i in self.items:
            if i.req.req_id == req_id:
                return i
        raise KeyError(req_id)


def status_label(item: Item) -> str:
    if item.final_status is None:
        return "not matched"
    return item.final_status if item.reviewed else f"{item.final_status} (draft)"


def _read(path: Path, model: type[M]) -> M | None:
    return model.model_validate_json(path.read_text(encoding="utf-8")) if path.is_file() else None


def _read_optional(path: Path, model: type[M]) -> M | None:
    """A file only the open-candidate lists need: an old run whose copy no longer validates loads without them."""
    try:
        return _read(path, model)
    except (OSError, ValueError):
        return None


def _maybe_ours(items: list[Item], decided: dict[str, SectionDecision]) -> list[str]:
    """RunView.maybe_ours: number and title of each such section that gave an item, in the bid's order."""
    ids = dict.fromkeys(section_id_of(i.req.req_id) for i in items if i.part == "Other sections")
    return [f"{d.number} {d.title}" for x in ids if (d := decided.get(x)) and not d.mentions_only
            and section_key(d.number or "").startswith(WATER_EQUIPMENT)]


def load_run(run_dir: Path, decisions: dict[str, ReviewDecision]) -> RunView:
    extract = _read(run_dir / "extract.json", ExtractResult)
    if extract is None:
        raise FileNotFoundError(f"{run_dir} has no extract.json")
    match = _read(run_dir / "match.json", MatchReport)
    results = {r.req_id: r for r in match.results} if match is not None and not match.skipped else {}
    evidence = match.evidence if match is not None else {}
    segment = _read(run_dir / "addenda.json", SegmentResult)
    filtered = _read(run_dir / "filter.json", FilterResult)
    decided = {d.section_id: d for d in filtered.decisions} if filtered else {}
    current = [s for s in (segment.sections if segment else []) if s.superseded_by is None and s.section_id in decided]
    items = []
    for req in extract.requirements:
        result = results.get(req.req_id)
        cited = [evidence[i] for i in result.evidence_ids if i in evidence] if result else []
        section = decided.get(section_id_of(req.req_id))
        items.append(Item(req=req, result=result, decision=decisions.get(req.req_id), evidence=cited,
                          part=section.part if section else None))
    cands = _read_optional(run_dir / "candidates.json", CandidateResult)
    by_id = {c.candidate_id: c for c in cands.candidates} if cands else {}
    open_list, dismissed = [], []
    for d in extract.dispositions:
        c = by_id.get(d.candidate_id)
        if d.outcome == "needs_engineer":
            open_list.append(OpenCandidate(
                candidate_id=d.candidate_id, reason=d.reason or "", doc_id=c.doc_id if c else None,
                page=c.page if c else None, paragraph_path=(c.paragraph_path or None) if c else None,
                text=c.sentence if c else None, decision=decisions.get(CANDIDATE_PREFIX + d.candidate_id)))
        elif (d.outcome == "not_requirement" and d.reason != OUTSIDE_REASON  # the brief counts those by section
              and c is not None and MANDATORY_WORD.search(c.sentence)):
            dismissed.append(DismissedCandidate(d.candidate_id, d.reason or "", c.doc_id, c.page, c.paragraph_path,
                                                c.sentence))
    verify = _read_optional(run_dir / "verify.json", VerifyReport)
    settled = {d.candidate_id for d in extract.dispositions if d.outcome == "requirement" and d.rejected_checks}
    partial = [r for r in extract.rejected if any(c in settled for c in r.candidate_ids)]
    return RunView(run_id=run_dir.name, info=_read(run_dir / "run.json", RunInfo), items=items,
                   brief=_read(run_dir / "brief.json", Brief) or Brief(package_id=extract.package_id),
                   addenda=segment.addenda if segment else [], sections=segment.sections if segment else [],
                   match=match, evidence=evidence, partial_rejects=partial, coverage=_read(run_dir / "coverage.json", CoverageReport),
                   candidates=open_list, dismissed_shall=dismissed, candidates_known=cands is not None,
                   groups_failed=verify.groups_failed if verify else 0,
                   partly_read=[s for s in current if decided[s.section_id].mentions_only],
                   not_read=[s for s in current if not decided[s.section_id].keep],
                   maybe_ours=_maybe_ours(items, decided))
