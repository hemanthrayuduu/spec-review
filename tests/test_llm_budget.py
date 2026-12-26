"""What one run may spend on model calls (open upload, 2026-12-25).

Anyone can upload, and page count does not bound cost: past runs had 2 to 14 requirements a page, and a crafted page can
hold thousands. So the client stops paying at the run's limit, and every billed call counts, answered or not.
"""

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel

from llm_fakes import EchoProvider
from pdf_fixtures import make_pdf
from spec_review.config import Settings
from spec_review.llm.client import LLMBudgetError, LLMClient, LLMProviderError, LLMResponseError, ProviderResponse, RunBudget
from spec_review.llm.mock import MockProvider
from spec_review.pipeline import run_package
from spec_review.runs import RunWriter
from test_llm_azure import completion, fake_azure


class Answer(BaseModel):
    answer: str


class Priced:
    """Every reply is 1,000 tokens, so at $10 per million each call costs one cent."""

    name = model_id = "priced"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, prompt_id: str, prompt: str, json_schema: dict[str, Any]) -> ProviderResponse:
        self.calls += 1
        return ProviderResponse(text=json.dumps({"answer": prompt}), input_tokens=0, output_tokens=1000, model="priced")


def _client(provider: Any, budget: RunBudget | None, **kw: Any) -> LLMClient:
    return LLMClient(provider, price_output_per_mtok=10.0, budget=budget, **kw)


def test_the_client_stops_paying_at_the_limit() -> None:
    provider = Priced()
    client = _client(provider, RunBudget(0.03))
    for n in range(3):
        client.complete("x", f"p{n}", Answer)
    with pytest.raises(LLMBudgetError, match=r"\$0\.03 limit"):
        client.complete("x", "p3", Answer)
    assert provider.calls == 3


def test_an_answer_already_paid_for_still_comes(tmp_path: Path) -> None:
    provider = Priced()
    _client(provider, None, cache_dir=tmp_path).complete("x", "old", Answer)
    spent = RunBudget(0.01)
    client = _client(provider, spent, cache_dir=tmp_path)
    client.complete("x", "new", Answer)  # the cent is gone now
    assert client.complete("x", "old", Answer).answer == "old" and provider.calls == 2
    assert spent.spent_usd == pytest.approx(0.01)  # a cached reply costs nothing


def test_two_clients_can_share_one_limit() -> None:
    """Extraction and the judge use different models, so they are two clients of one run."""
    budget = RunBudget(0.02)
    extract, judge = _client(Priced(), budget), _client(Priced(), budget)
    extract.complete("x", "a", Answer)
    judge.complete("x", "b", Answer)
    for client in (extract, judge):
        with pytest.raises(LLMBudgetError):
            client.complete("x", "c", Answer)


def test_calls_already_under_way_are_all_that_can_pass_the_limit() -> None:
    provider = Priced()
    replies = _client(provider, RunBudget(0.10), max_concurrency=4).complete_many("x", [f"p{n}" for n in range(200)], Answer)
    assert 10 <= provider.calls <= 13  # ten cents, and at most three more calls that had started
    assert sum(isinstance(r, LLMBudgetError) for r in replies) == 200 - provider.calls


def test_a_client_without_a_budget_has_no_limit() -> None:
    provider = Priced()
    client = _client(provider, None)
    for n in range(20):
        client.complete("x", str(n), Answer)
    assert provider.calls == 20


# A call that failed can still be on the bill

@pytest.mark.parametrize("reply", [completion(None, refusal="I can't help with that"), completion(None, finish="length")])
def test_a_refused_or_empty_reply_is_logged_at_what_it_cost(reply: dict[str, Any]) -> None:
    """A model that spends its whole allowance thinking sends an empty reply, and Azure bills every token of it."""
    budget = RunBudget(1.0)
    client = LLMClient(fake_azure(lambda req: httpx2.Response(200, json=reply)), price_input_per_mtok=1000.0,
                       price_output_per_mtok=10_000.0, budget=budget)
    with pytest.raises(LLMResponseError):
        client.complete("x", "p", Answer)
    [call] = client.calls
    assert (call.ok, call.input_tokens, call.output_tokens) == (False, 11, 7)
    assert call.cost_usd == pytest.approx(0.081) and budget.spent_usd == pytest.approx(0.081)


