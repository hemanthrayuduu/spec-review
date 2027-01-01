"""In a book where only a few sections are about the company's equipment, a section about something else is read only
where it names that equipment (2026-12-29, spec 8.5). This module decides which sections those are, and which of their
paragraphs name the equipment. When it is unclear, the text is read (CLAUDE.md rule 8)."""

import re
from collections.abc import Sequence

from spec_review.filter.product_map import ProductMap, first_hit, keyword_re, lines_named, prefix_lines
from spec_review.ingest.normalize import MARKER_RE
from spec_review.models import BidPart, Block, CrossRef, Section, SectionDecision
from spec_review.segment.paths import path_key, section_key

PROCESS_DIVISIONS = {"11", "13", "40", "41", "43", "44", "46"}
WATER_EQUIPMENT = "46"  # MasterFormat Division 46: Water and Wastewater Equipment
ALWAYS = "always include"  # reason prefix: a section every supplier reads
MENTIONS_REASON = "about something else: read only where it names the company's equipment"
# At or above this share of the technical words, our own sections make the book one purchase, and the rest is part of
# it: pumps, tanks and controls that come with the equipment (Mountain Regional 31%; Wheeling 9%, Tulsa 2%).
PURCHASE_SHARE = 0.20
# A section with this much of its text in paragraphs that name our equipment is about it, whatever its title says: a
# "Continuous Loop Reactor" is an oxidation ditch. The product map cannot know every name.
MOSTLY_OURS = 1 / 3
# "General Equipment Requirements", "Common Motor Requirements for Process Equipment": it binds every supplier.
ALL_EQUIPMENT_RE = re.compile(r"(?=.*\bequipment\b).*\b(?:general|common|basic)\b", re.IGNORECASE)
HEADING_BLOCKS = 4  # a section's number and its title, which can run over two or three lines
_ARTICLE_RE = re.compile(r"\d+\.\d+")


def is_technical(s: Section) -> bool:
    """A current, numbered section outside the front end and Divisions 00 and 01."""
    return (s.superseded_by is None and s.number is not None and s.numbering_style != "front_end"
            and not section_key(s.number).startswith(("00", "01")))


def part_of(s: Section, own: set[str]) -> BidPart:
    """Which part of the bid this section belongs to: the company's equipment, or what comes with it."""
    if s.section_id in own:
        return "Our equipment"
    if is_technical(s):
        return "Other sections"
    return "Project rules" if s.numbering_style != "front_end" and section_key(s.number or "").startswith("01") \
        else "Bid and contract"


def _unmarked_heading(b: Block) -> bool:
    return b.kind == "heading" and not MARKER_RE.match(b.text) and not b.text.startswith(("PART ", "END OF"))


def _heading(s: Section) -> str:
    """The title with the lines it runs on to: "CIRCULAR SECONDARY SLUDGE COLLECTION / AND CLARIFIER MECHANISMS"."""
    lines = [s.title]
    for b in s.blocks[:HEADING_BLOCKS]:
        if not _unmarked_heading(b):
            break
        lines.append(b.text)
    return " ".join(lines)


def _divisions(pmap: ProductMap) -> set[str]:
    """The divisions the company's own products are specified in."""
    return {section_key(p)[:2] for pl in pmap.product_lines.values() for p in pl.section_prefixes}


def own_sections(sections: Sequence[Section], pmap: ProductMap) -> set[str]:
    """The ids of the sections about the company's equipment. Its section number says so, or a product word in its title
    does, but only where equipment is specified: membrane roofing and air diffusers are not ours."""
    divisions = PROCESS_DIVISIONS | _divisions(pmap)
    own = set()
    for s in filter(is_technical, sections):
        key = section_key(s.number or "")
        if (s.numbering_style != "legacy" and prefix_lines(key, pmap)) or (
                key[:2] in divisions and lines_named(_heading(s), pmap)):
            own.add(s.section_id)
    return own


def _number_re(number: str) -> re.Pattern[str]:
    """A section number however it is written: 46 21 00, 462100, 46_21_00."""
    return re.compile(r"(?<![\d.])" + r"[\s_.\-]?".join(map(re.escape, section_key(number))) + r"(?!\d)")


class Names:
    """What names the company's equipment in this book: a product word, or the number or title of a section of ours."""

    def __init__(self, sections: Sequence[Section], pmap: ProductMap) -> None:
        self._patterns = [keyword_re(k) for pl in pmap.product_lines.values() for k in pl.keywords]
        own = own_sections(sections, pmap)
        for s in sections:
            if s.section_id not in own:
                continue
            self._patterns.append(_number_re(s.number or ""))
            title = re.sub(r"\([^)]*\)|[^\w\s\-/&,]", " ", s.title).strip(" -/&,")
            if len(title.split()) > 1:  # one word is too little to tell
                self._patterns.append(keyword_re(re.sub(r"(?<=\w\w)s$", "", title, flags=re.IGNORECASE)))

    def found_in(self, text: str) -> bool:
        return any(p.search(text) for p in self._patterns)


