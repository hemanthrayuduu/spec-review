"""The match stage: rules first, then evidence and the judge, then the gate (design 7.4)."""

import json
from typing import Any

from llm_fakes import ScriptedProvider
from spec_review.config import Settings
from spec_review.knowledge.corpus import build_corpus
from spec_review.knowledge.index import KeywordIndex, KnowledgeBase, MemoryIndex
from spec_review.llm.client import LLMClient, RunBudget
from spec_review.llm.mock import FakeEmbedder
from spec_review.match.gate import apply_gate
from spec_review.match.stage import match_package, product_lines_for, run_match, section_id_of
from spec_review.models import ExtractResult, MatchResult, Requirement, SectionDecision
from test_match_rules import cap, req


def llm_result(status: str, confidence: float) -> MatchResult:
    return MatchResult(req_id="r", status=status, method="llm", reason="judged", confidence=confidence,  # type: ignore[arg-type]
                       evidence_ids=["cap:A"])


def rule_result(status: str) -> MatchResult:
    return MatchResult(req_id="r", status=status, method="rule", reason="ruled", confidence=1.0,  # type: ignore[arg-type]
                       evidence_ids=["cap:A"])


def in_section(section_id: str, **kw: Any) -> Requirement:
    return req("<=", "6", "mm", "screen opening").model_copy(update={"req_id": f"{section_id}:g1:r1", **kw})


def kb_with(caps: list[Any]) -> tuple[KnowledgeBase, LLMClient]:
    items = build_corpus(caps, [], [])
    embed_client = LLMClient(ScriptedProvider([]), embedder=FakeEmbedder())
    kb = KnowledgeBase(items={e.evidence_id: e for e in items}, capabilities=caps, keyword=KeywordIndex(items),
                       vectors=MemoryIndex([e.evidence_id for e in items], embed_client.embed([e.text for e in items])),
                       notes=["a note"])
    return kb, embed_client


def decision(section_id: str, lines: list[str]) -> SectionDecision:
    return SectionDecision(section_id=section_id, number="46 21 00", title="Band screens", keep=True,
                           product_lines=lines, reasons=["prefix"], method="rule")


def test_gate_lowers_only_judge_results_under_the_threshold() -> None:
    rs, n = apply_gate([llm_result("comply", 0.5), llm_result("comply", 0.7), rule_result("deviation"),
                        llm_result("needs_engineer", 0.1)], 0.6)
    assert [(r.status, r.gated_from) for r in rs] == [("needs_engineer", "comply"), ("comply", None),
                                                      ("deviation", None), ("needs_engineer", None)] and n == 1
    assert rs[0].reason.startswith("Confidence 0.50 is below 0.6.")


def test_section_id_of_handles_split_groups() -> None:
    assert section_id_of("specs#8:g3b:r2") == "specs#8" and section_id_of("rfp#1:g12:r10-2") == "rfp#1"


def test_requirement_without_a_decision_routes_to_general() -> None:  # Review Focus 5
    assert product_lines_for(in_section("permit#1"), {}) == ["general"]
    assert product_lines_for(in_section("rfp#1"), {"rfp#1": decision("rfp#1", [])}) == ["general"]
    assert product_lines_for(in_section("specs#4"), {"specs#4": decision("specs#4", ["screens"])}) == ["screens"]


def test_rule_decided_requirement_makes_no_judge_call() -> None:
    kb, embed_client = kb_with([cap("screens", "opening", 2, 6, "mm", terms=["opening"])])
    judge = ScriptedProvider([])
    rep = run_match("p", [in_section("specs#4", value="1")], {"specs#4": decision("specs#4", ["screens"])}, kb,
                    embed_client, LLMClient(judge), 0.6)
    assert judge.calls == 0 and rep.judge_calls == 0 and rep.results[0].method == "rule"
    assert rep.results[0].status == "deviation" and "cap:SCR-T1" in rep.evidence


def test_every_result_has_method_reason_and_confidence() -> None:  # spec Phase 2 criterion 1
    kb, embed_client = kb_with([cap("screens", "opening", 2, 6, "mm", terms=["opening"], cid="A"),
                                cap("screens", "wash water", 20, 30, "gpm", terms=[], cid="B")])
    reqs = [in_section("specs#4", value="1"),
            in_section("specs#4", req_id="specs#4:g2:r1", parameter="wash water", unit="gpm", value="40",
                       operator=">=", source_text="Each booster pump shall deliver not less than 40 gpm.")]
    good = json.dumps({"status": "comply", "reason": "B covers it.", "evidence_ids": ["cap:B"], "confidence": 0.8})
    rep = run_match("p", reqs, {"specs#4": decision("specs#4", ["screens"])}, kb, embed_client,
                    LLMClient(ScriptedProvider([good])), 0.6)
    assert [r.req_id for r in rep.results] == [r.req_id for r in reqs]
    assert all(r.method and r.reason and 0 <= r.confidence <= 1 for r in rep.results)
    assert rep.counts == {"deviation": 1, "comply": 1} and rep.methods == {"rule": 1, "llm": 1}
    assert rep.judge_calls == 1 and rep.notes == ["a note"] and set(rep.evidence) >= {"cap:A", "cap:B"}


