"""Measure the reading rule on real books: read and filter only, no model and no cost.

    uv run python scripts/check_filter.py data/raw/dev/tulsa_haikey_creek_specs ... [--out FILE]

For each book: how many sections are read in full, in part and not at all, and how many sentences reach the model with
the rule and without it. Exits 1 when a section of ours, or one it refers to directly, is not read in full, or when a
sentence is neither left for the model nor settled with a reason.
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

import typer
from pydantic import BaseModel

from spec_review.config import Settings
from spec_review.extract.candidates import build_candidates, extraction_sections
from spec_review.extract.mentions import settle_outside
from spec_review.filter.relevance import ProductMap, own_sections, product_map_for
from spec_review.models import Section, SectionDecision, SegmentResult
from spec_review.pipeline import run_read
from spec_review.runs import RunWriter


class BookCheck(BaseModel):
    pages: int
    sections: int
    read_in_full: int
    read_in_part: int
    not_read: int
    own_sections: list[str]
    sentences_before: int  # every candidate sentence of the kept sections
    sentences_after: int  # the ones left for the model
    problems: list[str]


def _name(s: Section) -> str:
    return f"{s.number} {s.title}" if s.number else s.title


def problems(segment: SegmentResult, decisions: list[SectionDecision], pmap: ProductMap) -> list[str]:
    own = own_sections(segment.sections, pmap)
    named = {r.to_section_id for r in segment.xrefs if r.from_section_id in own} - own
    whole = {d.section_id for d in decisions if d.keep and not d.mentions_only}
    return [f"{_name(s)} is {'ours' if s.section_id in own else 'named by one of ours'} and is not read in full"
            for s in segment.sections if s.section_id in own | named and s.superseded_by is None and s.section_id not in whole]


def measure(segment: SegmentResult, decisions: list[SectionDecision], pmap: ProductMap, pages: int) -> BookCheck:
    sections = extraction_sections(segment.sections, decisions)
    candidates, pairs = build_candidates(segment.package_id, sections)
    left, settled = settle_outside(sections, decisions, pairs, pmap)
    after = [c.candidate_id for items in left.values() for _, c in items]
    found = problems(segment, decisions, pmap)
    if not pages:
        found.append("no page was read: is the folder right?")
    if sorted(after + [d.candidate_id for d in settled]) != sorted(c.candidate_id for c in candidates.candidates):
        found.append("a sentence is neither left for the model nor settled")
    own = own_sections(segment.sections, pmap)
    part = sum(d.mentions_only for d in decisions)
    kept = sum(d.keep for d in decisions)
    return BookCheck(pages=pages, sections=len(decisions), read_in_full=kept - part, read_in_part=part,
                     not_read=len(decisions) - kept, own_sections=[_name(s) for s in segment.sections if s.section_id in own],
                     sentences_before=len(candidates.candidates), sentences_after=len(after), problems=found)


app = typer.Typer()


@app.command()
def main(packages: list[Path], out: Annotated[Path | None, typer.Option(help="Write the counts here as JSON.")] = None,
         cache_dir: Path = Path(".cache/ingest")) -> None:
    """Read and filter each package folder and print its counts."""
    settings = Settings(_env_file=None, provider_llm="mock", provider_ocr="local")  # type: ignore[call-arg]
    pmap = product_map_for(settings.knowledge_dir)
    books: dict[str, BookCheck] = {}
    for package in packages:
        with TemporaryDirectory() as tmp:
            read = run_read(package, RunWriter("check", root=Path(tmp)), settings, cache_dir=cache_dir)
        book = books[package.resolve().name] = measure(read.segment, read.filter.decisions, pmap, len(read.ingest.pages))
        typer.echo(f"{package.name}: {book.pages} pages, {book.sections} sections: {book.read_in_full} in full, "
                   f"{book.read_in_part} in part, {book.not_read} not read; {len(book.own_sections)} ours; "
                   f"sentences {book.sentences_before:,} -> {book.sentences_after:,}")
        for p in book.problems:
            typer.echo(f"  PROBLEM: {p}")
    if out is not None:
        out.write_text(json.dumps({k: b.model_dump() for k, b in books.items()}, indent=2) + "\n", encoding="utf-8")
    if any(b.problems for b in books.values()):
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
