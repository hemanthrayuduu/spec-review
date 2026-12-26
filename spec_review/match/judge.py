"""The LLM judge (spec 8.13): one call per requirement the rules did not settle, with evidence rules in code.

Since 2026-11-14 (owner) a comply needs a guaranteed row; a typical value drafts comply_with_clarification.
"""

import json
import logging
from collections import Counter
from pathlib import Path

from spec_review.knowledge.capabilities import NUTRIENTS
from spec_review.llm.client import LLMClient, LLMError, LLMResponseError
from spec_review.models import ContractModel, Evidence, MatchResult, MatchStatus, Requirement

# v5 (the comply rule in the prompt) measured worse on 2026-11-14, so the rule lives in enforce(); see tuning-2026-11.md
PROMPT_ID = "judge_v9"  # v9: v8 with field-service coverage up front, deviation only for what sizing cannot change
PROMPT = (Path(__file__).parent / "prompts" / f"{PROMPT_ID}.md").read_text(encoding="utf-8")
logger = logging.getLogger("spec_review.match")
RETRY_NOTE = "\n\nYour previous reply was invalid: {detail}\nReturn JSON that matches the schema."
DECISIVE = ("comply", "comply_with_clarification", "deviation")


class JudgeReply(ContractModel):  # every field required, so strict mode accepts the schema
    status: MatchStatus
    reason: str
    evidence_ids: list[str]
    confidence: float


def render_judge_prompt(req: Requirement, lines: list[str], evidence: list[Evidence], context: str = "") -> str:
    requirement: dict[str, object] = {"section_number": req.section_number, "section_title": req.section_title}
    if context:  # the headings and lead-ins above the paragraph (tuning round 3); absent keeps older prompts identical
        requirement["context"] = context
    requirement.update({"product_lines": lines, "doc_id": req.doc_id, "page": req.page, "source_text": req.source_text,
                        "category": req.category, "parameter": req.parameter, "operator": req.operator,
                        "value": req.value, "unit": req.unit, "mandatory": req.mandatory})
    lines_out = [f"[{e.evidence_id}] ({e.source}, {e.origin}, {e.basis or '-'}; {e.ref} p.{e.page or '-'}) {e.text}"
                 for e in evidence] or ["(no evidence found)"]
    return PROMPT.replace("{requirement_json}", json.dumps(requirement, indent=2, ensure_ascii=False)) \
                 .replace("{evidence}", "\n".join(lines_out))


def settles(e: Evidence) -> bool:
    """Only guaranteed or typical capability rows settle a status (design 7.3, Task 4 ruling)."""
    return e.source == "capability" and e.basis in ("guaranteed", "typical")


def settles_comply(e: Evidence) -> bool:
    """Only a guaranteed capability row settles comply (owner, 2026-11-14): a typical value is not a promise, so it
    drafts comply_with_clarification, with the value stated."""
    return e.source == "capability" and e.basis == "guaranteed"


def enforce(req_id: str, reply: JudgeReply, evidence: list[Evidence], *, nutrient: bool = False) -> MatchResult:
    """The evidence rules in code. A nutrient requirement (phosphorus, nitrogen, ammonia) is settled only by a
    capability row about a nutrient, so a guaranteed row about something else can't decide it (final review).
    A comply that only a typical row supports becomes comply_with_clarification stating that value (owner,
    2026-11-14); the letter uses this reason as the clarification."""
    known = {e.evidence_id: e for e in evidence}
    cited = list(dict.fromkeys(i for i in reply.evidence_ids if i in known))  # first of each, unknown ids dropped
    dropped = list(dict.fromkeys(i for i in reply.evidence_ids if i not in known))
    status, reason, gated_from = reply.status, reply.reason.strip() or "No reason given.", None
    if status in DECISIVE and not cited:
        status, gated_from = "needs_engineer", reply.status
        reason = f"No supporting evidence cited. Judge said {reply.status}: {reason}"
    elif status in DECISIVE and not any(settles(known[i]) for i in cited):
        status, gated_from = "needs_engineer", reply.status
        reason = f"Cited evidence is only claims, brochure text, or past exceptions. Judge said {reply.status}: {reason}"
    elif status in DECISIVE and nutrient and not any(settles(known[i]) and NUTRIENTS.search(known[i].text)
                                                     for i in cited):
        status, gated_from = "needs_engineer", reply.status
        reason = f"No settling evidence is about this nutrient. Judge said {reply.status}: {reason}"
    elif status == "comply" and not any(settles_comply(known[i]) for i in cited):
        status, gated_from = "comply_with_clarification", reply.status
        typical = next(known[i] for i in cited if settles(known[i]))  # exists: the branch above did not fire
        reason = (f"Typical value, not a guarantee: {typical.text} ({typical.ref} p.{typical.page or '-'}). "
                  f"Judge said comply: {reason}")
    if dropped:
        logger.warning("%s: judge cited evidence ids not in its evidence list: %s", req_id, dropped)
        reason = f"{reason} Dropped evidence ids not in the evidence list: {', '.join(dropped)}."
    return MatchResult(req_id=req_id, status=status, method="llm", reason=reason, evidence_ids=cited,
                       confidence=min(max(reply.confidence, 0.0), 1.0), gated_from=gated_from,
                       uses_synthetic=any(known[i].origin == "synthetic" for i in cited))


