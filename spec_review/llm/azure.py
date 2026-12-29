"""Azure OpenAI chat provider on the v1 endpoint, with strict structured outputs (design 7.4)."""

import re
from time import monotonic
from typing import Any

import httpx2
import openai

from spec_review.config import Settings
from spec_review.llm.client import (
    EmbedResponse,
    LLMConfigError,
    LLMProviderError,
    LLMResponseError,
    ProviderResponse,
    strict_schema,
)

RATE_LIMIT_HEADERS = ("x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens")
CHAT_TIMEOUT = 300.0  # seconds: a reply at the token cap takes a few minutes, and one nobody waited for is still billed


def schema_name(prompt_id: str) -> str:
    """Azure allows only letters, digits, "_" and "-" in a json_schema name; a judge vote id ("judge_v8#v2") is not."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", prompt_id)


class AzureOpenAIProvider:
    name = "azure"

    def __init__(self, settings: Settings, *, http_client: httpx2.Client | None = None) -> None:
        # Azure counts the whole cap against the per-minute token limit before any reply exists (2026-11-15)
        self.max_completion_tokens = settings.azure_openai_max_completion_tokens
        key = settings.azure_openai_key.get_secret_value()
        missing = [env for env, value in (("AZURE_OPENAI_ENDPOINT", settings.azure_openai_endpoint),
                                          ("AZURE_OPENAI_KEY", key),
                                          ("AZURE_OPENAI_CHAT_DEPLOYMENT", settings.azure_openai_chat_deployment))
                   if not value.strip()]
        if missing:
            raise LLMConfigError(missing)
        self.deployment = settings.azure_openai_chat_deployment
        self.reasoning_effort = settings.azure_openai_reasoning_effort
        self.model_id = f"{self.deployment}|{self.reasoning_effort or '-'}"
        self.last_rate_limit: dict[str, str] = {}
        # The SDK retries 429 and 5xx itself, honoring Retry-After.
        self._client = openai.OpenAI(base_url=f"{settings.azure_openai_endpoint.rstrip('/')}/openai/v1/",
                                     api_key=key, max_retries=6, timeout=CHAT_TIMEOUT, http_client=http_client)

    def complete(self, prompt_id: str, prompt: str, json_schema: dict[str, Any]) -> ProviderResponse:
        extra: dict[str, Any] = {"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}
        started = monotonic()
        try:
            raw = self._client.chat.completions.with_raw_response.create(
                model=self.deployment,
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_schema",
                                 "json_schema": {"name": schema_name(prompt_id), "schema": strict_schema(json_schema),
                                                 "strict": True}},
                max_completion_tokens=self.max_completion_tokens,
                **extra,
            )
        except openai.APITimeoutError as exc:  # each try may be finished and billed, so each counts at the most it can cost
            tries = self._client.max_retries + 1
            raise LLMProviderError(prompt_id, f"{type(exc).__name__}: {exc}",
                                   billed=(tries * len(prompt) // 4, tries * self.max_completion_tokens)) from exc
        self.last_rate_limit = {h: raw.headers[h] for h in RATE_LIMIT_HEADERS if h in raw.headers}
        resp = raw.parse()
        choice = resp.choices[0]
        # A try that timed out before this answer may be finished and billed too, so it counts at the most it can cost.
        late = min(raw.retries_taken, int((monotonic() - started) // CHAT_TIMEOUT))
        used = (resp.usage.prompt_tokens, resp.usage.completion_tokens) if resp.usage else (0, 0)
        billed = (used[0] + late * len(prompt) // 4, used[1] + late * self.max_completion_tokens)
        if choice.message.refusal:
            raise LLMResponseError(prompt_id, choice.message.refusal, "the model refused", billed=billed)
        if not choice.message.content:
            raise LLMResponseError(prompt_id, "", "empty reply", billed=billed)
        return ProviderResponse(text=choice.message.content, input_tokens=billed[0], output_tokens=billed[1],
                                model=resp.model, finish_reason=choice.finish_reason or "stop")


class AzureEmbedder:
    """Azure OpenAI embeddings on the same v1 endpoint as chat (design 7.7)."""

    name = "azure"

    def __init__(self, settings: Settings, *, http_client: httpx2.Client | None = None) -> None:
        key = settings.azure_openai_key.get_secret_value()
        missing = [env for env, value in (("AZURE_OPENAI_ENDPOINT", settings.azure_openai_endpoint),
                                          ("AZURE_OPENAI_KEY", key),
                                          ("AZURE_OPENAI_EMBED_DEPLOYMENT", settings.azure_openai_embed_deployment))
                   if not value.strip()]
        if missing:
            raise LLMConfigError(missing)
        self.deployment = settings.azure_openai_embed_deployment
        self.model_id = self.deployment
        self._client = openai.OpenAI(base_url=f"{settings.azure_openai_endpoint.rstrip('/')}/openai/v1/",
                                     api_key=key, max_retries=6, timeout=120.0, http_client=http_client)

    def embed(self, texts: list[str]) -> EmbedResponse:
        response = self._client.embeddings.create(model=self.deployment, input=texts)
        data = sorted(response.data, key=lambda d: d.index)
        return EmbedResponse(vectors=[list(d.embedding) for d in data], input_tokens=response.usage.prompt_tokens,
                             model=response.model)