def _paragraphs(blocks: Sequence[Block]) -> list[str]:
    """One key per block. Blocks of one numbered paragraph share it. Text without a number belongs to the run of
    unnumbered text around it, because nothing says where its paragraph ends."""
    keys: list[str] = []
    run = 0
    for i, b in enumerate(blocks):
        if b.paragraph_path:
            keys.append(path_key(b.paragraph_path))
            continue
        run += i > 0 and bool(blocks[i - 1].paragraph_path)
        keys.append(f"-{run}")
    return keys


def _under_named_heading(section: Section, names: Names) -> list[bool]:
    """For each block: does it follow an unnumbered heading that names the equipment, in the same article? The splitter
    gives such a heading the path of the paragraph before it, so its path does not say what it covers."""
    out: list[bool] = []
    covers, article = False, None
    for b in section.blocks:
        if b.superseded_by is None:
            m = _ARTICLE_RE.match(b.paragraph_path or "")
            now = m.group(0) if m else None
            if now != article or b.text.startswith("PART "):
                covers, article = False, now
            if _unmarked_heading(b):
                covers = names.found_in(b.text)
        out.append(covers)
    return out


def paragraphs_read(section: Section, names: Names) -> list[bool]:
    """For each block: does its paragraph name the equipment, or sit under one that does, or lead in to one that does?

    "B. Band screen supports shall be as follows:" brings its items 1, 2 and 3. "A. The manufacturer of each of the
    following shall furnish a panel: 1. Band screens. 2. Pumps." brings A and item 1.
    """
    keys = _paragraphs(section.blocks)
    text: dict[str, str] = {}
    for key, b in zip(keys, section.blocks, strict=True):
        if b.superseded_by is None:  # text an addendum replaced names nothing
            text[key] = f"{text.get(key, '')} {b.text}"
    named = {key for key, t in text.items() if names.found_in(t)}
    above = _under_named_heading(section, names)
    return [covered or any(key == n or key.startswith(f"{n}.") or n.startswith(f"{key}.") for n in named)
            for key, covered in zip(keys, above, strict=True)]


def _words(blocks: Sequence[Block]) -> int:
    return sum(len(b.text.split()) for b in blocks)


def _mostly_ours(s: Section, names: Names) -> bool:
    """Measured on running text: one row about a clarifier would otherwise count a 400-row instrument list as ours."""
    text = [(b, read) for b, read in zip(s.blocks, paragraphs_read(s, names), strict=True)
            if b.superseded_by is None and b.kind != "table_row"]
    named = _words([b for b, read in text if read])
    return named > 0 and named >= MOSTLY_OURS * _words([b for b, _ in text])


def _named_by_ours(own: set[str], sections: Sequence[Section], xrefs: Sequence[CrossRef]) -> set[str]:
    """The numbers (as keys) of the sections our own sections refer to directly, with the word "Section" or without."""
    by_id = {s.section_id: s for s in sections}
    text = " \n ".join(b.text for s in sections if s.section_id in own for b in s.blocks if b.superseded_by is None)
    keys = {section_key(s.number) for s in sections if s.number and is_technical(s) and _number_re(s.number).search(text)}
    return keys | {section_key(t.number) for r in xrefs if r.from_section_id in own
                   and (t := by_id.get(r.to_section_id or "")) is not None and t.number}


def limit_to_mentions(sections: Sequence[Section], xrefs: Sequence[CrossRef], pmap: ProductMap,
                      decided: dict[str, SectionDecision]) -> None:
    """Mark the kept sections that are about something else (SectionDecision.mentions_only), in place.

    Nothing is marked when no section is ours or when the book is one purchase. A section stays whole when our own
    sections refer to it (coatings, controls), when a product word is in its title, when most of it is about our
    equipment, or when it binds every supplier. So does all of Division 46 when the company has a product there: the map
    does not know every product name ("Gravity Thickener Equipment", the Manor check of 2026-12-29).
    """
    own = own_sections(sections, pmap)
    technical = [s for s in sections if is_technical(s)]
    if not own or (sum(_words(s.blocks) for s in technical if s.section_id in own)
                   >= PURCHASE_SHARE * sum(_words(s.blocks) for s in technical)):
        return
    names = Names(sections, pmap)
    water = WATER_EQUIPMENT in _divisions(pmap)
    referred = _named_by_ours(own, sections, xrefs)
    for s in technical:
        d = decided[s.section_id]
        key = section_key(s.number or "")
        if (not d.keep or d.permit or s.section_id in own or key in referred or (water and key.startswith(WATER_EQUIPMENT))
                or lines_named(_heading(s), pmap) or ALL_EQUIPMENT_RE.match(s.title)
                or first_hit(pmap.always_include.keywords, s.title) or any(r.startswith(ALWAYS) for r in d.reasons)
                or _mostly_ours(s, names)):
            continue
        found = {line for b in s.blocks if b.superseded_by is None for line in lines_named(b.text, pmap)}
        decided[s.section_id] = d.model_copy(update={
            "mentions_only": True, "reasons": [*d.reasons, MENTIONS_REASON],
            "product_lines": [line for line in pmap.product_lines if line in found]})
