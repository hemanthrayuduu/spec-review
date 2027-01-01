"""The checklist: every requirement, its AI status and evidence, and the engineer's decision (spec 8.15)."""

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # app/ on the path, whether run alone or by the shell

import streamlit as st  # noqa: E402

from api_client import ApiError  # noqa: E402
from views.common import (ANSWER_FILTERS, candidate_rows, show_run_warnings, EVIDENCE_FILTERS, STATUSES, answer_line,  # noqa: E402,F401
                          answer_matches, answer_text, context, count_text, evidence_kind, evidence_line, evidence_matches,
                          cited_page_pick, flag_text, item_label, md, partly_read, pick_part, real_first, show_answer_key, show_cited_page,
                          show_error, show_groups, source_link, unique_labels)

BULK_STATUSES = ("comply",)  # owner, 2026-12-24: a clarification or a not_applicable needs its own look

api, run_id, reviewer = context()
try:
    items = api.items(run_id)
    groups = api.groups()
    key = api.answer_key(run_id)
    health = api.health(run_id)
    cands = api.candidates(run_id)
except ApiError as exc:
    show_error(exc)
    st.stop()
st.header("Checklist")
show_run_warnings(health)
if key["available"]:
    show_answer_key(key)
mine = pick_part(items, health["maybe_ours"])
show_groups(mine, groups)

lines = {i["product_line"] or "General" for i in mine}
f1, f2, f3, f4 = st.columns(4)
# A picker's label must never change with a decision or with the part (unique_labels says why).
chosen = f1.multiselect("Group", [g["group"] for g in groups], key="cl_group")
statuses = f2.multiselect("Status", sorted({i["final_status"] or "not matched" for i in mine}), key="cl_status")
equipment = f3.multiselect("Equipment", sorted(lines - {"General"}) + (["General"] if "General" in lines else []),
                           key="cl_equipment")
sections = f4.multiselect("Section", sorted({i["section_number"] or "-" for i in mine}), key="cl_section")
e1, e2 = st.columns(2)
kind = e1.radio("Requirement", ["All", "Mandatory", "Preferred"], horizontal=True,
                key="cl_mandatory")
by_evidence = {c: sum(evidence_matches(i, c) for i in mine) for c in EVIDENCE_FILTERS}
evidence = e2.radio("Evidence behind the AI's decision", EVIDENCE_FILTERS, horizontal=True, key="cl_evidence",
                    captions=[count_text(by_evidence[c]) for c in EVIDENCE_FILTERS],
                    help="Real sources are public brochures and datasheets; synthetic rows are fictional demo data.")
answer = "All"
if key["available"]:
    by_answer = {c: sum(answer_matches(key, i["req_id"], c) for i in mine) for c in ANSWER_FILTERS}
    answer = st.radio("Against the answer key", ANSWER_FILTERS, horizontal=True, key="cl_answer",
                      captions=[count_text(by_answer[c]) for c in ANSWER_FILTERS])
k1, k2, k3 = st.columns(3)
flagged = k1.checkbox("Red flags only", key="cl_flagged")
changed = k2.checkbox("Changed by an addendum", key="cl_addendum")
only_open = k3.checkbox("Only unreviewed", key="cl_open")
shown = [i for i in mine
         if (not chosen or i["group"] in chosen)
         and (not statuses or (i["final_status"] or "not matched") in statuses)
         and (not equipment or (i["product_line"] or "General") in equipment)
         and (not sections or (i["section_number"] or "-") in sections)
         and (kind == "All" or i["mandatory"] == (kind == "Mandatory"))
         and (not flagged or i["red_flags"])
         and (not changed or i["from_addendum"])
         and evidence_matches(i, evidence)
         and answer_matches(key, i["req_id"], answer)
         and (not only_open or not i["reviewed"])]
st.caption(f"{len(shown)} of {len(items)} shown, {sum(i['reviewed'] for i in items)} reviewed")
st.dataframe([{"Code": i["code"], "Status": i["status_label"],
               **({"Right answer": answer_text(key, i["req_id"])} if key["available"] else {}), "Group": i["group"],
               "Equipment": i["product_line"] or "General", "Section": i["section_number"] or "-",
               "Paragraph": i["paragraph_path"], "Page": source_link(run_id, i["req_id"], f"{i['doc_id']} p.{i['page']}"),
               "Requirement": i["source_text"], "Flags": flag_text(i), "Evidence": evidence_kind(i),
               "Synthetic": "SYNTHETIC" if i["uses_synthetic"] else ""}
              for i in shown], hide_index=True, use_container_width=True,
             column_config={"Page": st.column_config.LinkColumn("Page", display_text=r"cite=(.*)$",
                                                                  help="Open the page in the Source viewer")})

if not reviewer:
    st.warning("Enter your name as Reviewer in the sidebar to save decisions.")
st.subheader(f"Needs an engineer, not in the table above ({len(cands['open'])} open)")
st.caption("Sentences the extraction could not settle. They have no requirement record, so they are not checklist "
           "items; they are counted in the banner and listed in the letter and the questions until decided here.")
