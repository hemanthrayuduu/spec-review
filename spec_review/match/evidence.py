"""Evidence search (spec 8.12, design 7.4): BM25 and vector results merged by reciprocal rank fusion."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from spec_review.knowledge.azure_search import SearchError
from spec_review.knowledge.index import KnowledgeBase
from spec_review.llm.client import LLMClient, LLMConfigError, LLMError
from spec_review.models import Evidence, Requirement

logger = logging.getLogger("spec_review.match")

OUTAGE_AFTER = 5  # failures in a row that mean the service is down: each one already waited through its own retries

KEYWORD_K = 20
VECTOR_K = 20
RRF_K = 60
TOP_K = 8
CAPABILITY_SLOTS = 5  # of the TOP_K, kept for capability rows: the only evidence that can settle a status
# Standing terms (product line "general": warranty, field service, submittals, delivery, bonds) apply to every product,
# but a product section's own rows outrank them for its startup, warranty and submittal paragraphs (tuning round 1).
GENERAL_SLOTS = 2  # of the CAPABILITY_SLOTS, kept for the best general rows on a terms requirement
TERMS = frozenset({"warranty", "commercial", "submittal", "schedule", "testing_piloting", "qualification",
                   "domestic_content"})


def rrf(lists: list[list[tuple[str, float]]], k: int = RRF_K) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    for ranked in lists:
        for rank, (item, _) in enumerate(ranked, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda p: (-p[1], p[0]))


def query_text(req: Requirement, context: str = "") -> str:
    return " ".join(x for x in (req.section_title, context, req.parameter or "", req.source_text) if x)


@dataclass
class Retrieval:
    keyword: list[tuple[str, float]]  # BM25, best first
    vector: list[tuple[str, float]]  # cosine, best first, ids the corpus no longer has left out
    chosen: list[Evidence]  # what the judge gets: up to TOP_K, best fused score first


def _is_general(e: Evidence) -> bool:
    return e.source == "capability" and e.product_line == "general"


def retrieve(query: str, vector: list[float], kb: KnowledgeBase, *, terms: bool = False) -> Retrieval:
    """One query: both searches, fused by rank, with CAPABILITY_SLOTS of the TOP_K kept for capability rows.

    For a terms requirement, GENERAL_SLOTS of those slots go to the general rows closest to the query by vector,
    unless fusion already chose that many.
    """
    ranked = kb.vectors.search(vector, max(VECTOR_K, len(kb.items)) if terms else VECTOR_K)
    if stale := [i for i, _ in ranked if i not in kb.items]:
        logger.warning("vector index returned ids the corpus no longer has: %s", stale)
    ranked = [h for h in ranked if h[0] in kb.items]
    hits = ranked[:VECTOR_K]
    keyword = kb.keyword.search(query, KEYWORD_K)
    fused = rrf([keyword, hits])
    capability = [p for p in fused if kb.items[p[0]].source == "capability"]
    forced: list[tuple[str, float]] = []
    if terms:
        # Forced rows take slots from the end of the capability list, so count the general rows that survive that cut:
        # one in the last slot is counted, then dropped, if it is counted before the slots are taken.
        score = dict(fused)
        while True:
            kept = capability[:CAPABILITY_SLOTS - len(forced)]
            have = sum(_is_general(kb.items[i]) for i, _ in kept)
            keep_ids = {j for j, _ in kept}
            wanted = [(i, score.get(i, 0.0)) for i, _ in ranked if _is_general(kb.items[i])
                      and i not in keep_ids][:max(0, GENERAL_SLOTS - have)]
            if len(wanted) <= len(forced):
                break
            forced = wanted
        forced = wanted if len(wanted) == len(forced) else forced
    chosen = capability[:CAPABILITY_SLOTS - len(forced)] + forced
    chosen += [p for p in fused if p[0] not in {i for i, _ in chosen}][:TOP_K - len(chosen)]
    chosen.sort(key=lambda p: (-p[1], p[0]))
    return Retrieval(keyword, hits, [kb.items[i].model_copy(update={"score": round(s, 6)}) for i, s in chosen])


def _embed_each(client: LLMClient, queries: list[str]) -> list[list[float] | str]:
    """One vector per query, or the error text for a query whose embedding failed (one bad query is one failure)."""
    try:
        return list(client.embed(queries))
    except LLMConfigError:
        raise
    except (LLMError, OSError):
        pass
    out: list[list[float] | str] = []
    in_a_row = 0
    for q in queries:
        if in_a_row >= OUTAGE_AFTER:
            out.append(str(out[-1]))
            continue
        try:
            out.append(client.embed([q])[0])
            in_a_row = 0
        except LLMConfigError:
            raise
        except (LLMError, OSError) as exc:
            out.append(f"{type(exc).__name__}: {exc}")
            in_a_row += 1
    return out


def find_evidence(reqs: list[Requirement], kb: KnowledgeBase, client: LLMClient,
                  contexts: Mapping[str, str] | None = None,
                  failures: dict[str, str] | None = None) -> dict[str, list[Evidence]]:
    """Up to TOP_K items per requirement, best first, each with its fused score. The query carries each
    requirement's context (its headings and lead-ins) when one is given.

    A requirement whose embedding or search fails (an error on the index, the cache or the network) gets no entry and
    is recorded in `failures` (req_id -> error text), when given; the others are unaffected. Without `failures`
    the first error is raised, as before.
    """
    if not reqs:
        return {}
    contexts = contexts or {}
    queries = [query_text(r, contexts.get(r.req_id, "")) for r in reqs]
    out: dict[str, list[Evidence]] = {}
    in_a_row, last = 0, ""
    for r, q, v in zip(reqs, queries, _embed_each(client, queries) if failures is not None else client.embed(queries)):
        if isinstance(v, str):
            failures[r.req_id] = v  # type: ignore[index]
            continue
        if failures is not None and in_a_row >= OUTAGE_AFTER:
            failures[r.req_id] = last
            continue
        try:
            out[r.req_id] = retrieve(q, v, kb, terms=r.category in TERMS).chosen
            in_a_row = 0
        except (SearchError, OSError) as exc:
            if failures is None:
                raise
            failures[r.req_id] = last = f"{type(exc).__name__}: {exc}"
            in_a_row += 1
    return out
