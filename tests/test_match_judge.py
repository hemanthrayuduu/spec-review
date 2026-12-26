"""The judge and the evidence rules enforced in code (spec 8.13, design 7.3, 7.4)."""

import json
from pathlib import Path

from llm_fakes import ScriptedProvider
from spec_review.llm.client import LLMClient
from spec_review.match.judge import (
    JudgeReply,
    enforce,
    judge_requirements,
    render_judge_prompt,
    settles,
    settles_comply,
)
from spec_review.models import Evidence
from test_match_rules import req

ROOT = Path(__file__).parents[1]


def ev(eid: str, source: str = "capability", basis: str | None = "guaranteed", origin: str = "public") -> Evidence:
    return Evidence(evidence_id=eid, source=source, ref="src", page=2, text=f"text of {eid}", score=0.5,  # type: ignore[arg-type]
                    origin=origin, basis=basis, product_line="membranes")  # type: ignore[arg-type]


def reply(status: str, ids: list[str], confidence: float = 0.9, reason: str = "because") -> JudgeReply:
    return JudgeReply(status=status, reason=reason, evidence_ids=ids, confidence=confidence)  # type: ignore[arg-type]


def test_judge_v1_prompt_is_still_appendix_b_verbatim() -> None:  # prompt files are never edited
    spec = (ROOT / "docs/PROJECT_SPEC.md").read_text()
    block = spec.split("## Appendix B", 1)[1].split("```", 2)[1]
    assert (ROOT / "spec_review/match/prompts/judge_v1.md").read_text().strip() == block.strip()


def test_unknown_and_repeated_ids_are_dropped() -> None:
    r = enforce("r1", reply("comply", ["cap:A", "cap:A", "cap:ZZ"]), [ev("cap:A")])
    assert r.status == "comply" and r.evidence_ids == ["cap:A"] and r.method == "llm" and r.gated_from is None


def test_comply_without_evidence_becomes_needs_engineer() -> None:  # spec 8.13
    r = enforce("r1", reply("comply", []), [ev("cap:A")])
    assert (r.status, r.gated_from) == ("needs_engineer", "comply") and "No supporting evidence" in r.reason


def test_deviation_on_a_claim_alone_becomes_needs_engineer() -> None:  # the phosphorus trap, by design
    r = enforce("r1", reply("deviation", ["cap:P"]), [ev("cap:P", basis="claim")])
    assert (r.status, r.gated_from) == ("needs_engineer", "deviation") and "claims" in r.reason


def test_past_exception_or_brochure_alone_settles_nothing() -> None:  # Task 4 ruling
    evidence = [ev("pe:PE-01", source="past_exception", basis=None, origin="synthetic"),
                ev("doc:x:p1:c1", source="product_doc", basis=None)]
    r = enforce("r1", reply("comply_with_clarification", ["pe:PE-01", "doc:x:p1:c1"]), evidence)
    assert r.status == "needs_engineer"


def test_typical_row_settles_a_deviation() -> None:  # 0.1 micron SiC against 0.04 micron or smaller
    assert enforce("r1", reply("deviation", ["cap:M"]), [ev("cap:M", basis="typical")]).status == "deviation"


def test_not_applicable_needs_no_evidence() -> None:
    r = enforce("r1", reply("not_applicable", []), [])
    assert r.status == "not_applicable" and r.evidence_ids == []


def test_confidence_is_clamped() -> None:
    assert enforce("r1", reply("needs_engineer", [], confidence=1.7), []).confidence == 1.0
    assert enforce("r1", reply("needs_engineer", [], confidence=-0.2), []).confidence == 0.0


def test_synthetic_citation_sets_the_tag() -> None:
    assert enforce("r1", reply("comply", ["cap:S"]), [ev("cap:S", origin="synthetic")]).uses_synthetic
    assert not enforce("r1", reply("comply", ["cap:A"]), [ev("cap:A"), ev("cap:S", origin="synthetic")]).uses_synthetic


def test_prompt_lists_the_requirement_and_each_evidence_line() -> None:
    prompt = render_judge_prompt(req("<=", "6", "mm", "screen opening"), ["screens"], [ev("cap:A", basis="typical")])
    assert '"product_lines": [\n    "screens"\n  ]' in prompt and '"operator": "<="' in prompt
    assert "[cap:A] (capability, public, typical; src p.2) text of cap:A" in prompt


