"""A finished review as the files the public site shows: review.json, the pages it cites, and the drafted outputs.

scripts/export_demo.py writes the sample review with it, and the engine writes every visitor's review. The site is
open to anyone, so this holds only what a visitor may see: never logs, knowledge files or brochure pages, and never a
review made for a real company.
"""

import json
import logging
import re
import shutil
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Literal

import pymupdf
from pydantic import BaseModel, Field

from spec_review.ingest import find_pdf
from spec_review.knowledge.company import FICTIONAL
from spec_review.models import Brief, Evidence, FilterResult
from spec_review.outputs.bundle import write_outputs
from spec_review.public.folders import move_in
from spec_review.render import dpi_within_budget
from spec_review.review.groups import flags_in, group_of
from spec_review.review.run_view import Item, RunView

PAGE_DPI = 110
JPEG_QUALITY = 78
MOST_PIXELS = 6_000_000  # of one picture: a US Letter page has 1.2 million, and a 22 x 34 inch drawing still gets 89 dpi
MOST_PICTURES = 60_000_000  # bytes, of one review. A page takes about 0.2 MB, so only a file made to fill the storage gets here
LIMIT = "limit for model calls"  # how LLMBudgetError says a call was not made
log = logging.getLogger("spec_review.public")
# build_corpus writes a capability row as: line: parameter: value (basis, origin). "source text"
_CAPABILITY = re.compile(r'^[^:]+: (?P<claim>.+?) \((?:guaranteed|typical|claim|None), (?:public|synthetic)\)\. '
                         r'"(?P<quote>.*)"$', re.DOTALL)


class ExportError(ValueError):
    """The export would publish something a visitor must not see."""


class ReviewInfo(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9-]+$")
    title: str = Field(min_length=1)
    kind: Literal["synthetic", "public", "upload"]  # public: a real public bid document; upload: a visitor's own
    about: str
    source_url: str | None = None  # where the public document is published


def percent_box(bbox: tuple[float, float, float, float] | None, page: pymupdf.Page) -> list[float] | None:
    """The requirement's line as [x, y, width, height] in percent of the page, for an overlay on its image."""
    if bbox is None:
        return None
    r = pymupdf.Rect(bbox) * page.rotation_matrix & page.rect
    w, h = page.rect.width, page.rect.height
    if r.is_empty or not w or not h:
        return None
    return [round(100 * v, 3) for v in ((r.x0 - page.rect.x0) / w, (r.y0 - page.rect.y0) / h, r.width / w, r.height / h)]


def evidence_row(e: Evidence) -> dict[str, Any]:
    """What a visitor sees of an evidence row: a plain source name, its basis, and its text. Never a page image."""
    fictional = e.origin == "synthetic"
    tag = " (fictional)" if fictional else ""
    if e.source == "past_exception":
        source = f"Past bid response{tag}"
    elif e.source == "capability":
        line = (e.product_line or "company").replace("_", " ")
        source = f"{line.capitalize()} data sheet, p.{e.page}{tag}" if e.page else f"{line.capitalize()} data sheet{tag}"
    else:
        source = f"{e.ref}, p.{e.page}{tag}" if e.page else f"{e.ref}{tag}"
    m = _CAPABILITY.match(e.text) if e.source == "capability" else None
    return {"source": source, "basis": e.basis, "fictional": fictional, "claim": m.group("claim") if m else e.text,
            "quote": m.group("quote") if m else None}


def item_row(it: Item, box: list[float] | None) -> dict[str, Any]:
    r, m = it.req, it.result
    return {
        "id": r.req_id, "doc": r.doc_id, "page": r.page, "box": box, "section": r.section_number,
        "section_title": r.section_title, "path": r.paragraph_path, "text": r.source_text, "group": group_of(r.category),
        "category": r.category, "mandatory": r.mandatory, "addendum": r.from_addendum, "status": m.status if m else None,
        "reason": m.reason if m else None, "confidence": round(m.confidence, 2) if m and m.confidence is not None else None,
        "part": it.part, "flags": flags_in(r.source_text), "evidence": [evidence_row(e) for e in it.evidence]}


def brief_rows(brief: Brief) -> dict[str, Any]:
    def at(b: Any) -> dict[str, Any]:
        return {"text": b.text, "doc": b.doc_id, "page": b.page, "replaced_by": b.superseded_by}
    return {
        "deadlines": [at(b) for b in brief.deadlines], "forms": [at(b) for b in brief.required_forms],
        "red_flags": [at(b) | {"flag": b.flag_type} for b in brief.red_flags],
        "permit_limits": [{"parameter": p.parameter, "value": p.value, "unit": p.unit, "doc": p.doc_id, "page": p.page}
                          for p in brief.permit_limits],
        "permit_unread": brief.permit_unread,
        "sections": [{"number": s.number, "title": s.title, "doc": s.doc_id, "pages": [s.page_start, s.page_end],
                      "product_line": s.product_line} for s in brief.relevant_sections],
        "partly_read": [{"number": s.number, "title": s.title, "doc": s.doc_id, "pages": [s.page_start, s.page_end],
                         "read": s.sentences_read, "left": s.sentences_left} for s in brief.partly_read],
        "addenda": [at(b) for b in brief.addenda_changes]}


