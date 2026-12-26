"""Keyword and vector indexes over the knowledge corpus (spec 8.12, design 7.7)."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from rank_bm25 import BM25Plus

from spec_review.config import KNOWLEDGE_DIR, SOURCES_FILE, Settings
from spec_review.knowledge.azure_search import AzureSearchIndex, SearchError, doc_key
from spec_review.knowledge.capabilities import KnowledgeError, load_capabilities, load_past_exceptions
from spec_review.knowledge.company import load_company
from spec_review.knowledge.corpus import build_corpus, load_doc_pages
from spec_review.llm.client import LLMClient, LLMConfigError
from spec_review.models import Capability, Evidence
from spec_review.sources import load_sources


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


class VectorIndex(Protocol):
    def search(self, vector: list[float], k: int) -> list[tuple[str, float]]: ...


class MemoryIndex:
    """Exact cosine search over every vector."""

    def __init__(self, ids: list[str], vectors: list[list[float]]) -> None:
        self.ids = ids
        m = np.asarray(vectors, dtype=float)
        norms = np.linalg.norm(m, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        self.matrix = m / norms

    def search(self, vector: list[float], k: int) -> list[tuple[str, float]]:
        q = np.asarray(vector, dtype=float)
        scores = self.matrix @ (q / (np.linalg.norm(q) or 1.0))
        order = np.argsort(-scores, kind="stable")[:k]
        return [(self.ids[i], float(scores[i])) for i in order]


class KeywordIndex:
    """BM25+ over the item texts (its idf stays positive, unlike Okapi's for a word in half the items).
    Items that share no word with the query are left out."""

    def __init__(self, items: list[Evidence]) -> None:
        self.ids = [e.evidence_id for e in items]
        docs = [tokens(e.text) or ["_"] for e in items]
        self.words = [set(d) for d in docs]
        self.bm25 = BM25Plus(docs)

    def search(self, query: str, k: int) -> list[tuple[str, float]]:
        q = tokens(query)
        scores = self.bm25.get_scores(q)
        hits = [i for i, words in enumerate(self.words) if words.intersection(q)]
        hits.sort(key=lambda i: (-scores[i], i))
        return [(self.ids[i], float(scores[i])) for i in hits[:k]]


@dataclass
class KnowledgeBase:
    items: dict[str, Evidence]
    capabilities: list[Capability]
    keyword: KeywordIndex
    vectors: VectorIndex
    notes: list[str]
    index: str | None = None  # the Azure AI Search index behind vectors; None when searched in memory


def pack_index(knowledge_dir: Path) -> str:
    """The Azure index of a company pack, named after its folder: one company, one index, so no company's rows can
    turn up as another's evidence."""
    return f"idx-{re.sub(r'[^a-z0-9]+', '-', knowledge_dir.name.lower()).strip('-') or 'pack'}"


def _azure_index(settings: Settings, items: list[Evidence], client: LLMClient, upload: bool, name: str) -> AzureSearchIndex:
    key = settings.azure_search_key.get_secret_value()
    missing = [env for env, value in (("AZURE_SEARCH_ENDPOINT", settings.azure_search_endpoint),
                                      ("AZURE_SEARCH_KEY", key)) if not value.strip()]
    if missing:
        raise LLMConfigError(missing)
    if not upload:
        index = AzureSearchIndex(settings.azure_search_endpoint, key, name)
        held, wanted = index.keys(), {doc_key(e.evidence_id) for e in items}
        if held != wanted:  # ids, not just the count: a renamed row keeps the count the same
            raise SearchError(f"index {name} holds {len(held)} items, {len(wanted - held)} of "
                              f"the corpus's {len(wanted)} missing and {len(held - wanted)} extra: "
                              "run specreview knowledge build")
        return index
    vectors = client.embed([e.text for e in items])
    index = AzureSearchIndex(settings.azure_search_endpoint, key, name, dims=len(vectors[0]))
    index.ensure_index()
    index.upsert(items, vectors)
    return index


def load_knowledge(settings: Settings, client: LLMClient, *, sources_path: Path | None = None,
                   upload: bool = False) -> KnowledgeBase:
    """Load the CSVs and documents and build both indexes. Memory: embed every item (cached).
    Azure: check the index matches the corpus, or with upload=True (knowledge build) refill it.

    A company pack (company.json in the folder) is that company's whole knowledge: no reference brochures, and an
    Azure index of its own. If that index can't be used the pack is searched in memory, which finds the same rows, so
    a search service that was removed or is down never stops a review. Only the reference folder, or a caller that
    names its sources, reads brochures: a pack that forgot its company.json is refused."""
    caps = load_capabilities(settings.knowledge_dir / "capabilities.csv")
    exceptions = load_past_exceptions(settings.knowledge_dir / "past_exceptions.csv")
    company = load_company(settings.knowledge_dir)
    if company is None and sources_path is None and settings.knowledge_dir.resolve() != KNOWLEDGE_DIR.resolve():
        raise KnowledgeError(f"{settings.knowledge_dir} has no company.json. Name the company in one (see "
                             "data/packs/README.md), so another manufacturer's brochures never count as its evidence")
    if company is None:
        docs, notes = load_doc_pages(load_sources(sources_path or SOURCES_FILE), settings.raw_dir)
    else:
        docs, notes = [], [f"company pack: {company.name}, its own rows only"]
    items = build_corpus(caps, exceptions, docs)
    if not items:
        raise KnowledgeError(f"the knowledge base in {settings.knowledge_dir} is empty")
    ids = [e.evidence_id for e in items]
    azure = settings.provider_search == "azure"
    if azure and getattr(client.embedder, "name", None) != "azure":  # the index holds Azure embeddings only
        if upload:
            raise KnowledgeError("knowledge build for Azure AI Search needs real embeddings: set PROVIDER_LLM=azure")
        notes.append("PROVIDER_SEARCH=azure needs Azure embeddings; this run searched in memory with mock embeddings")
        azure = False
    vectors: VectorIndex | None = None
    name = settings.azure_search_index if company is None else pack_index(settings.knowledge_dir)
    if azure:
        try:
            vectors = _azure_index(settings, items, client, upload, name)
        except SearchError as exc:
            if company is None or upload:
                raise
            notes.append(f"Azure AI Search index {name} could not be used, so {company.name} was searched in memory: {exc}")
    return KnowledgeBase(items=dict(zip(ids, items)), capabilities=caps, keyword=KeywordIndex(items),
                         vectors=vectors or MemoryIndex(ids, client.embed([e.text for e in items])), notes=notes,
                         index=name if vectors is not None else None)
