"""Settings read from the environment and .env (spec section 11)."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_FILE = REPO_ROOT / ".env"  # the repo's .env, whatever the working directory
SOURCES_FILE = REPO_ROOT / "data" / "sources.yaml"
KNOWLEDGE_DIR = REPO_ROOT / "data" / "knowledge"  # the reference knowledge base, which belongs to no company
ENV_FILE: Path | None = DEFAULT_ENV_FILE


class Settings(BaseSettings):
    # Blank values in .env mean "use the default", so .env.example can be copied unchanged.
    model_config = SettingsConfigDict(env_ignore_empty=True, extra="ignore")

    provider_ocr: Literal["local", "azure"] = "local"
    provider_llm: Literal["mock", "azure"] = "mock"
    azure_docintel_endpoint: str = ""
    azure_docintel_key: SecretStr = SecretStr("")
    azure_openai_endpoint: str = ""
    azure_openai_key: SecretStr = SecretStr("")
    azure_openai_chat_deployment: str = ""
    azure_openai_embed_deployment: str = ""
    azure_openai_reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None
    azure_openai_judge_reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None  # None: as above
    azure_openai_judge_deployment: str = ""  # empty: the judge uses the chat deployment
    azure_openai_max_completion_tokens: int = Field(default=16000, ge=256)  # reasoning tokens count too
    # Judge replies run about 200 tokens with low-effort reasoning; Azure counts the cap against its token rate limit
    azure_openai_judge_max_completion_tokens: int = Field(default=4000, ge=256)
    llm_judge_price_input_per_mtok: float | None = Field(default=None, ge=0.0)  # None: the chat prices
    llm_judge_price_output_per_mtok: float | None = Field(default=None, ge=0.0)
    azure_search_endpoint: str = ""
    azure_search_key: SecretStr = SecretStr("")
    azure_search_index: str = "idx-knowledge"
    provider_search: Literal["memory", "azure"] = "memory"
    embed_price_per_mtok: float = Field(default=0.0, ge=0.0)
    knowledge_dir: Path = KNOWLEDGE_DIR  # or a company pack; anchored like .env, so any working directory works
    raw_dir: Path = REPO_ROOT / "data" / "raw"
    golden_dir: Path = REPO_ROOT / "data" / "golden"  # where the labeling helper writes
    match_max_requirements: int = Field(default=1000, ge=0)  # bigger packages skip matching unless this is raised
    runs_dir: Path = REPO_ROOT / "runs"
    review_db: Path = REPO_ROOT / "runs" / "reviews.sqlite"  # review decisions, kept next to the runs they review
    uploads_dir: Path = REPO_ROOT / "data" / "uploads"
    api_url: str = "http://127.0.0.1:8000"  # where the review app finds the API
    # Open uploads (spec_review/public). Everything the public engine writes is under engine_dir, and it deletes there
    # by age: never point it at a folder that holds anything else. engine_key is what only the gateway sends; the
    # engine does not start without one.
    engine_dir: Path = REPO_ROOT / "data" / "engine"
    engine_key: SecretStr = SecretStr("")
    max_upload_mb: int = Field(default=200, ge=1)
    max_package_pages: int = Field(default=1500, ge=1)  # a package with more pages (all PDFs) is refused, not run
    # Spend caps, enforced only when a paid provider (Azure OpenAI or Document Intelligence) is active; 0 turns one off.
    # Owner, 2026-12-24: $10 a day and $20 a month, because the live demo runs on a $100 student credit.
    spend_cap_run_usd: float = Field(default=10.0, ge=0.0)  # a package whose page-based estimate is over this is refused
    spend_cap_daily_usd: float = Field(default=10.0, ge=0.0)  # no new job once today's total would pass this (UTC day)
    spend_cap_monthly_usd: float = Field(default=20.0, ge=0.0)  # nor once this month's total would pass this (UTC month)
    estimated_cost_per_page_usd: float = Field(default=0.05, ge=0.0)  # Avila Beach: $7.67 for 151 pages
    job_timeout_minutes: int = Field(default=180, ge=1)  # a package job still running after this is stopped
    job_in_subprocess: bool = True  # jobs run in a child process, so an out-of-memory kill takes the job, not the API
    confidence_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    judge_votes: int = Field(default=1, ge=1, le=5)  # judge each requirement this many times, keep the majority
    judge_comply_unanimous: bool = False  # opt in: with votes above 1, a comply needs every vote (else needs_engineer)
    llm_price_input_per_mtok: float = Field(default=0.0, ge=0.0)
    llm_price_output_per_mtok: float = Field(default=0.0, ge=0.0)
    llm_max_concurrency: int = Field(default=4, ge=1, le=32)
    # A run stops paying for model calls at this; what was not sent goes to an engineer. 0: no limit. The API sets it
    # for every job, from the spend caps above (spec_review/api/spend.py).
    llm_run_limit_usd: float = Field(default=0.0, ge=0.0)
    llm_cache_dir: Path = Path(".cache/llm")
    ingest_cache_dir: Path = Path(".cache/ingest")
    docintel_cache_dir: Path = Path(".cache/docintel")  # text of scanned pages, so no page is read twice
    # A read-only cache (the image's) copied into the two caches above at `specreview serve` start, when they live
    # elsewhere. Hosted, the caches are on the file share, which outlives deploys and scale to zero.
    cache_seed_dir: Path | None = None
    # Hosted: the API's own address through the environment's ingress (scripts/deploy_azure.py sets it), called every
    # keepalive_seconds while a job runs, so the platform does not scale the API to zero mid-run. Blank means off.
    keepalive_url: str = ""
    keepalive_seconds: float = Field(default=60.0, gt=0.0)
    mock_fixtures_dir: Path = Path(__file__).parent / "llm" / "fixtures"
    tessdata_prefix: Path | None = None  # folder holding eng.traineddata; None means search the usual places


def get_settings() -> Settings:
    """Read settings from the environment and ENV_FILE. Always use this, never Settings()."""
    return Settings(_env_file=ENV_FILE)  # type: ignore[call-arg]