def test_large_package_skips_matching_with_a_note() -> None:
    reqs = [in_section("specs#4"), in_section("specs#4", req_id="specs#4:g1:r2")]
    rep = match_package("p", ExtractResult(package_id="p", requirements=reqs), [],
                        Settings(_env_file=None, match_max_requirements=1),  # type: ignore[call-arg]
                        LLMClient(ScriptedProvider([])), LLMClient(ScriptedProvider([])))
    assert rep.skipped and rep.results == [] and "MATCH_MAX_REQUIREMENTS" in rep.notes[0]


def test_a_match_failure_is_a_note_not_a_crash() -> None:  # final review: Phase 1 outputs must survive
    from spec_review.llm.client import LLMProviderError

    class DownEmbedder:
        name, model_id = "down", "down"

        def embed(self, texts: list[str]) -> Any:
            raise LLMProviderError("embed", "service unavailable")
    reqs = [in_section("specs#4")]
    rep = match_package("p", ExtractResult(package_id="p", requirements=reqs), [], Settings(_env_file=None),  # type: ignore[call-arg]
                        LLMClient(ScriptedProvider([]), embedder=DownEmbedder()), LLMClient(ScriptedProvider([])))
    assert rep.skipped and rep.results == [] and rep.notes[0].startswith("matching failed:")


def test_the_evidence_the_judge_saw_is_saved() -> None:  # final review: explain wrong items from the run files
    kb, embed_client = kb_with([cap("screens", "opening", 2, 6, "mm", terms=["opening"], cid="A"),
                                cap("screens", "wash water", 20, 30, "gpm", terms=[], cid="B")])
    judged = in_section("specs#4", req_id="specs#4:g2:r1", parameter="wash water", unit="gpm", value="40",
                        operator=">=", source_text="Each booster pump shall deliver not less than 40 gpm.")
    reply = json.dumps({"status": "needs_engineer", "reason": "unsure", "evidence_ids": [], "confidence": 0.5})
    rep = run_match("p", [in_section("specs#4", value="1"), judged], {"specs#4": decision("specs#4", ["screens"])},
                    kb, embed_client, LLMClient(ScriptedProvider([reply])), 0.6)
    assert set(rep.shown) == {judged.req_id} and sorted(rep.shown[judged.req_id]) == ["cap:A", "cap:B"]
    assert all(i in rep.evidence for ids in rep.shown.values() for i in ids)


class _FlakyEmbedder(FakeEmbedder):
    """Fails a batch holding 'BOOM' text, like one bad query or one hiccup on the share."""

    def embed(self, texts: list[str]) -> Any:
        if any("BOOM" in t for t in texts):
            raise OSError("share hiccup")
        return super().embed(texts)


def _flaky_setup() -> tuple[KnowledgeBase, LLMClient, list[Requirement]]:
    kb, _ = kb_with([cap("screens", "opening", 2, 6, "mm", terms=["opening"], cid="A")])
    reqs = [in_section("specs#4", req_id="specs#4:g1:r1", parameter=None, value=None, source_text="Screens shall be fine."),
            in_section("specs#4", req_id="specs#4:g1:r2", parameter=None, value=None,
                       source_text="BOOM Screens shall be strong.")]
    return kb, LLMClient(ScriptedProvider([]), embedder=_FlakyEmbedder()), reqs


def test_one_failed_query_fails_one_requirement_not_the_package() -> None:  # review 2026-12-02 item 12
    kb, embed_client, reqs = _flaky_setup()
    ok = json.dumps({"status": "comply", "reason": "A covers it.", "evidence_ids": ["cap:A"], "confidence": 0.9})
    rep = run_match("p", reqs, {"specs#4": decision("specs#4", ["screens"])}, kb, embed_client,
                    LLMClient(ScriptedProvider([ok])), 0.6)
    assert not rep.skipped and not rep.failed
    by_id = {r.req_id: r for r in rep.results}
    assert by_id[reqs[0].req_id].status == "comply"
    bad = by_id[reqs[1].req_id]
    assert bad.status == "needs_engineer" and "evidence search failed" in bad.reason and bad.evidence_ids == []
    assert rep.search_failed == 1 and any("evidence search failed" in n for n in rep.notes)


