"""What every review page needs: the API client, the open run, and the reviewer, from the session."""

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlencode

import streamlit as st

from api_client import ApiClient, ApiError

PARTS = ("Our equipment", "Other sections", "Project rules", "Bid and contract")  # models.BidPart
ALL_PARTS = "All"
AI_CODES = {"comply": "C", "comply_with_clarification": "R", "deviation": "D", "needs_engineer": "?"}  # run_view.CODES
STATUSES = ("comply", "comply_with_clarification", "deviation", "needs_engineer", "not_applicable")
_MARKDOWN = re.compile(r"([\\`*_{}\[\]()#+\-.!|~<>$:&])")


def md(text: object) -> str:
    """Untrusted text (PDF lines, AI reasons, notes, file names) shown literally inside Markdown.

    Every Markdown character is escaped, so "$500 ... $1,500" is not math and [x](url) is not a link or an image.
    """
    return _MARKDOWN.sub(r"\\\1", str(text))


def context(need_run: bool = True) -> tuple[ApiClient, str, str]:
    api = st.session_state.get("api")
    if api is None:
        st.info("Open the app with `uv run streamlit run app/streamlit_app.py` so it can reach the API.")
        st.stop()
    run_id = st.session_state.get("run_id") or ""
    if need_run and not run_id:
        st.info("Pick a run in the sidebar, or start one on the Run a package page.")
        st.stop()
    return api, run_id, st.session_state.get("reviewer") or ""


def show_error(exc: ApiError) -> None:
    st.error(exc.detail if exc.status == 0 else f"The API said: {md(exc)}")  # status 0 is our own message



def item_label(item: Mapping[str, Any]) -> str:
    """The checklist picker's line: where the item is, its parameter and value, then the sentence. Two values
    from one sentence, like a pump's flow and head, would otherwise look the same. The letter in front is the AI's
    status, not the final one: see unique_labels."""
    what = " ".join(str(x) for x in (item.get("parameter"), item.get("value"), item.get("unit")) if x)
    where = f"[{AI_CODES.get(item.get('ai_status') or '', '-')}] {item['section_number'] or '-'} {item['paragraph_path']}: "
    return where + (f"{what} · " if what else "") + item["source_text"][:90]


def unique_labels(labels: Mapping[str, str]) -> dict[str, str]:
    """The labels of a picker, a repeated one numbered. Streamlit keeps a choice as its label's text (seen in 1.66). So
    a label must not change with a decision, or the choice is lost and the next click lands on another item, and two
    options must not share one, or the last of them opens (review 2026-12-31). Counts go into captions or a table."""
    out: dict[str, str] = {}
    taken = set(labels.values())
    seen: set[str] = set()
    for key, label in labels.items():
        name, n = label, 1
        while name in seen or (n > 1 and name in taken):
            n += 1
            name = f"{label} ({n})"
        seen.add(name)
        out[key] = name
    return out