def left_out(view: RunView, run_dir: Path) -> list[dict[str, Any]]:
    """The sections the filter did not keep, so a visitor sees what was not read for requirements."""
    path = run_dir / "filter.json"
    if not path.is_file():
        return []
    dropped = {d.section_id for d in FilterResult.model_validate_json(path.read_text(encoding="utf-8")).decisions if not d.keep}
    return [{"number": s.number, "title": s.title, "doc": s.doc_id, "pages": [s.page_start, s.page_end]}
            for s in view.sections if s.section_id in dropped]


def _count(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _pages(found: list[str]) -> str:
    """["specs:3", "specs:9"] as "specs pages 3, 9", each document once."""
    by_doc: dict[str, list[int]] = {}
    for at in found:
        doc, page = at.rsplit(":", 1)
        by_doc.setdefault(doc, []).append(int(page))
    return "; ".join(f"{doc} page{'' if len(p) == 1 else 's'} {', '.join(map(str, sorted(p)))}" for doc, p in sorted(by_doc.items()))


def gaps(view: RunView) -> list[str]:
    """What this review could not cover, in plain words. A visitor sees no logs, and nothing goes missing in silence
    (CLAUDE.md rule 9)."""
    out = []
    if view.coverage is not None:
        for entry in view.coverage.skipped_files:
            name, _, reason = entry.partition(": ")
            out.append(f"{name} wasn't read: {reason or 'the file could not be opened'}.")
        if unread := view.coverage.needs_ocr_pages:
            out.append(f"{_count(len(unread), 'scanned page', 'scanned pages')} couldn't be read: {_pages(unread)}.")
    reasons = [i.result.reason for i in view.items if i.result is not None]
    unjudged = [r for r in reasons if r.startswith(("judge call failed", "evidence search failed"))]
    not_judged = f"{_count(len(unjudged), 'requirement', 'requirements')} {'wasn' if len(unjudged) == 1 else 'weren'}'t judged"
    if any(LIMIT in r for r in [*reasons, *(c.reason for c in view.open_candidates)]):
        unread_text = f"{_count(view.groups_failed, 'part', 'parts')} of the text {'was' if view.groups_failed == 1 else 'were'} not read by the model"
        left = " and ".join(x for x, n in ((unread_text, view.groups_failed), (not_judged, len(unjudged))) if n)
        out.append(f"This review reached its spending limit, so {left}. A smaller package gets all the way through.")
    else:
        if n := view.groups_failed:
            out.append(f"{_count(n, 'part', 'parts')} of the text got no answer from the model.")
        if unjudged:
            out.append(f"{not_judged}, because a model call or the evidence search failed. Each one says so.")
    if n := len(view.open_candidates):
        out.append(f"{_count(n, 'sentence', 'sentences')} could not be settled, and {'it' if n == 1 else 'each'} may be a requirement. "
                   f"The brief lists {'it' if n == 1 else 'them'}.")
    if view.items and view.match_state != "matched":
        out.append("The requirements were listed but not judged.")
    if not view.items:
        out.append("No requirement was found in the sections this company reads.")
    return out


def _cited(view: RunView, brief: dict[str, Any]) -> set[tuple[str, int]]:
    pages = {(i.req.doc_id, i.req.page) for i in view.items}
    for key in ("deadlines", "forms", "red_flags", "permit_limits", "addenda"):
        pages |= {(b["doc"], b["page"]) for b in brief[key]}
    return pages


def _no_picture(undrawn: list[str]) -> list[str]:
    if not undrawn:
        return []
    its = "its" if len(undrawn) == 1 else "their"
    return [f"{_count(len(undrawn), 'page', 'pages')} couldn't be drawn, so {its} requirements have no picture here: {_pages(undrawn)}."]


def _render(view: RunView, wanted: set[tuple[str, int]], out: Path) -> tuple[list[dict[str, Any]], dict[Any, Any], list[str]]:
    """Each cited page as a JPEG, the boxes of the items on it, and the pages that could not be drawn. The page's own
    text is all a visitor sees."""
    assert view.info is not None
    pages, boxes, undrawn, room = [], {}, [], MOST_PICTURES
    by_doc: dict[str, list[int]] = {}
    for doc_id, page in sorted(wanted):
        by_doc.setdefault(doc_id, []).append(page)
    (out / "pages").mkdir(parents=True, exist_ok=True)
    for nth, (doc_id, numbers) in enumerate(by_doc.items(), 1):  # the picture is named by number: two names can clean up to the same one
        pdf = find_pdf(Path(view.info.package_dir), doc_id)
        if pdf is None:
            raise ExportError(f"no PDF for {doc_id} in the package folder")
        with pymupdf.open(pdf) as doc:
            for n in numbers:
                if not 1 <= n <= len(doc):
                    continue
                try:
                    pg = doc[n - 1]
                    pix = pg.get_pixmap(dpi=dpi_within_budget(pg.rect.width, pg.rect.height, PAGE_DPI, MOST_PIXELS))
                    picture = pix.tobytes("jpeg", jpg_quality=JPEG_QUALITY)
                except Exception as exc:  # noqa: BLE001 - PyMuPDF raises several types, and one odd page is no reason to lose the review
                    log.warning("page %d has no picture: %s", n, type(exc).__name__)
                    undrawn.append(f"{doc_id}:{n}")
                    continue
                if len(picture) > room:
                    log.warning("page %d has no picture: the pictures of this review are over %.0f MB", n, MOST_PICTURES / 1e6)
                    undrawn.append(f"{doc_id}:{n}")
                    continue
                room -= len(picture)
                name = f"pages/{nth}-{n}.jpg"
                (out / name).write_bytes(picture)
                pages.append({"doc": doc_id, "page": n, "src": name, "w": pix.width, "h": pix.height})
                for it in view.items:
                    if it.req.doc_id == doc_id and it.req.page == n:
                        boxes[it.req.req_id] = percent_box(it.req.bbox, pg)
    return pages, boxes, undrawn


def _models(run_dir: Path) -> dict[str, str]:
    """The model behind extraction and judging, from the run's call log."""
    log, found = run_dir / "llm_calls.jsonl", {}
    if log.is_file():
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                call = json.loads(line)
            except ValueError:
                continue
            step = str(call.get("prompt_id", "")).split("_", 1)[0]
            if step in ("extract", "judge"):
                found.setdefault(step, str(call.get("model", "")).split("|", 1)[0])
    return found


def check_fictional(view: RunView) -> None:
    """The site presents every review as a fictional company's, so nothing about a real manufacturer may be in it."""
    if view.info is None or not (view.info.company or "").endswith(FICTIONAL):
        raise ExportError("only a run made with a fictional company's pack can be exported: set KNOWLEDGE_DIR to a "
                          "folder under data/packs/ and run the package again")
    real = sorted({e.evidence_id for i in view.items for e in i.evidence if e.origin != "synthetic"})
    if real:
        raise ExportError(f"{len(real)} evidence rows come from a real manufacturer, for example {real[0]}")


def write_review(view: RunView, info: ReviewInfo, target: Path, *, run_dir: Path | None = None,
                 check: Callable[[Path], None] | None = None) -> Path:
    """The folder target from one finished run, built aside and moved in whole. run_dir names the models used and the
    sections left out. check sees the finished files before they are moved in, and stops the export by raising."""
    if view.info is None:
        raise ExportError("the run has no run.json, so its PDFs cannot be found")
    check_fictional(view)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(mkdtemp(prefix=f".{target.name}-", dir=target.parent))
    try:
        brief = brief_rows(view.brief) | {"left_out": left_out(view, run_dir) if run_dir is not None else []}
        pages, boxes, undrawn = _render(view, _cited(view, brief), tmp)
        result = write_outputs(view, tmp / "outputs")
        (tmp / "outputs" / "outputs.json").unlink(missing_ok=True)
        counts = Counter(i.final_status or "not_matched" for i in view.items)
        open_candidates = [{"doc": c.doc_id, "page": c.page, "path": c.paragraph_path, "text": c.text, "reason": c.reason}
                           for c in view.open_candidates]
        dismissed = [{"doc": d.doc_id, "page": d.page, "path": d.paragraph_path, "text": d.text, "reason": d.reason}
                     for d in view.dismissed_shall]
        (tmp / "review.json").write_text(json.dumps({
            "slug": info.slug, "title": info.title, "kind": info.kind, "about": info.about, "source_url": info.source_url,
            "company": view.info.company, "models": _models(run_dir) if run_dir is not None else {},
            "run_date": view.info.created.date().isoformat(), "total": len(view.items), "counts": dict(counts), "maybe_ours": view.maybe_ours,
            "gaps": gaps(view) + _no_picture(undrawn), "open_candidates": open_candidates, "dismissed": dismissed, "brief": brief, "pages": pages,
            "items": [item_row(i, boxes.get(i.req.req_id)) for i in view.items],
            "outputs": [{"file": f"outputs/{f}", "bytes": (tmp / "outputs" / f).stat().st_size} for f in result.files
                        if (tmp / "outputs" / f).is_file()],
        }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        if check is not None:
            check(tmp)
        tmp.chmod(0o755)  # mkdtemp makes a private folder, and a web server has to read it
        if target.exists():
            shutil.rmtree(target)
        move_in(tmp, target)
        return target
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)
