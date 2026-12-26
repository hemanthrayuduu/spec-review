"""The judge can run on its own deployment and prices (owner option 1, 2026-11-14: a stronger judge model).

Extraction keeps its deployment, so its cached replies stay valid while only the judge's calls change model.
"""

from spec_review.config import Settings
from spec_review.match.stage import judge_client_for


def _azure(**kw: object) -> Settings:
    return Settings(_env_file=None, provider_llm="azure", azure_openai_endpoint="https://x.openai.azure.com/",  # type: ignore[call-arg]
                    azure_openai_key="k", azure_openai_chat_deployment="gpt-5-mini", azure_openai_reasoning_effort="minimal",
                    azure_openai_judge_reasoning_effort="low", llm_price_input_per_mtok=0.25,
                    llm_price_output_per_mtok=2.0, **kw)


def test_judge_uses_its_own_deployment_and_prices_when_set() -> None:
    client = judge_client_for(_azure(azure_openai_judge_deployment="gpt-5.1", llm_judge_price_input_per_mtok=1.25,
                                     llm_judge_price_output_per_mtok=10.0), None)
    assert client.provider.model_id == "gpt-5.1|low"
    assert (client.price_input_per_mtok, client.price_output_per_mtok) == (1.25, 10.0)


def test_judge_keeps_the_chat_deployment_and_prices_by_default() -> None:
    client = judge_client_for(_azure(), None)
    assert client.provider.model_id == "gpt-5-mini|low"
    assert (client.price_input_per_mtok, client.price_output_per_mtok) == (0.25, 2.0)


def test_judge_gets_a_smaller_reply_cap_than_extraction() -> None:  # the cap counts against the token rate limit
    from spec_review.llm.client import get_client
    settings = _azure(azure_openai_judge_deployment="gpt-5.1")
    assert judge_client_for(settings, None).provider.max_completion_tokens == 4000  # type: ignore[attr-defined]
    assert get_client(settings).provider.max_completion_tokens == 16000  # type: ignore[attr-defined]
