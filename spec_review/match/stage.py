"""The match stage (design 7.4): route, rules, evidence, judge, gate. Writes runs/<run_id>/match.json."""

import logging
from collections import Counter
from pathlib import Path
from typing import get_args

from spec_review.config import Settings
from spec_review.knowledge.azure_search import SearchError
from spec_review.knowledge.capabilities import KnowledgeError
from spec_review.knowledge.index import KnowledgeBase, load_knowledge
from spec_review.llm.client import LLMClient, LLMError, RunBudget, get_client
from spec_review.match.context import section_id_of
from spec_review.match.evidence import find_evidence
from spec_review.match.gate import apply_gate
from spec_review.match.judge import judge_requirements
from spec_review.match.rules import rule_check
from spec_review.models import BidPart, ExtractResult, MatchReport, MatchResult, Requirement, SectionDecision

logger = logging.getLogger("spec_review.match")
COST_PER_1000 = 0.75  # rough Azure cost of judging 1,000 requirements with gpt-5-mini
__all__ = ["section_id_of"]  # kept importable from here for older callers


def product_lines_for(req: Requirement, decisions: dict[str, SectionDecision]) -> list[str]:
    d = decisions.get(section_id_of(req.req_id))
    return list(d.product_lines) if d is not None and d.product_lines else ["general"]


def judging_order(req: Requirement, decisions: dict[str, SectionDecision]) -> int:
    """The company's equipment first, contract terms last: a review can reach its spending limit on the way."""
    d = decisions.get(section_id_of(req.req_id))
    return get_args(BidPart).index(d.part) if d is not None and d.part is not None else len(get_args(BidPart))


def run_match(package_id: str, reqs: list[Requirement], decisions: dict[str, SectionDecision], kb: KnowledgeBase,
              client: LLMClient, judge_client: LLMClient, threshold: float, votes: int = 1,
              contexts: dict[str, str] | None = None, unanimous_comply: bool = False) -> MatchReport:
    lines = {r.req_id: product_lines_for(r, decisions) for r in reqs}
    results: dict[str, MatchResult] = {}
    for r in reqs:
        if (ruled := rule_check(r, lines[r.req_id], kb.capabilities)) is not None:
            results[r.req_id] = ruled
    rest = [r for r in reqs if r.req_id not in results]
    search_failures: dict[str, str] = {}
    evidence = find_evidence(rest, kb, client, contexts, failures=search_failures)
    for r in rest:  # one failed search fails one requirement: an engineer decides it (review 2026-12-02, item 12)
        if (why := search_failures.get(r.req_id)) is not None:
            results[r.req_id] = MatchResult(req_id=r.req_id, status="needs_engineer", method="llm", confidence=0.0,
                                            reason=f"evidence search failed, so the requirement was not judged: {why}")
    rest = sorted((r for r in rest if r.req_id not in search_failures), key=lambda r: judging_order(r, decisions))
    judged, calls, failed = judge_requirements(rest, lines, evidence, judge_client, votes=votes, contexts=contexts,
                                               unanimous_comply=unanimous_comply)
    judged, gated = apply_gate(judged, threshold)
    results.update({m.req_id: m for m in judged})
    ordered = [results[r.req_id] for r in reqs]
    shown = {req_id: [e.evidence_id for e in items] for req_id, items in evidence.items()}
    ids = {i for m in ordered for i in m.evidence_ids} | {i for seen in shown.values() for i in seen}
    return MatchReport(package_id=package_id, results=ordered, evidence={i: kb.items[i] for i in sorted(ids)
                                                                          if i in kb.items}, shown=shown,
                       counts=dict(Counter(m.status for m in ordered)), methods=dict(Counter(m.method for m in ordered)),
                       judge_calls=calls, judge_failed=failed, gated=gated,
                       search_failed=len(search_failures),
                       notes=list(kb.notes) + ([f"evidence search failed for {len(search_failures)} requirement(s); "
                                                f"each is needs_engineer with its reason"] if search_failures else []))


def judge_client_for(settings: Settings, log_path: Path | None, budget: RunBudget | None = None) -> LLMClient:
    """A client like the extraction one, with the judge's reasoning effort, deployment and prices when set."""
    effort = settings.azure_openai_judge_reasoning_effort or settings.azure_openai_reasoning_effort
    update: dict[str, object] = {"azure_openai_reasoning_effort": effort,
                                 "azure_openai_max_completion_tokens": settings.azure_openai_judge_max_completion_tokens}
    if settings.azure_openai_judge_deployment.strip():
        update["azure_openai_chat_deployment"] = settings.azure_openai_judge_deployment.strip()
    if settings.llm_judge_price_input_per_mtok is not None:
        update["llm_price_input_per_mtok"] = settings.llm_judge_price_input_per_mtok
    if settings.llm_judge_price_output_per_mtok is not None:
        update["llm_price_output_per_mtok"] = settings.llm_judge_price_output_per_mtok
    return get_client(settings.model_copy(update=update), log_path=log_path, budget=budget)


def match_package(package_id: str, extract: ExtractResult, decisions: list[SectionDecision], settings: Settings,
                  client: LLMClient, judge_client: LLMClient, knowledge: KnowledgeBase | None = None,
                  contexts: dict[str, str] | None = None) -> MatchReport:
    reqs = extract.requirements
    if not reqs:
        return MatchReport(package_id=package_id)
    if len(reqs) > settings.match_max_requirements:
        return MatchReport(package_id=package_id, skipped=True, notes=[
            f"{len(reqs)} requirements is more than MATCH_MAX_REQUIREMENTS={settings.match_max_requirements}, so "
            f"matching was skipped. Raise it to match them (about "
            f"${COST_PER_1000 * settings.judge_votes:.2f} per 1,000 requirements)."])
    try:
        kb = knowledge or load_knowledge(settings, client)
        return run_match(package_id, reqs, {d.section_id: d for d in decisions}, kb, client, judge_client,
                         settings.confidence_threshold, votes=settings.judge_votes, contexts=contexts,
                         unanimous_comply=settings.judge_comply_unanimous)
    except (KnowledgeError, LLMError, SearchError, OSError) as exc:  # keep the Phase 1 outputs of the run
        logger.error("matching failed: %s", exc)
        return MatchReport(package_id=package_id, skipped=True, failed=True,
                           notes=[f"matching failed: {type(exc).__name__}: {exc}"])