def test_settles_only_guaranteed_or_typical_rows() -> None:
    assert settles(ev("a")) and settles(ev("b", basis="typical")) and not settles(ev("c", basis="claim"))
    assert not settles(ev("d", source="past_exception", basis=None)) and not settles(ev("e", source="product_doc", basis=None))


def test_invalid_reply_is_retried_once_then_needs_engineer() -> None:
    r = req("<=", "6", "mm", "screen opening")
    client = LLMClient(ScriptedProvider(["not json", "still not json"]))
    results, calls, failed = judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: []}, client)
    assert (results[0].status, results[0].confidence, calls, failed) == ("needs_engineer", 0.0, 2, 1)
    assert "judge call failed" in results[0].reason


def test_valid_reply_after_a_retry_is_kept() -> None:
    r = req("<=", "6", "mm", "screen opening")
    good = json.dumps({"status": "deviation", "reason": "differs", "evidence_ids": ["cap:A"], "confidence": 0.8})
    client = LLMClient(ScriptedProvider(["not json", good]))
    results, calls, failed = judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: [ev("cap:A")]}, client)
    assert (results[0].status, calls, failed) == ("deviation", 2, 0)


def test_mock_fixture_reply_parses_to_needs_engineer() -> None:
    text = (ROOT / "spec_review/llm/fixtures/judge_v1/default.json").read_text()
    assert JudgeReply.model_validate_json(text).status == "needs_engineer"


def test_judge_v2_defines_every_status_and_keeps_the_placeholders() -> None:
    v2 = (ROOT / "spec_review/match/prompts/judge_v2.md").read_text()
    assert "{requirement_json}" in v2 and "{evidence}" in v2
    for status in ("comply:", "comply_with_clarification:", "deviation:", "needs_engineer:", "not_applicable:"):
        assert status in v2


def test_judge_v3_decides_applicability_first() -> None:
    v3 = (ROOT / "spec_review/match/prompts/judge_v3.md").read_text()
    assert "{requirement_json}" in v3 and "{evidence}" in v3
    assert v3.index("not_applicable") < v3.index("comply_with_clarification")
    for status in ("comply:", "comply_with_clarification:", "deviation:", "needs_engineer:"):
        assert status in v3


def test_prompt_id_points_at_an_existing_prompt_file() -> None:
    from spec_review.match.judge import PROMPT_ID
    assert (ROOT / f"spec_review/match/prompts/{PROMPT_ID}.md").is_file()
    assert (ROOT / f"spec_review/llm/fixtures/{PROMPT_ID}/default.json").is_file()


def test_judge_v4_keeps_v3_and_adds_the_reading_rules() -> None:
    v3 = (ROOT / "spec_review/match/prompts/judge_v3.md").read_text()
    v4 = (ROOT / "spec_review/match/prompts/judge_v4.md").read_text()
    assert v3 != v4 and "caps how hard the product is worked" in v4 and "{requirement_json}" in v4
    assert "caps how hard" not in v3  # v3 is never edited


def test_dropped_ids_are_named_in_the_reason() -> None:  # final review: "dropped and logged", with a reason
    r = enforce("r1", reply("comply", ["cap:A", "cap:ZZ"]), [ev("cap:A")])
    assert r.status == "comply" and "cap:ZZ" in r.reason and r.evidence_ids == ["cap:A"]


def test_a_nutrient_requirement_needs_a_nutrient_row_to_settle() -> None:  # final review: the trap "by design"
    bod = Evidence(evidence_id="cap:MBR-31", source="capability", ref="synthetic_product_data", page=5,
                   text="membranes: permeate BOD5 guarantee: 5 mg/L (guaranteed, synthetic).", score=0.5,
                   origin="synthetic", basis="guaranteed", product_line="membranes")
    r = enforce("r1", reply("deviation", ["cap:MBR-31"]), [bod], nutrient=True)
    assert (r.status, r.gated_from) == ("needs_engineer", "deviation")
    assert enforce("r1", reply("deviation", ["cap:MBR-31"]), [bod]).status == "deviation"


