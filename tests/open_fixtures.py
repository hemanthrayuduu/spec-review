"""Extra run files for open candidates: dispositions settled as needs_engineer, dismissed shall sentences, failed groups."""

from pathlib import Path

from run_fixtures import requirements
from spec_review.models import (Candidate, CandidateDisposition, CandidateResult, ExtractResult, RejectedRecord,
                                VerifyReport)
from spec_review.runs import RunWriter

C_OPEN, C_LOST, C_SHALL, C_PLAIN = "specs#1:c1", "specs#1:c9", "specs#1:c2", "specs#1:c3"


def candidates() -> CandidateResult:
    mk = lambda cid, page, text: Candidate(candidate_id=cid, section_id="specs#1", doc_id="specs", paragraph_path="2.01.D",  # noqa: E731
                                           page=page, sentence=text, triggers=["shall"])
    return CandidateResult(package_id="pkg", candidates=[
        mk(C_OPEN, 2, "The supplier shall coordinate all work with the Owner."),
        mk(C_SHALL, 2, "Spare parts shall be stocked on site."),
        mk(C_PLAIN, 1, "Pumps are shown on drawing M-2.")])  # no cited candidate for C_LOST on purpose


def dispositions() -> list[CandidateDisposition]:
    return [CandidateDisposition(candidate_id=C_OPEN, outcome="needs_engineer", reason="model could not decide"),
            CandidateDisposition(candidate_id=C_LOST, outcome="needs_engineer", reason="group call failed"),
            CandidateDisposition(candidate_id=C_SHALL, outcome="not_requirement", reason="general note"),
            CandidateDisposition(candidate_id=C_PLAIN, outcome="not_requirement", reason="drawing reference")]


def add_open(run_dir: Path, *, with_candidates: bool = True, groups_failed: int = 0) -> None:
    w = RunWriter(run_dir.name, root=run_dir.parent)
    w.write("extract", ExtractResult(package_id="pkg", requirements=requirements(), dispositions=dispositions(),
                                     rejected=[RejectedRecord(group_id="g1", source_text="x", reason="call_failed",
                                                              detail="boom", candidate_ids=[C_LOST])]))
    if with_candidates:
        w.write("candidates", candidates())
    w.write("verify", VerifyReport(package_id="pkg", records_total=3, quote_passed=3, number_passed=3,
                                   quote_pass_rate=1.0, number_pass_rate=1.0, citation_ok=3,
                                   records_without_candidate=0, candidates_total=4, groups_total=3,
                                   groups_failed=groups_failed))
