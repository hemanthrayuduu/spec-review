"""Each requirement's context: the headings and lead-ins of the paragraphs above it (judge tuning round 3).

A list item such as "Inspection of the cassette installation and alignment." only says who does it when read under
"3.08 MANUFACTURER'S FIELD SERVICES" and "C. Field services shall include the following:". The evidence search
and the judge both get that context, so the field-service rows are found and read against the right obligation.
"""

import re
from collections.abc import Sequence

from spec_review.extract.contents import contents_pages, is_contents_line
from spec_review.models import Requirement, Section

_REQ_ID = re.compile(r"^(.*):g\d+[ab]*:[^:]+$")  # <section_id>:g<n>[a|b...]:<local_id>
PIECE_CHARS = 160  # each heading or lead-in, cut with an ellipsis


def section_id_of(req_id: str) -> str:
    m = _REQ_ID.match(req_id)
    return m.group(1) if m else req_id.split(":", 1)[0]


def _cut(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= PIECE_CHARS else text[:PIECE_CHARS - 1].rstrip() + "…"


def ancestors(path: str) -> list[str]:
    """"3.08.C.2" -> ["3", "3.08", "3.08.C"]: every enclosing paragraph, outermost first."""
    parts = path.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts))]


def headings(section: Section) -> dict[str, str]:
    """Paragraph path -> the text of its first live block. Contents-page entries are skipped: a front matter's
    "1.1 Project Information ...... 4" shares its path with the body heading it points to (Avila Beach)."""
    pages = contents_pages(section.blocks)
    first: dict[str, str] = {}
    for b in section.blocks:
        if (b.paragraph_path and b.paragraph_path not in first and b.superseded_by is None
                and not is_contents_line(b, pages)):
            first[b.paragraph_path] = b.text
    return first


def requirement_contexts(reqs: Sequence[Requirement], sections: Sequence[Section]) -> dict[str, str]:
    """req_id -> "outer > inner" text of the enclosing headings and lead-ins found in its section; none if empty."""
    by_id = {s.section_id: s for s in sections}
    by_section: dict[str, dict[str, str]] = {}
    out: dict[str, str] = {}
    for r in reqs:
        section = by_id.get(section_id_of(r.req_id))
        if section is None or not r.paragraph_path:
            continue
        if section.section_id not in by_section:
            by_section[section.section_id] = headings(section)
        first = by_section[section.section_id]
        pieces = [_cut(first[p]) for p in ancestors(r.paragraph_path) if p in first]
        if pieces:
            out[r.req_id] = " > ".join(pieces)
    return out