def group_rows(items: list[dict[str, Any]], groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per review group, in review order, empty groups included, so the table keeps its shape."""
    rows = []
    for g in groups:
        mine = [i for i in items if i["group"] == g["group"]]
        reviewed = sum(i["reviewed"] for i in mine)
        rows.append({"Area": g["area"], "Group": g["group"], "Items": len(mine),
                     "Deviations": sum(i["final_status"] == "deviation" for i in mine),
                     "Need an engineer": sum(i["final_status"] == "needs_engineer" for i in mine),
                     "Not reviewed": len(mine) - reviewed,
                     "Reviewed": reviewed / len(mine) if mine else 0.0})
    return rows


def show_groups(items: list[dict[str, Any]], groups: list[dict[str, Any]]) -> None:
    st.dataframe(group_rows(items, groups), hide_index=True, use_container_width=True, column_config={
        "Reviewed": st.column_config.ProgressColumn("Reviewed", min_value=0.0, max_value=1.0, format="percent")})


def in_part(items: list[dict[str, Any]], part: str) -> list[dict[str, Any]]:
    return items if part == ALL_PARTS else [i for i in items if i["part"] == part]


def count_text(n: int) -> str:
    return f"{n} item{'' if n == 1 else 's'}"


def part_count(items: list[dict[str, Any]], part: str) -> str:
    mine = in_part(items, part)
    return f"{sum(i['reviewed'] for i in mine)} of {len(mine)} reviewed" if mine else "none"


def pick_part(items: list[dict[str, Any]], maybe_ours: list[str]) -> list[dict[str, Any]]:
    """The items of the part of the bid the engineer picks, our equipment first. A review from before the parts, or
    of a bid where no section is recognizably ours, has one list (2026-12-31)."""
    if not any(i["part"] for i in items):
        return items
    parts = [*PARTS, ALL_PARTS]
    start = PARTS[0] if in_part(items, PARTS[0]) else ALL_PARTS
    part = st.radio("Part of the bid", parts, index=parts.index(start), horizontal=True, key="cl_part",
                    captions=[part_count(items, p) for p in parts],
                    help="Our equipment: the sections about this company's products. The other parts still count in the "
                         "letter and in the draft banner.")
    if part != ALL_PARTS:
        flags = [(p, sum(bool(i["red_flags"]) for i in in_part(items, p))) for p in PARTS if p != part]
        if found := ", ".join(f"{n} in {p}" for p, n in flags if n):
            st.caption(f"Red flags in the other parts: {found}.")
    if part == PARTS[0] and maybe_ours:
        st.caption(f"Water equipment that may also be yours, although no product name was found in the title. It is "
                   f"under Other sections: {md(', '.join(maybe_ours))}.")
    return in_part(items, part)


def flag_text(item: Mapping[str, Any]) -> str:
    return ", ".join(f.replace("_", " ") for f in item["red_flags"])


def source_link(run_id: str, req_id: str, cite: str) -> str:
    """The Source viewer at this item, in a new tab: the run and the item travel in the address."""
    return "/source?" + urlencode({"run": run_id, "req": req_id, "cite": cite}, quote_via=quote)


def evidence_line(e: Mapping[str, Any]) -> str:
    """One evidence bullet. A public source links to its page; a fictional one says so and has no link."""
    where = md(f"{e['ref']} p.{e['page'] or '-'}")
    url = (e.get("url") or "").replace("(", "%28").replace(")", "%29").replace(" ", "%20")
    cite = f"[{where}]({url})" if url else where
    tag = "" if e["origin"] != "synthetic" else (
        " · **SYNTHETIC** (fictional data sheet)" if e.get("page_view") else " · **SYNTHETIC** (fictional, no source)")
    return f"- `{e['evidence_id']}` ({e['basis'] or '-'}, {cite}){tag}: {md(e['text'][:200])}"


EVIDENCE_FILTERS = ("All", "Real sources only", "Any real source", "Uses synthetic data")


def evidence_kind(item: Mapping[str, Any]) -> str:
    """What the AI's decision rests on: real (public sources only), real + synthetic, synthetic, or none cited."""
    public = any(e["origin"] == "public" for e in item["evidence"])
    synthetic = bool(item["uses_synthetic"]) or any(e["origin"] == "synthetic" for e in item["evidence"])
    if public:
        return "real + synthetic" if synthetic else "real"
    return "synthetic" if synthetic else "none"


def evidence_matches(item: Mapping[str, Any], choice: str) -> bool:
    kind = evidence_kind(item)
    return {"All": True, "Real sources only": kind == "real",
            "Any real source": kind in ("real", "real + synthetic"),
            "Uses synthetic data": kind in ("synthetic", "real + synthetic")}[choice]


def real_first(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Public sources before synthetic rows, each in the order the AI cited them."""
    return sorted(evidence, key=lambda e: e["origin"] != "public")


ANSWER_FILTERS = ("All", "AI agrees", "AI disagrees", "No label")


def answer_text(key: Mapping[str, Any], req_id: str) -> str:
    """The table cell: the labeled status with ✓ when the AI agrees, ✗ when not; "-" for an unlabeled item."""
    found = key["items"].get(req_id)
    return "-" if found is None else f"{found['expected']} {'✓' if found['agrees'] else '✗'}"


def answer_matches(key: Mapping[str, Any], req_id: str, choice: str) -> bool:
    found = key["items"].get(req_id)
    return {"All": True, "AI agrees": bool(found and found["agrees"]), "AI disagrees": bool(found and not found["agrees"]),
            "No label": found is None}[choice]


def answer_line(key: Mapping[str, Any], item: Mapping[str, Any]) -> str | None:
    """The detail line for one item, or None when the run has no answer key or the item no label."""
    found = key["items"].get(item["req_id"]) if key.get("available") else None
    if found is None:
        return None
    verdict = "the AI agrees ✓" if found["agrees"] else f"the AI disagrees ✗ (it said {md(item['ai_status'] or 'not matched')})"
    trap = f" · planted trap {found['trap']}" if found["trap"] else ""
    return f"**Right answer:** {md(found['expected'])} · {verdict}{trap}"


def show_answer_key(key: Mapping[str, Any]) -> None:
    st.subheader("Against the answer key")
    cols = st.columns(4)
    cols[0].metric("AI status agrees", f"{key['correct']} of {key['matched']}")
    cols[1].metric("Status accuracy", f"{key['accuracy_matched']:.3f}" if key["accuracy_matched"] is not None else "-")
    cols[2].metric("Requirement recall", f"{key['recall']:.3f}")
    cols[3].metric("Precision", f"{key['precision']:.3f}")
    st.caption(f"Scored like `specreview eval dev`: each extracted requirement is paired with its labeled one. "
               f"{key['labeled']} labeled requirements; {key['missing']} were not extracted.")


def cited_page_pick(item: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    """A picker over the evidence whose cited page we hold; it sits next to the evidence list."""
    held = [e for e in real_first(item["evidence"]) if e.get("page_view")]
    if not held:
        return None
    names = {e["evidence_id"]: f"{e['evidence_id']} · {e['ref']} p.{e['page']}"
                               + (" (fictional data sheet)" if e["origin"] == "synthetic" else "") for e in held}
    pick = st.selectbox("View a cited page", [None, *names], format_func=lambda x: "Choose evidence" if x is None
                        else names[x], key=key)
    return next((e for e in held if e["evidence_id"] == pick), None)


def show_cited_page(api: Any, run_id: str, chosen: Mapping[str, Any] | None, key: str) -> None:
    """The chosen cited page at full width: the cited line enlarged, and the whole page on request."""
    if chosen is None:
        return
    where = f"{chosen['ref']} page {chosen['page']}"
    note = " · FICTIONAL demo data, not from any manufacturer" if chosen["origin"] == "synthetic" else ""
    st.subheader(f"Cited page: {where}")
    try:
        st.image(api.evidence_png(run_id, chosen["evidence_id"], zoom=True), use_container_width=True,
                 caption=f"Enlarged: the cited line on {where}{note}")
        if st.checkbox("Show the whole page", key=f"{key}_whole"):
            st.image(api.evidence_png(run_id, chosen["evidence_id"]), caption=f"{where}{note}",
                     use_container_width=True)
    except ApiError as exc:
        show_error(exc)


def show_run_warnings(health: Mapping[str, Any]) -> None:
    """What the reviewer must know before trusting the list: open work, failed groups, a match that did not run."""
    if health["draft_banner"]:
        st.warning(md(health["draft_banner"]))
    if health["degraded"]:
        st.warning(f"This run is incomplete: {md(health['degraded_reason'])}")
    state = health["match_state"]
    if state != "matched":
        why = {"none": "There is no match result for this run.",
               "failed": "Matching failed, so every item reads \"not matched\".",
               "skipped": "Matching was skipped, so every item reads \"not matched\"."}[state]
        notes = " ".join(md(n) for n in health["match_notes"]) or "No reason was recorded."
        st.warning(f"{why} Reason: {notes}")


def partly_read(health: Mapping[str, Any]) -> str:
    """"2 sections about something else were read only in part", or "" when every kept section was read in full."""
    n = (health["coverage"] or {}).get("sections_partly_read", 0)
    return f"{n} section{'' if n == 1 else 's'} about something else {'was' if n == 1 else 'were'} read only in part" if n else ""


def show_coverage(health: Mapping[str, Any]) -> None:
    """Files that were not read, pages that need OCR, and records the checks rejected while a sibling passed."""
    cov = health["coverage"]
    st.subheader("Run completeness")
    if cov is None:
        st.caption("This run has no coverage report (an older run, or it stopped before the report was written).")
    else:
        st.caption(f"{cov['pages_total']} pages: {cov['pages_text']} text, {cov['pages_ocr']} OCR, "
                   f"{cov['pages_blank']} blank.")
        for f in cov["skipped_files"]:
            st.warning(f"File not read: {md(f)}")
        if cov["needs_ocr_pages"]:
            st.warning("Pages with no readable text (they need OCR): " + md(", ".join(cov["needs_ocr_pages"])))
        if not cov["skipped_files"] and not cov["needs_ocr_pages"]:
            part = partly_read(health)
            st.caption(f"Every file and page was opened, but {part}." if part else "Every file and page was read.")
    rejects = health["partial_rejects"]
    if rejects:
        st.warning(f"{len(rejects)} sentence(s) are requirements, but part of what the model read from them failed a "
                   "check and was left out. Check these against the page:")
        st.dataframe([{"Rejected text": r["source_text"], "Check": r["reason"], "Detail": r["detail"],
                       "Candidates": ", ".join(r["candidate_ids"])} for r in rejects], hide_index=True,
                     use_container_width=True)


def candidate_rows(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"Status": c["final_status"] if c["reviewed"] else "open", "Source": c["where"],
             "Text": c["text"] or "(no citation, so no text)", "Why open": c["reason"],
             "Note": c["note"]} for c in found]