def test_judge_flags_phosphorus_requirements_as_nutrient() -> None:
    bod = ev("cap:MBR-31")
    r = req("<=", "0.1", "mg/L", "effluent total phosphorus",
            text="The membrane system shall produce effluent total phosphorus not exceeding 0.1 mg/L.")
    good = json.dumps({"status": "deviation", "reason": "only BOD is guaranteed", "evidence_ids": ["cap:MBR-31"],
                       "confidence": 0.9})
    results, _, _ = judge_requirements([r], {r.req_id: ["membranes"]}, {r.req_id: [bod]},
                                       LLMClient(ScriptedProvider([good])))
    assert results[0].status == "needs_engineer"


def test_settles_comply_only_on_guaranteed_capability_rows() -> None:  # owner, 2026-11-14
    assert settles_comply(ev("cap:A"))
    assert not settles_comply(ev("cap:A", basis="typical")) and not settles_comply(ev("cap:A", basis="claim"))
    assert not settles_comply(ev("doc:A", source="product_doc", basis=None))


def test_comply_on_a_typical_row_becomes_comply_with_clarification() -> None:
    r = enforce("r1", reply("comply", ["cap:A"], reason="meets it"), [ev("cap:A", basis="typical")])
    assert (r.status, r.gated_from, r.evidence_ids) == ("comply_with_clarification", "comply", ["cap:A"])
    assert r.reason == "Typical value, not a guarantee: text of cap:A (src p.2). Judge said comply: meets it"


def test_comply_on_a_guaranteed_row_stays_comply() -> None:
    r = enforce("r1", reply("comply", ["cap:A", "cap:B"]), [ev("cap:A", basis="typical"), ev("cap:B")])
    assert (r.status, r.gated_from) == ("comply", None)


def test_comply_on_typical_plus_brochure_becomes_clarification() -> None:  # plan Review Focus 1
    r = enforce("r1", reply("comply", ["cap:A", "doc:B"]),
                [ev("cap:A", basis="typical"), ev("doc:B", source="product_doc", basis=None)])
    assert r.status == "comply_with_clarification"


def test_typical_clarification_without_a_page_reads_dash() -> None:  # plan Review Focus 2
    e = ev("cap:A", basis="typical").model_copy(update={"page": None})
    assert "(src p.-)" in enforce("r1", reply("comply", ["cap:A"]), [e]).reason


def test_nutrient_rule_runs_before_the_typical_downgrade() -> None:
    r = enforce("r1", reply("comply", ["cap:A"]), [ev("cap:A", basis="typical")], nutrient=True)
    assert (r.status, r.gated_from) == ("needs_engineer", "comply")


def test_clarification_on_a_typical_row_is_kept() -> None:
    r = enforce("r1", reply("comply_with_clarification", ["cap:A"]), [ev("cap:A", basis="typical")])
    assert (r.status, r.gated_from) == ("comply_with_clarification", None)


def test_judge_v5_states_the_comply_rule_and_is_not_adopted() -> None:
    v4 = (ROOT / "spec_review/match/prompts/judge_v4.md").read_text()
    v5 = (ROOT / "spec_review/match/prompts/judge_v5.md").read_text()
    assert "If the only rows that meet it are typical" in v5 and "a guaranteed row meets the requirement" in v5
    assert "{requirement_json}" in v5 and "{evidence}" in v5
    assert "If the only rows that meet it are typical" not in v4  # v4 is never edited
    from spec_review.match.judge import PROMPT_ID
    # judge_v5 measured worse on Lakeview (2026-11-14: status 0.755, 7 wrong comply calls); the comply rule lives in
    # enforce() instead (plan 1, Task 6 ruling)
    assert PROMPT_ID != "judge_v5"


def test_judge_v9_is_active_and_builds_on_v8() -> None:  # tuning rounds 2 to 9 (docs/scorecards/tuning-2026-11.md)
    from spec_review.match.judge import PROMPT_ID
    v8 = (ROOT / "spec_review/match/prompts/judge_v8.md").read_text()
    v9 = (ROOT / "spec_review/match/prompts/judge_v9.md").read_text()
    assert PROMPT_ID == "judge_v9" and "{requirement_json}" in v9 and "{evidence}" in v9
    assert "Plant design inputs stay not_applicable" in v9 and "Keep deviation for what sizing cannot change" in v9
    assert "compare the durations" in v9 and "Keep deviation for what sizing cannot change" not in v8  # never edited