def test_a_knowledge_failure_is_failed_and_a_size_guard_is_only_skipped() -> None:  # review item 12
    from spec_review.llm.client import LLMProviderError

    class DownEmbedder:
        name, model_id = "down", "down"

        def embed(self, texts: list[str]) -> Any:
            raise LLMProviderError("embed", "service unavailable")
    extract = ExtractResult(package_id="p", requirements=[in_section("specs#4")])
    failed = match_package("p", extract, [], Settings(_env_file=None),  # type: ignore[call-arg]
                           LLMClient(ScriptedProvider([]), embedder=DownEmbedder()), LLMClient(ScriptedProvider([])))
    assert failed.skipped and failed.failed
    guard = match_package("p", extract, [], Settings(_env_file=None, match_max_requirements=0),  # type: ignore[call-arg]
                          LLMClient(ScriptedProvider([])), LLMClient(ScriptedProvider([])))
    assert guard.skipped and not guard.failed


def test_an_outage_stops_retrying_after_a_few_failures() -> None:
    """Each failure has already waited through the client's retries, so a big package must not pay that per item."""
    from spec_review.llm.client import LLMProviderError
    from spec_review.match.evidence import OUTAGE_AFTER, find_evidence

    class DownEmbedder:
        name, model_id = "down", "down"
        calls = 0

        def embed(self, texts: list[str]) -> Any:
            DownEmbedder.calls += 1
            raise LLMProviderError("embed", "service unavailable")

    kb, _, reqs = _flaky_setup()
    many = [reqs[0].model_copy(update={"req_id": f"q{i}"}) for i in range(40)]
    failures: dict[str, str] = {}
    out = find_evidence(many, kb, LLMClient(ScriptedProvider([]), embedder=DownEmbedder()), failures=failures)
    assert out == {} and set(failures) == {r.req_id for r in many}  # every one is still reported
    assert DownEmbedder.calls == 1 + OUTAGE_AFTER


def test_a_search_outage_stops_retrying_after_a_few_failures() -> None:
    from dataclasses import replace

    from spec_review.knowledge.azure_search import SearchError
    from spec_review.match.evidence import OUTAGE_AFTER, find_evidence

    class DownIndex:
        calls = 0

        def search(self, vector: list[float], k: int) -> list[tuple[str, float]]:
            DownIndex.calls += 1
            raise SearchError("HTTP 503")

    kb, embed_client, reqs = _flaky_setup()
    many = [reqs[0].model_copy(update={"req_id": f"q{i}"}) for i in range(40)]
    failures: dict[str, str] = {}
    out = find_evidence(many, replace(kb, vectors=DownIndex()), embed_client, failures=failures)
    assert out == {} and set(failures) == {r.req_id for r in many}
    assert DownIndex.calls == OUTAGE_AFTER


def judged_in_order(parts: dict[str, str | None], limit: float = 0.0) -> tuple[list[str], list[str]]:
    """The section of each requirement in the order the judge saw them, and the reasons in the report's order."""
    kb, embed_client = kb_with([cap("screens", "wash water", 20, 30, "gpm", terms=[], cid="B")])
    reqs = [in_section(sid, parameter="cost", value=None, unit=None, operator=None, source_text=f"Term of {sid} shall apply.")
            for sid in parts]
    decided = {sid: decision(sid, []).model_copy(update={"part": part}) for sid, part in parts.items()}
    good = json.dumps({"status": "needs_engineer", "reason": "judged", "evidence_ids": [], "confidence": 0.9})
    judge = ScriptedProvider([good] * len(reqs))
    client = LLMClient(judge, price_input_per_mtok=1000.0, budget=RunBudget(limit) if limit else None)
    rep = run_match("p", reqs, decided, kb, embed_client, client, 0.6)
    assert [r.req_id for r in rep.results] == [r.req_id for r in reqs]  # the report keeps the order of the book
    seen = [next(sid for sid in parts if f"Term of {sid} shall" in p) for p in judge.prompts]
    return seen, [r.reason for r in rep.results]


def test_our_equipment_is_judged_first_and_contract_terms_last() -> None:
    """2026-12-31: a review that reached its limit had judged the contract terms and not the equipment."""
    parts: dict[str, str | None] = {"rfp#1": "Bid and contract", "specs#1": "Project rules", "specs#2": "Other sections",
                                    "specs#3": "Our equipment"}
    assert judged_in_order(parts)[0] == ["specs#3", "specs#2", "specs#1", "rfp#1"]
    seen, reasons = judged_in_order(parts, limit=0.001)
    assert seen == ["specs#3"] and reasons[3] == "judged" and all("limit" in r for r in reasons[:3])


def test_without_parts_the_judging_follows_the_book() -> None:
    assert judged_in_order({"rfp#1": None, "specs#3": None, "specs#2": None})[0] == ["rfp#1", "specs#3", "specs#2"]