if cands["open"] or cands["decided"]:
    st.dataframe(candidate_rows(cands["open"] + cands["decided"]), hide_index=True, use_container_width=True)
    pool = {c["req_id"]: c for c in cands["open"] + cands["decided"]}
    cand_labels = unique_labels({k: f"{pool[k]['where']}: {(pool[k]['text'] or '(no text)')[:80]}" for k in sorted(pool)})
    pick = st.selectbox("Candidate", list(pool), key="cand_pick", format_func=cand_labels.__getitem__)
    cc1, cc2 = st.columns([1, 2])
    cand_status = cc1.selectbox("Decision", STATUSES, index=STATUSES.index(pool[pick]["final_status"]),
                                key=f"cand_final_{pick}")
    cand_note = cc2.text_input("Note (goes into the letter or the questions)", pool[pick]["note"], key=f"cand_note_{pick}")
    if st.button("Save decision on candidate", key=f"cand_save_{pick}", disabled=not reviewer):
        try:
            api.decide(run_id, pick, cand_status, cand_note, reviewer)
            st.rerun()
        except ApiError as exc:
            show_error(exc)
else:
    st.write("None.")
st.subheader(f"Dismissed as not a requirement, but contain shall or must ({len(cands['dismissed_shall'])})")
if not cands["candidates_known"]:
    st.caption("This run has no candidates.json, so dismissed sentences could not be checked.")
elif not cands["dismissed_shall"]:
    st.write("None.")
else:
    st.caption("For an engineer to read. The AI called these not requirements; nothing here is decided or counted.")
    st.dataframe([{"Source": f"{d['doc_id']} p.{d['page']}", "Paragraph": d["paragraph_path"], "Text": d["text"],
                   "Why dismissed": d["reason"]} for d in cands["dismissed_shall"]], hide_index=True,
                 use_container_width=True)
if part := partly_read(health):
    their = "Its" if part.startswith("1 ") else "Their"
    st.caption(f"{part}. {their} other sentences are not listed here; the brief counts them by section.")
# Bulk approval is for spot-checked routine items. Needs-engineer and deviation items are decided one by one.
bulk = [i for i in shown if not i["reviewed"] and i["ai_status"] in BULK_STATUSES]
if bulk:
    batch = hashlib.sha1("|".join(i["req_id"] for i in bulk).encode()).hexdigest()[:10]  # a new set needs a new tick
    confirmed = st.checkbox(f"I checked the {len(bulk)} unreviewed comply items shown; approve them as comply",
                            key=f"cl_approve_confirm_{batch}")
    if st.button(f"Approve all shown ({len(bulk)})", key=f"cl_approve_all_{batch}", disabled=not (reviewer and confirmed)):
        saved = 0
        try:
            for i in bulk:
                api.decide(run_id, i["req_id"], i["ai_status"], "", reviewer)
                saved += 1
        except ApiError as exc:
            st.error(f"Saved {saved} of {len(bulk)}; the rest were not saved. {md(exc)}")
        else:
            st.rerun()

if not shown:
    st.stop()
labels = unique_labels({i["req_id"]: item_label(i) for i in items})  # numbered over the whole bid, so a filter changes none
req_id = st.selectbox("Requirement", [i["req_id"] for i in shown], format_func=labels.__getitem__, key="cl_req")
item = next(i for i in shown if i["req_id"] == req_id)
left, right = st.columns([3, 2])
with left:
    cite = f"{item['doc_id']} p.{item['page']}"
    st.markdown(f"**{md(item['section_number'] or '-')} {md(item['paragraph_path'])}** "
                f"([{md(cite)}]({source_link(run_id, item['req_id'], cite)}))")
    st.caption(f"{item['group']} · {item['category'].replace('_', ' ')} · "
               f"{'mandatory' if item['mandatory'] else 'preferred'}"
               + (f" · from {item['from_addendum']}" if item["from_addendum"] else "")
               + (f" · red flag: {flag_text(item)}" if item["red_flags"] else ""))
    st.markdown(md(item["source_text"]))
    st.markdown(f"**AI status:** {item['ai_status'] or 'not matched'}  \n**Reason:** {md(item['ai_reason'] or '-')}")
    if line := answer_line(key, item):
        st.markdown(line)
    for e in real_first(item["evidence"]):
        st.markdown(evidence_line(e))
    cited = cited_page_pick(item, key=f"cl_ev_{item['req_id']}")
with right:
    default = item["final_status"] or "needs_engineer"
    status = st.selectbox("Final status", STATUSES, index=STATUSES.index(default), key=f"cl_final_{req_id}")
    note = st.text_area("Note (goes into the letter or the questions)", item["note"], key=f"cl_note_{req_id}")
    # The item's id is in the key: a click can only save the item it was shown for.
    if st.button("Approve", key=f"cl_approve_{req_id}", disabled=not reviewer, type="primary"):
        try:
            api.decide(run_id, req_id, status, note, reviewer)
            st.rerun()
        except ApiError as exc:
            show_error(exc)
    if item["reviewed"]:
        st.caption(f"Reviewed by {md(item['reviewer'])}: {item['final_status']}")
show_cited_page(api, run_id, cited, key=f"cl_ev_{item['req_id']}")  # below both columns, at full width