def _reply(status: str, ids: list[str], confidence: float = 0.9) -> str:
    return json.dumps({"status": status, "reason": f"{status} because", "evidence_ids": ids, "confidence": confidence})


def test_votes_take_the_majority_status() -> None:  # tuning round 3: voting damps run-to-run swings
    r = req("<=", "6", "mm", "screen opening")
    replies = [_reply("comply", ["cap:A"]), _reply("needs_engineer", [], 0.5), _reply("comply", ["cap:A"])]
    results, calls, failed = judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: [ev("cap:A")]},
                                                LLMClient(ScriptedProvider(replies)), votes=3)
    assert (results[0].status, calls, failed) == ("comply", 3, 0)
    assert results[0].reason.endswith("(2 of 3 votes)")


def test_votes_without_a_majority_go_to_the_engineer() -> None:
    r = req("<=", "6", "mm", "screen opening")
    replies = [_reply("comply", ["cap:A"]), _reply("deviation", ["cap:A"]), _reply("needs_engineer", [])]
    results, _, _ = judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: [ev("cap:A")]},
                                       LLMClient(ScriptedProvider(replies)), votes=3)
    assert results[0].status == "needs_engineer" and "votes split" in results[0].reason


def test_each_vote_uses_its_own_prompt_id() -> None:  # so the reply cache samples again instead of repeating vote 1
    from spec_review.match.judge import PROMPT_ID

    class Recorder(ScriptedProvider):
        ids: list[str] = []

        def complete(self, prompt_id, prompt, json_schema):  # type: ignore[no-untyped-def]
            self.ids.append(prompt_id)
            return super().complete(prompt_id, prompt, json_schema)

    r = req("<=", "6", "mm", "screen opening")
    provider = Recorder([_reply("comply", ["cap:A"])] * 3)
    judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: [ev("cap:A")]}, LLMClient(provider), votes=3)
    assert provider.ids == [PROMPT_ID, f"{PROMPT_ID}#v2", f"{PROMPT_ID}#v3"]


def test_mock_answers_a_vote_prompt_id_from_the_base_fixture() -> None:
    from spec_review.llm.mock import MockProvider
    from spec_review.match.judge import PROMPT_ID
    text = MockProvider(ROOT / "spec_review/llm/fixtures").complete(f"{PROMPT_ID}#v2", "anything", {}).text
    assert json.loads(text)["status"] == "needs_engineer"


def test_judge_prompt_carries_the_requirements_context() -> None:  # tuning round 3
    r = req("<=", "6", "mm", "screen opening")
    prompt = render_judge_prompt(r, ["screens"], [ev("cap:A")], context="3.08 MANUFACTURER'S FIELD SERVICES")
    assert '"context": "3.08 MANUFACTURER\'S FIELD SERVICES"' in prompt


def test_comply_needs_every_vote_when_votes_are_on() -> None:  # owner option 4: protect the wrong-comply anti-goal
    r = req("<=", "6", "mm", "screen opening")
    replies = [_reply("comply", ["cap:A"]), _reply("comply", ["cap:A"]), _reply("needs_engineer", [])]
    results, _, _ = judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: [ev("cap:A")]},
                                       LLMClient(ScriptedProvider(replies)), votes=3, unanimous_comply=True)
    assert results[0].status == "needs_engineer" and "2 of 3" in results[0].reason


def test_unanimous_comply_stays_comply() -> None:
    r = req("<=", "6", "mm", "screen opening")
    results, _, _ = judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: [ev("cap:A")]},
                                       LLMClient(ScriptedProvider([_reply("comply", ["cap:A"])] * 3)), votes=3,
                                       unanimous_comply=True)
    assert results[0].status == "comply" and results[0].reason.endswith("(3 of 3 votes)")


def test_other_statuses_keep_the_plain_majority_under_unanimous_comply() -> None:
    r = req("<=", "6", "mm", "screen opening")
    replies = [_reply("deviation", ["cap:A"]), _reply("comply", ["cap:A"]), _reply("deviation", ["cap:A"])]
    results, _, _ = judge_requirements([r], {r.req_id: ["screens"]}, {r.req_id: [ev("cap:A")]},
                                       LLMClient(ScriptedProvider(replies)), votes=3, unanimous_comply=True)
    assert results[0].status == "deviation"