def _failed(req_id: str, error: LLMError) -> MatchResult:
    return MatchResult(req_id=req_id, status="needs_engineer", method="llm", reason=f"judge call failed: {error}",
                       confidence=0.0)


def vote_prompt_ids(votes: int) -> list[str]:
    """Vote 1 keeps the plain prompt id (and its cached replies); later votes get their own ids, so the reply cache
    samples the model again instead of repeating vote 1 (tuning round 3)."""
    return [PROMPT_ID] + [f"{PROMPT_ID}#v{n}" for n in range(2, votes + 1)]


def _ask(client: LLMClient, prompt_id: str, prompts: list[str]) -> tuple[list[JudgeReply | LLMError], int]:
    first = client.complete_many(prompt_id, prompts, JudgeReply)
    calls = len(prompts)
    retry = [i for i, r in enumerate(first) if isinstance(r, LLMResponseError)]
    replies: list[JudgeReply | LLMError] = list(first)
    if retry:
        again = client.complete_many(prompt_id, [prompts[i] + RETRY_NOTE.format(detail=str(first[i])[:2000])
                                                 for i in retry], JudgeReply)
        calls += len(retry)
        for i, r in zip(retry, again):
            replies[i] = r
    return replies, calls


def majority(replies: list[JudgeReply], unanimous_comply: bool = False) -> JudgeReply:
    """The status most votes agree on. Without a strict majority the item goes to the engineer, and with
    unanimous_comply a comply needs every vote (owner, 2026-11-14: a wrong comply is the worst failure)."""
    if len(replies) == 1:
        return replies[0]
    counts = Counter(r.status for r in replies)
    status, n = counts.most_common(1)[0]
    if 2 * n <= len(replies):
        split = ", ".join(r.status for r in replies)
        return JudgeReply(status="needs_engineer", reason=f"The judge's votes split ({split}): an engineer decides.",
                          evidence_ids=[], confidence=min(r.confidence for r in replies))
    if status == "comply" and unanimous_comply and n < len(replies):
        return JudgeReply(status="needs_engineer",
                          reason=f"Only {n} of {len(replies)} votes said comply: an engineer decides.",
                          evidence_ids=[], confidence=min(r.confidence for r in replies))
    chosen = next(r for r in replies if r.status == status)
    return chosen.model_copy(update={"reason": f"{chosen.reason.strip()} ({n} of {len(replies)} votes)"})


def judge_requirements(reqs: list[Requirement], lines: dict[str, list[str]], evidence: dict[str, list[Evidence]],
                       client: LLMClient, votes: int = 1, contexts: dict[str, str] | None = None,
                       unanimous_comply: bool = False) -> tuple[list[MatchResult], int, int]:
    """Results in input order, the number of calls made, and how many requirements ended in a failed call.

    With votes above 1, each requirement is judged that many times and the majority status is kept."""
    contexts = contexts or {}
    prompts = [render_judge_prompt(r, lines[r.req_id], evidence[r.req_id], contexts.get(r.req_id, "")) for r in reqs]
    rounds, calls = [], 0
    for prompt_id in vote_prompt_ids(votes):
        replies, n = _ask(client, prompt_id, prompts)
        rounds.append(replies)
        calls += n
    results, failed = [], 0
    for i, req in enumerate(reqs):
        valid = [r for rnd in rounds if isinstance(r := rnd[i], JudgeReply)]
        if not valid:
            failed += 1
            error = rounds[0][i]
            results.append(_failed(req.req_id, error if isinstance(error, LLMError) else LLMError("no reply")))
            continue
        nutrient = NUTRIENTS.search(f"{req.parameter or ''} {req.source_text}") is not None
        results.append(enforce(req.req_id, majority(valid, unanimous_comply), evidence[req.req_id], nutrient=nutrient))
    return results, calls, failed
