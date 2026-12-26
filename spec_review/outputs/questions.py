"""The clarification questions list (spec 8.16): one question per item still needing an engineer."""

from itertools import groupby
from pathlib import Path

from spec_review.outputs.cells import md_text
from spec_review.review.run_view import Item, OpenCandidate, RunView

CLOSING = "Please confirm the requirement or state whether an alternative is acceptable."


def _question(n: int, it: Item) -> str:
    r = it.req
    where = md_text(f"Q{n}. Section {r.section_number or '-'}, paragraph {r.paragraph_path} ({r.doc_id} p.{r.page})")
    if it.decision and it.decision.note:
        return f"{where}: {md_text(it.decision.note)}"
    reason = it.result.reason if it.result else ""
    return f"{where}: The specification requires: “{md_text(r.source_text)}” {md_text(reason)} {CLOSING}".replace("  ", " ")


def _candidate_question(n: int, c: OpenCandidate) -> str:
    if c.text is None:
        return md_text(f"Q{n}. {c.where} (candidate {c.candidate_id}): extraction could not settle this sentence "
                       f"({c.reason}). Its text is not available.")
    return (f"{md_text(f'Q{n}. {c.where}')}: The specification says: “{md_text(c.text)}” Extraction could not settle "
            f"whether this is a requirement ({md_text(c.reason)}). {CLOSING}")


def write_questions(view: RunView, path: Path) -> Path:
    package = view.info.package_id if view.info else view.brief.package_id
    open_items = [i for i in view.items if i.final_status == "needs_engineer"]
    lines = [f"# Clarification questions: {md_text(package)}", ""]
    if view.draft_banner:
        lines += [f"**{view.draft_banner}**", ""]
    unmatched = sum(i.final_status is None for i in view.items)
    if unmatched:
        one = unmatched == 1
        lines += [f"{unmatched} requirement{'' if one else 's'} {'was' if one else 'were'} not matched against the "
                  f"knowledge base, so {'it has' if one else 'they have'} no question here yet. Review "
                  f"{'it' if one else 'them'} in the checklist.", ""]
    cands = view.open_candidates
    if cands:
        k = len(cands)
        lines += [f"{k} candidate requirement{'' if k == 1 else 's'} from the specification "
                  f"{'was' if k == 1 else 'were'} left open by the extraction and "
                  f"{'is' if k == 1 else 'are'} not in the checklist. Each has a question below.", ""]
    if not open_items and not unmatched and not cands:
        lines.append("No open questions.")
    n = 0
    for section, group in groupby(sorted(open_items, key=lambda i: i.req.section_number or ""),
                                  key=lambda i: i.req.section_number or "-"):
        lines += [f"## Section {md_text(section)}", ""]
        for it in group:
            n += 1
            lines += [_question(n, it), ""]
    if cands:
        lines += ["## Candidate requirements not in the checklist", ""]
        for c in cands:
            n += 1
            lines += [_candidate_question(n, c), ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path
