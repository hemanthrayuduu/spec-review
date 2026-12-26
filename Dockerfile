# syntax=docker/dockerfile:1.7-labs
# Three images from one file:
#   docker compose up --build              the API and the review app on this machine: the last stage, built by default
#   docker build --target engine .         the public engine: reads strangers' PDFs and pays for the model calls
#   docker build --target gateway .        the public gateway: the only part the internet reaches
# The two public ones carry no brochures, no cached replies, no Streamlit and no tool to fetch more programs with, and
# the user they run as cannot change their code. scripts/build_image.py follows the same lines without Docker, and that is
# how scripts/deploy_public.py makes them; an instruction it does not know stops it.

FROM python:3.11-slim AS base
RUN useradd --create-home --uid 1000 app && mkdir /app
ENV PYTHONUNBUFFERED=1
WORKDIR /app

FROM base AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /uvx /usr/local/bin/
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1
COPY pyproject.toml uv.lock .python-version ./

FROM build AS gateway-packages
RUN uv sync --locked --only-group gateway

FROM build AS engine-packages
RUN uv sync --locked --no-default-groups --no-install-project

FROM base AS gateway
COPY --from=gateway-packages /app/.venv .venv
COPY spec_review/__init__.py spec_review/runs.py spec_review/
COPY spec_review/public/__init__.py spec_review/public/gateway.py spec_review/public/http.py \
     spec_review/public/limits.py spec_review/public/status.py spec_review/public/visitors.py spec_review/public/
RUN python -m compileall -q spec_review
ENV PATH="/app/.venv/bin:$PATH"
USER app
EXPOSE 8080
CMD ["uvicorn", "spec_review.public.gateway:app", "--factory", "--host", "0.0.0.0", "--port", "8080", \
     "--no-access-log", "--no-server-header"]

FROM base AS engine
COPY --from=engine-packages /app/.venv .venv
COPY spec_review spec_review
COPY data/packs/larkmere data/packs/larkmere
RUN python -m compileall -q spec_review
ENV PATH="/app/.venv/bin:$PATH" KNOWLEDGE_DIR=/app/data/packs/larkmere
USER app
EXPOSE 8000
CMD ["uvicorn", "spec_review.public.engine:app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

# The whole product. It carries the Lakeview sample, the knowledge documents and the reply caches, so the Lakeview
# sample replays at $0 with Azure settings. Those include public product brochures: keep any pushed image private.
FROM build AS full
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/* \
    && chown -R app:app /app
USER app
RUN uv sync --locked --no-dev --no-install-project
# Large and rarely changing (cached replies, the Lakeview sample, brochure pages) in layers of their own,
# so a code change pushes a small layer. The glob makes .cache optional: a fresh clone has none.
COPY --chown=app:app .cach[e] .cache/
COPY --chown=app:app data data
COPY --chown=app:app --exclude=.cache --exclude=data . .
RUN uv sync --locked --no-dev && mkdir -p runs data/uploads
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000 8501
CMD ["specreview", "serve", "--host", "0.0.0.0", "--port", "8000"]
