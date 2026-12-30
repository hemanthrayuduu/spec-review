"""In a section about something else, only the paragraphs that name the company's equipment go to the model.

The filter marks such a section (SectionDecision.mentions_only) and knows which paragraphs those are. Everything else
settles here as "not a requirement" with OUTSIDE_REASON, so nothing is dropped silently.
"""

from collections.abc import Sequence

from spec_review.filter.mentions import Names, paragraphs_read
from spec_review.filter.product_map import ProductMap
from spec_review.models import Candidate, CandidateDisposition, Section, SectionDecision

OUTSIDE_REASON = "In a section about something else, in a paragraph that does not name the company's equipment."


def settle_outside(sections: Sequence[Section], decisions: Sequence[SectionDecision],
                   pairs: dict[str, list[tuple[int, Candidate]]], pmap: ProductMap
                   ) -> tuple[dict[str, list[tuple[int, Candidate]]], list[CandidateDisposition]]:
    """(the candidates left for the model, by section; a not_requirement disposition for each one outside). sections are
    all the sections read for requirements, ours included: their numbers and titles count as names too."""
    limited = {d.section_id for d in decisions if d.mentions_only}
    left = dict(pairs)
    settled: list[CandidateDisposition] = []
    if not limited:
        return left, settled
    names = Names(sections, pmap)
    for s in sections:
        if s.section_id not in limited:
            continue
        read = paragraphs_read(s, names)
        left[s.section_id] = []
        for i, c in pairs[s.section_id]:
            if read[i] or names.found_in(c.sentence):  # a sentence can run on into the next paragraph's block
                left[s.section_id].append((i, c))
            else:
                settled.append(CandidateDisposition(candidate_id=c.candidate_id, outcome="not_requirement",
                                                    reason=OUTSIDE_REASON))
    return left, settled