def test_a_timed_out_call_counts_at_its_ceiling() -> None:
    """Azure may finish and bill a reply nobody waited for, so a document that makes every call time out can't run free."""
    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("too slow", request=request)

    provider = fake_azure(slow)
    provider._client = provider._client.with_options(max_retries=1)  # two tries, and no long waits in a test
    client = LLMClient(provider, price_output_per_mtok=10.0)
    with pytest.raises(LLMProviderError):
        client.complete("x", "p", Answer)
    [call] = client.calls
    assert call.output_tokens == 2 * 16_000 and call.cost_usd == pytest.approx(0.32)


def test_a_call_that_never_reached_the_model_costs_nothing() -> None:
    provider = fake_azure(lambda req: httpx2.Response(400, json={"error": {"message": "bad request"}}))
    client = LLMClient(provider, price_output_per_mtok=10.0)
    with pytest.raises(LLMProviderError):
        client.complete("x", "p", Answer)
    assert client.calls[0].cost_usd == 0.0


# The whole run

class EchoAndJudge(EchoProvider):
    """Extracts every candidate and finds every requirement compliant, at one cent a call."""

    name = model_id = "mock"

    def __init__(self, fixtures_dir: Path) -> None:
        self.mock = MockProvider(fixtures_dir)

    def complete(self, prompt_id: str, prompt: str, json_schema: dict[str, Any]) -> ProviderResponse:
        if prompt_id.startswith("extract"):
            reply = super().complete(prompt_id, prompt, json_schema)
        elif prompt_id.startswith("judge"):
            text = json.dumps({"status": "not_applicable", "reason": "Judged.", "evidence_ids": [], "confidence": 0.9})
            reply = ProviderResponse(text=text, input_tokens=0, output_tokens=0, model="mock")
        else:
            return self.mock.complete(prompt_id, prompt, json_schema)
        return reply.model_copy(update={"input_tokens": 0, "output_tokens": 1000})


def test_a_run_at_its_limit_finishes_and_hands_the_rest_to_an_engineer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("spec_review.llm.mock.MockProvider", EchoAndJudge)
    package = tmp_path / "bid"
    lines = "".join(f"<p>{c}. The membrane tank shall have item {c} fitted by the supplier.</p>" for c in "ABCDEF")
    make_pdf(package / "specs.pdf", [f"<p>SECTION 46 61 00</p><p>MEMBRANES</p><p>PART 2 - PRODUCTS</p><p>2.01 TANKS</p>{lines}"])
    settings = Settings(_env_file=None, llm_price_output_per_mtok=10.0, llm_max_concurrency=1, llm_run_limit_usd=0.03)  # type: ignore[call-arg]
    out = run_package(package, RunWriter("r1", root=tmp_path / "runs"), settings, cache_dir=None)
    extracts = sum(c.prompt_id.startswith("extract") for c in out.llm_calls)
    judged = [r for r in out.match.results if r.reason.startswith("Judged")]
    unsent = [r for r in out.match.results if "limit" in r.reason]
    assert extracts >= 1 and len(judged) == 3 - extracts  # three cents in all, shared by both steps
    assert unsent and len(judged) + len(unsent) == len(out.extract.requirements) == 6
    assert all(r.status == "needs_engineer" for r in unsent) and out.match.judge_failed == len(unsent)
    assert sum(c.cost_usd for c in out.llm_calls) == pytest.approx(0.03)
    assert (tmp_path / "runs/r1/requirements.xlsx").is_file()
