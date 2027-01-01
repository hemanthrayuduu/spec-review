// Spec Review Copilot's website: the sample review from the files under data/, and visitors' own from the review service.
// Everything from a bid document is put on the page as text, never as HTML.
import { $, bytes, day, h, plural } from "./dom.js";
import { ask, copyLink, isToken, mine, openTry, ownDrafts, reviewAt, service, watch } from "./upload.js";

const STATUS = {
  needs_engineer: { k: "?", name: "Needs an engineer", short: "Needs engineer" },
  deviation: { k: "D", name: "Deviation", short: "Deviation" },
  comply_with_clarification: { k: "R", name: "Comply, with a clarification", short: "Clarify" },
  comply: { k: "C", name: "Comply", short: "Comply" },
  not_applicable: { k: "–", name: "Not applicable", short: "Doesn't apply" },
  not_matched: { k: "?", name: "Not judged", short: "Not judged" },  // the review stopped before it got to this one
};
const ORDER = Object.keys(STATUS);
const CALLS = ["comply", "comply_with_clarification", "deviation", "needs_engineer", "not_applicable"];
const BASIS = { guaranteed: "Guaranteed value", typical: "Typical value, not a guarantee", claim: "A claim, not a guarantee" };
const FLAGS = {
  named_manufacturer: "Names a competitor's product", pilot_testing: "Pilot testing", bond: "Bonds",
  liquidated_damages: "Liquidated damages", domestic_content: "Made-in-America rules", experience_minimum: "Experience minimums",
};
const FILES = {
  "compliance_matrix.xlsx": ["Compliance matrix", "Every requirement with its status, reason and page"],
  "exceptions_and_clarifications.docx": ["Exceptions letter", "The deviations and clarifications, on the company's letterhead"],
  "clarification_questions.md": ["Questions for the owner", "What an engineer needs answered before the bid"],
  "addendum_diff.md": ["What the addendum changed", "The old and new text side by side"],
};
const HERO = [
  { id: "specs#2:g6:r2", why: "The bid wants operating manuals no later than 30 days before startup. This company's terms promise them 4 weeks before startup: two days late." },
  { id: "rfp#8:g1:r2", why: "The bid wants a performance bond for the full contract price. The company can provide one, but only at extra cost, so the price has to be agreed." },
  { id: "specs#7:g7:r2", why: "The bid wants the clarifier drive rated for 20 years at continuous torque. The company's data sheet guarantees exactly that." },
  { id: "specs#8:g15:r2", why: "The bid accepts only rotary lobe or rotary screw blowers. The data sheet gives their noise level but not their type, so an engineer has to check." },
];

const phone = matchMedia("(max-width: 63.99rem)");
const calm = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
/* The part of a scrolling panel that is on the screen now, from the panel's own top; the whole panel while it is still below the fold. */
function onScreen(panel) {
  const r = panel.getBoundingClientRect(), top = Math.max(0, -r.top), bottom = Math.min(panel.clientHeight, innerHeight - r.top);
  return bottom - top > 90 ? [top, bottom] : [0, panel.clientHeight];
}
/* The last lines of a panel can still be below the fold once it has scrolled as far as it goes: then the page moves, by no more than it must. */
function nudge(el) {
  const low = el.getBoundingClientRect().bottom + 16 - innerHeight;
  if (low > 0 && !phone.matches) scrollBy(0, low);
}

// Redrawing a panel replaces its buttons; the keyboard stays on the same one, or on the panel if it is gone.
function redraw(panel, ...kids) {
  const had = panel.contains(document.activeElement) ? document.activeElement : null;
  panel.replaceChildren(...kids.filter(Boolean));
  if (had) ((had.dataset.k && $(`[data-k="${had.dataset.k}"]:not([disabled])`, panel)) || panel).focus({ preventScroll: true });
}
const mark = (status) => h("span", { class: "mark", "data-s": status, "aria-hidden": "true" }, STATUS[status]?.k || "?");
const lower = (w) => (/^[A-Z]{2,}$/.test(w) ? w : w.charAt(0).toLowerCase() + w.slice(1));

function docName(doc) {
  const known = { rfp: "RFP", specs: "Specifications", permit: "Discharge permit" };
  if (known[doc]) return known[doc];
  const words = doc.replace(/[_-]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}
function where(i) {
  const parts = [`${docName(i.doc)} page ${i.page}`];
  if (i.section) parts.push(`section ${i.section}${i.section_title ? ` ${i.section_title.toLowerCase()}` : ""}`);
  if (i.path) parts.push(`paragraph ${i.path}`);
  return parts.join(", ");
}

/* data: a sample is a folder of this site, and a visitor's review comes from the service (reviewAt in upload.js) */
const sample = (slug) => ({ key: slug, base: `data/${encodeURIComponent(slug)}/`, route: `#/review/${slug}`, live: false });
const cache = new Map();
async function load(from) {
  if (!cache.has(from.key)) {
    cache.set(from.key, fetch(`${from.base}review.json`).then(async (r) => {
      if (!r.ok) throw Object.assign(new Error(`HTTP ${r.status}`), { status: r.status, said: from.live && (await r.json().catch(() => null))?.detail });
      return r.json();
    }).then((d) => {
      d.from = from;
      for (const p of d.pages) p.href = from.base + p.src;
      for (const i of d.items) i.status ||= "not_matched";
      d.byId = new Map(d.items.map((i) => [i.id, i]));
      d.pageOf = new Map(d.pages.map((p) => [`${p.doc} ${p.page}`, p]));
      d.sorted = [...d.items].sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status)
        || a.doc.localeCompare(b.doc) || a.page - b.page || (a.path || "").localeCompare(b.path || "", undefined, { numeric: true }));
      return d;
    }).catch((e) => { cache.delete(from.key); throw e; }));
  }
  return cache.get(from.key);
}

/* the visitor's own decisions: this browser only */
function decisions(name) {
  const key = `spec-review:${name}`;
  let all = {};
  try { all = JSON.parse(localStorage.getItem(key)) || {}; } catch { /* private window: keep them in memory */ }
  const save = () => { try { localStorage.setItem(key, JSON.stringify(all)); } catch { /* in memory only */ } };
  return {
    get: (id) => all[id],
    count: () => Object.values(all).filter((d) => d.s).length,
    set(id, patch) { all[id] = { ...all[id], ...patch }; if (!all[id].s && !all[id].n) delete all[id]; save(); },
    clear() { const before = all; all = {}; save(); return () => { all = before; save(); }; },
  };
}

/* the cited page, with the requirement's line boxed */
function leaf(page, item, { fresh, eager } = {}) {
  const el = h("div", { class: "leaf", style: `aspect-ratio:${page.w}/${page.h}` },
    h("img", { src: page.href, alt: `${docName(page.doc)} page ${page.page}`, width: page.w, height: page.h, loading: eager ? "eager" : "lazy", decoding: "async",
      onerror: (e) => e.target.replaceWith(h("p", { class: "no-image" }, "This page didn't load. Reload to try again.")) }));
  if (item?.box) {
    const [x, y, w, hh] = item.box;
    el.append(h("div", { class: fresh && !calm() ? "box fresh" : "box", style: `left:${x - 1}%;top:${y - 0.4}%;width:${w + 2.2}%;height:${hh + 0.8}%` }),
      h("span", { class: "margin-mark", "data-s": item.status, "aria-hidden": "true", style: `left:${Math.max(3.4, x - 4)}%;top:${y + hh / 2}%;color:var(--s);background:var(--s-bg)` }, STATUS[item.status]?.k));
  }
  return el;
}

/* home */
let heroAt = 0;
async function renderHome() {
  let data;
  try { data = await load(sample("lakeview")); } catch { return; }  // the words on the page still stand
  const c = data.counts;
  $("#facts").replaceChildren(
    h("li", {}, "listed ", h("b", {}, String(data.total)), " requirements, each quoted with its page;"),
    h("li", {}, "flagged ", h("b", {}, String(c.deviation || 0)), " places where the bid asks for more than the company promises;"),
    h("li", {}, "marked ", h("b", {}, String(c.needs_engineer || 0)), " for an engineer, saying what is missing for each;"),
    h("li", {}, "drafted the compliance matrix, the exceptions letter, the questions for the owner, and the marked-up specifications."));
  const picks = HERO.map((x) => ({ ...x, item: data.byId.get(x.id) })).filter((x) => x.item?.box);
  if (!picks.length) return;
  const show = (fresh) => {
    const { item, why } = picks[heroAt % picks.length];
    const page = data.pageOf.get(`${item.doc} ${item.page}`);
    const [, y, , hh] = item.box;
    const A = 8.5 / 4.3, tall = (page.h / page.w) * A * 100;  // the page's height in percent of the crop's
    const top = Math.min(0, Math.max(100 - tall, 50 - ((y + hh / 2) / 100) * tall));
    const sheet = leaf(page, item, { fresh, eager: true });
    sheet.style.cssText += `top:${top}%;height:${tall}%`;
    $("#find-crop").replaceChildren(sheet);
    $("#find-status").replaceChildren(mark(item.status), STATUS[item.status].name);
    $("#find-why").textContent = why;
    $("#find-where").textContent = where(item);
  };
  show(false);
  $("#find-next").onclick = () => { heroAt += 1; show(true); };
}

/* the review desk */
const PARTS = ["Our equipment", "Other sections", "Project rules", "Bid and contract"];  // models.BidPart
const desks = new Map();
function desk(data) {
  const calls = decisions(data.from.key);
  const state = { statuses: new Set(), group: "", mandatory: false, flagged: false, q: "", at: null, big: phone.matches };
  const el = h("div", { class: "desk" });
  const listEl = h("ol", { class: "list", "aria-label": "Requirements" });
  const countEl = h("p", { class: "count", "aria-live": "polite", tabindex: "-1" });
  const sheetEl = h("section", { class: "sheet", "aria-label": "The page", tabindex: "-1" });
  const verdictEl = h("section", { class: "verdict", "aria-label": "The verdict", tabindex: "-1" });
  const said = h("p", { class: "sr", "aria-live": "polite" });  // tells a screen reader which item J, K or Next opened
  // The list opens on the company's equipment. A review without parts (an older one, or a bid where no section is
  // recognizably the company's) keeps one list.
  const inPart = (p) => (p ? data.items.filter((i) => i.part === p) : data.items);
  const parts = data.items.some((i) => i.part) ? PARTS.filter((p) => inPart(p).length) : [];
  state.part = parts.includes(PARTS[0]) ? PARTS[0] : "";
  const partSel = parts.length ? h("select", { "aria-label": "Part of the bid", onchange: (e) => { state.part = e.target.value; refresh(false); } },
    parts.map((p) => h("option", { value: p }, `${p} (${inPart(p).length})`)), h("option", { value: "" }, `The whole bid (${data.total})`)) : null;
  if (partSel) partSel.value = state.part;
  const restEl = h("p", { class: "count" });
  const flagBox = data.items.some((i) => i.flags?.length) ? h("input", { type: "checkbox", onchange: (e) => { state.flagged = e.target.checked; refresh(true); } }) : null;
  const flagsElsewhere = () => (state.part ? data.items.filter((i) => i.part !== state.part && i.flags?.length).length : 0);
  const flagCount = (n) => `${n} red flag${n === 1 ? "" : "s"}`;

  const chips = ORDER.filter((s) => data.counts[s]).map((s) => h("button", {
    type: "button", class: "chip", "data-s": s, "aria-pressed": "false",
    onclick: (e) => {
      const on = !state.statuses.has(s);
      state.statuses[on ? "add" : "delete"](s);
      e.currentTarget.setAttribute("aria-pressed", String(on));
      refresh(true);
    },
  }, mark(s), STATUS[s].short, h("span", { class: "n" })));
  const groups = [...new Set(data.items.map((i) => i.group))].sort();
  const search = h("input", { type: "search", placeholder: "Search the requirements", "aria-label": "Search the requirements", oninput: (e) => { state.q = e.target.value.trim().toLowerCase(); refresh(true); } });
  const queueTitle = h("summary", {}, "All requirements and filters");
  const queue = h("details", { class: partSel ? "queue parts" : "queue", "aria-label": "Queue" }, queueTitle,
    h("div", { class: "filters" },
      partSel,
      h("div", { class: "chips", role: "group", "aria-label": "Show" }, chips),
      h("div", { class: "row2" }, search,
        h("select", { "aria-label": "Topic", onchange: (e) => { state.group = e.target.value; refresh(true); } },
          h("option", { value: "" }, "All topics"), groups.map((g) => h("option", { value: g }, g)))),
      h("label", { class: "check" }, h("input", { type: "checkbox", onchange: (e) => { state.mandatory = e.target.checked; refresh(true); } }), "Mandatory only"),
      flagBox && h("label", { class: "check" }, flagBox, "Red flags only"),
      countEl, partSel && restEl),
    listEl);
  // Wide screens show the queue beside the page; on a phone it folds away once an item is picked.
  const fit = () => { queue.open = !phone.matches; };
  phone.addEventListener("change", fit);
  fit();
  el.append(queue, sheetEl, verdictEl, said);

  let shown = [], undo = null;
  const text = (i) => `${i.text} ${i.section || ""} ${i.path || ""} ${i.reason || ""}`.toLowerCase();
  function refresh(keep) {
    for (const c of chips) {
      const n = inPart(state.part).filter((i) => i.status === c.dataset.s).length;
      $(".n", c).textContent = String(n);
      c.hidden = !n && !state.statuses.has(c.dataset.s);
    }
    shown = data.sorted.filter((i) => (!state.part || i.part === state.part) && (!state.statuses.size || state.statuses.has(i.status)) && (!state.group || i.group === state.group)
      && (!state.mandatory || i.mandatory) && (!state.flagged || i.flags?.length) && (!state.q || text(i).includes(state.q)));
    listEl.replaceChildren(...shown.map((i) => h("li", {}, h("button", { type: "button", "data-s": i.status, "data-id": i.id, onclick: () => { open(i.id, true); if (phone.matches) { queue.open = false; el.scrollIntoView({ block: "start" }); } } },
      mark(i.status), h("span", { class: "where" }, i.path || i.section || `Page ${i.page}`),
      h("span", { class: "snip" }, i.text), i.flags?.length ? h("span", { class: "flag" }, "Red flag") : null, h("span", { class: "done", hidden: true })))));
    if (!shown.length) listEl.append(h("li", { class: "count", style: "padding:0.8rem" }, "Nothing matches. Clear a filter to see more."));
    count();
    paintList();
    drawRest();
    if (shown.length && (!keep || !shown.some((i) => i.id === state.at))) open(shown[0].id, false);
    else drawVerdict();  // the same item is now another one of how many
  }
  function count() {
    const n = calls.count();
    const elsewhere = flagsElsewhere();  // on a phone this folded line is all that shows
    queueTitle.textContent = shown.length === data.total ? `All ${data.total} requirements and filters`
      : `${shown.length} of ${data.total} requirements shown${elsewhere ? `, ${flagCount(elsewhere)} in the other parts` : ""}`;
    const button = (text, act) => h("button", { type: "button", class: "plain small-button", "data-k": "clear", onclick: () => { act(); count(); paintList(); drawVerdict(); } }, text);
    redraw(countEl, `${shown.length} of ${data.total} shown. `,
      n ? `You decided ${n}. ` : null, n ? button("Clear", () => { undo = calls.clear(); }) : null,
      !n && undo ? "Your decisions are cleared. " : null, !n && undo ? button("Undo", () => { undo(); undo = null; }) : null);
  }
  /* what the picked part leaves out, so nothing seems to be missing */
  function drawRest() {
    if (!partSel) return;
    const rest = state.part ? data.items.filter((i) => i.part !== state.part) : [], flags = flagsElsewhere();
    const maybe = state.part === PARTS[0] ? data.maybe_ours || [] : [];
    const button = (k, text, flagged) => h("button", { type: "button", class: "plain small-button", "data-k": k, onclick: () => {
      state.part = partSel.value = "";
      if (flagged) state.flagged = flagBox.checked = true;
      refresh(!flagged);
      partSel.focus();
    } }, text);
    redraw(restEl, rest.length ? `${rest.length} more ${rest.length === 1 ? "is" : "are"} in the other parts of the bid${flags ? `, ${flags} with a red flag` : ""}. ` : null,
      maybe.length ? `Under Other sections is water equipment that may also be yours: ${maybe.join(", ")}. ` : null,
      rest.length ? button("whole", "Show the whole bid", false) : null, " ", flags ? button("flags", "Show the red flags", true) : null);
    restEl.hidden = !rest.length;
  }
  function paintList() {
    for (const b of listEl.querySelectorAll("button[data-id]")) {
      const id = b.dataset.id, d = calls.get(id), done = $(".done", b);
      if (id === state.at) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
      done.hidden = !d?.s;
      if (d?.s) done.textContent = `You: ${STATUS[d.s].name}`;
    }
  }

  function open(id, fresh) {
    const item = data.byId.get(id);
    if (!item) return;
    state.at = id;
    history.replaceState(null, "", `${data.from.route}/${encodeURIComponent(id)}`);
    paintList();
    const row = $(`button[data-id="${CSS.escape(id)}"]`, listEl);
    if (row) {
      const [from, to] = onScreen(listEl), top = row.offsetTop - listEl.scrollTop, bottom = top + row.offsetHeight;
      if (top < from) listEl.scrollTop -= from - top; else if (bottom > to - 16) listEl.scrollTop += bottom - to + 16;
      nudge(row);
    }
    drawSheet(item, fresh);
    drawVerdict();
    const next = shown[shown.findIndex((i) => i.id === id) + 1], p = next && data.pageOf.get(`${next.doc} ${next.page}`);
    if (p) new Image().src = p.href;
  }
  function step(by) {
    const n = shown.findIndex((i) => i.id === state.at) + by;
    if (n < 0 || n >= shown.length) return;
    const inList = listEl.contains(document.activeElement), item = shown[n];
    open(item.id, true);
    if (inList) $(`button[data-id="${CSS.escape(item.id)}"]`, listEl)?.focus({ preventScroll: true });
    said.textContent = `${n + 1} of ${shown.length}. ${STATUS[item.status].name}. ${item.text}`;
  }

  function drawSheet(item, fresh) {
    const page = data.pageOf.get(`${item.doc} ${item.page}`);
    const win = h("div", { class: state.big ? "window big" : "window", tabindex: "0", "aria-label": "The cited page" });
    if (page) {
      const sheet = leaf(page, item, { fresh, eager: true });
      win.append(sheet);
      requestAnimationFrame(() => {
        const box = $(".box", sheet);
        if (box) {
          const [from, to] = onScreen(win);
          win.scrollTop = box.offsetTop + box.offsetHeight / 2 - (from + to) / 2;
          win.scrollLeft = Math.max(0, box.offsetLeft - 40);
          nudge(box);
        }
      });
    } else win.append(h("p", {}, "This page has no picture here."));
    redraw(sheetEl,
      h("div", { class: "sheet-bar" }, h("p", {}, `${docName(item.doc)}, page ${item.page}`),
        h("button", { type: "button", class: "plain", "data-k": "zoom", onclick: () => { state.big = !state.big; drawSheet(item, false); } }, state.big ? "Fit the page" : "Zoom in")),
      win);
  }

  function drawVerdict() {
    const item = data.byId.get(state.at);
    if (!item) return;
    const s = item.status, mineNow = calls.get(item.id) || {};
    const conf = item.confidence == null ? null : item.confidence >= 0.9 ? "high" : item.confidence >= 0.7 ? "medium" : "low";
    const at = shown.findIndex((i) => i.id === item.id);
    const pager = h("div", { class: "pager" },
      h("button", { type: "button", class: "plain", "data-k": "prev", disabled: at <= 0, onclick: () => step(-1) }, "Previous"),
      h("span", {}, at < 0 ? "" : `${at + 1} of ${shown.length}`),
      h("button", { type: "button", class: "plain", "data-k": "next", disabled: at < 0 || at >= shown.length - 1, onclick: () => step(1) }, "Next"));
    redraw(verdictEl, pager,
      h("div", { class: "verdict-head", "data-s": s },
        h("h2", { class: "title" }, mark(s), STATUS[s].name),
        conf && h("p", { class: "place" }, `The copilot's confidence is ${conf} (${item.confidence.toFixed(2)})`)),
      h("div", { "data-s": s }, h("h3", {}, "The bid says"), h("p", { class: "said" }, item.text),
        h("p", { class: "place" }, `${where(item)}.${item.mandatory ? " Mandatory." : " Preferred, not mandatory."}${item.addendum ? ` Changed by ${item.addendum}.` : ""}`)),
      h("div", {}, h("h3", {}, "Why"), h("p", {}, item.reason || "No reason was recorded.")),
      item.evidence.length ? h("div", {}, h("h3", {}, item.evidence.length > 1 ? "Evidence" : "The evidence"),
        h("ul", { class: "evidence" }, item.evidence.map((e) => h("li", {},
          h("p", {}, e.basis && h("span", { class: "basis" }, `${BASIS[e.basis] || e.basis}. `), e.claim),
          e.quote && h("p", {}, h("q", {}, e.quote)), h("p", { class: "from" }, e.source))))) : null,
      h("div", { class: "call" }, h("h3", {}, "Your call"),
        h("div", { class: "calls" }, CALLS.map((c, n) => h("button", {
          type: "button", "data-s": c, "data-k": c, "aria-pressed": String(mineNow.s === c),
          onclick: () => decide(c),
        }, mark(c), STATUS[c].name, h("span", { class: "key", "aria-hidden": "true" }, String(n + 1))))),
        h("textarea", { "aria-label": "Note", placeholder: "A note for the letter (optional)", maxlength: "2000", oninput: (e) => { calls.set(item.id, { n: e.target.value }); } }, mineNow.n || ""),
        h("p", { class: "small" }, data.from.live ? "Kept in this browser. Under Drafts you can write the letter with your calls." : mineNow.s ? "Kept in this browser only." : "In the product this goes into the letter. Here it stays in your browser.")));
  }
  function decide(c) {
    const now = calls.get(state.at)?.s;
    undo = null;
    calls.set(state.at, { s: now === c ? null : c });
    count(); paintList(); drawVerdict();
  }

  function keys(e) {
    if (e.metaKey || e.ctrlKey || e.altKey || $("#keys").open) return;
    const typing = /^(input|textarea|select)$/i.test(e.target.tagName) && e.target.type !== "checkbox";
    if (typing) { if (e.key === "Escape") e.target.blur(); return; }
    const k = e.key, inList = listEl.contains(e.target);  // elsewhere the arrows scroll, as they should
    if (k === "j" || (inList && k === "ArrowDown")) { e.preventDefault(); step(1); }
    else if (k === "k" || (inList && k === "ArrowUp")) { e.preventDefault(); step(-1); }
    else if (k >= "1" && k <= "5") decide(CALLS[Number(k) - 1]);
    else if (k === "/") { e.preventDefault(); search.focus(); }
    else if (k === "?") $("#keys").showModal();
  }
  const goTo = (id) => {  // a link can point into another part
    const item = data.byId.get(id);
    if (state.part && item && item.part !== state.part) state.part = partSel.value = item.part || "";
  };
  return { el, calls, open: (id) => { goTo(id); refresh(false); if (id && data.byId.has(id)) open(id, false); }, keys };
}

/* the brief */
const DATE = /[A-Z][a-z]+ \d{1,2}, \d{4}(?: at \d{1,2}:\d{2} [AP]M)?/;
function brief(data) {
  const b = data.brief, cite = (x) => h("span", { class: "cite" }, ` (${docName(x.doc)}, page ${x.page})`);
  const due = b.deadlines.filter((d) => /due date/i.test(d.text) && DATE.test(d.text));
  const live = due.find((d) => !d.replaced_by && /revis|extend|chang/i.test(d.text)) || due.find((d) => !d.replaced_by) || due[0];
  const old = live && due.find((d) => d.replaced_by);
  const flags = new Map();
  for (const f of b.red_flags) flags.set(f.flag, [...(flags.get(f.flag) || []), f]);
  return h("div", { class: "pages" },
    live && h("p", { class: "due" }, `Proposals are due ${live.text.match(DATE)[0]}.`,
      old && ` ${old.replaced_by} moved it from ${old.text.match(DATE)[0].replace(/ at .*/, "")}.`),
    b.addenda.length ? h("section", {}, h("h2", {}, "What the addendum changed"), h("ul", {}, b.addenda.map((a) => h("li", {}, addendum(a.text), cite(a))))) : null,
    h("section", {}, h("h2", {}, "Red flags"), [...flags].map(([k, rows]) => h("div", {}, h("h3", { style: "margin-top:1rem" }, FLAGS[k] || k),
      h("ul", {}, rows.map((r) => h("li", {}, r.text, cite(r))))))),
    h("section", {}, h("h2", {}, "Forms to hand in"), h("ul", {}, b.forms.map((f) => h("li", {}, f.text, cite(f))))),
    b.permit_limits.length ? h("section", {}, h("h2", {}, "Discharge permit limits"), h("div", { class: "scroll" },
      h("table", {}, h("tbody", {}, b.permit_limits.map((p) => h("tr", {}, h("th", { scope: "row" }, p.parameter),
        h("td", {}, p.value == null ? "Report" : `${p.value} ${p.unit || ""}`), h("td", { class: "cite" }, `${docName(p.doc)}, page ${p.page}`)))))),
      b.permit_unread?.length ? h("p", { class: "cite" }, `Rows to check by hand: ${b.permit_unread.join("; ")}`) : null) : null,
    h("section", {}, h("h2", {}, "Other dates"), h("ul", {}, b.deadlines.filter((d) => d !== live && d !== old).map((d) => h("li", {}, d.text, cite(d))))),
    h("section", {}, h("h2", {}, `The ${plural(b.sections.length, "section")} that matter`), sectionList(b.sections)),
    b.partly_read?.length ? h("section", {}, h("h2", {}, "Sections it read in part"),
      h("p", {}, "They are about something else, so it read only the paragraphs that name this company's equipment. Open the section if you want to check the rest."),
      sectionList(b.partly_read, (s) => `, ${s.read.toLocaleString("en-US")} of ${(s.read + s.left).toLocaleString("en-US")} sentences read`)) : null,
    b.left_out?.length ? h("section", {}, h("h2", {}, "Sections it left out"),
      h("p", {}, "They have nothing to do with this company's equipment, so they were not read for requirements."), sectionList(b.left_out)) : null,
    data.open_candidates.length ? h("section", {}, h("h2", {}, "Sentences it could not settle"), h("ul", {}, data.open_candidates.map((c) => h("li", {}, c.text || c.reason)))) : null,
    data.dismissed?.length ? h("section", {}, h("h2", {}, "Sentences it set aside"),
      h("p", {}, "They say shall or must, but the copilot didn't read them as requirements. Check that you agree."),
      h("ul", {}, data.dismissed.map((d) => h("li", {}, d.text, cite(d), d.reason && ` ${d.reason}`)))) : null);
}

const sectionList = (sections, more = () => "") => h("ul", {}, sections.map((s) => h("li", {}, `${s.number ? `${s.number} ` : ""}${s.title}`,
  h("span", { class: "cite" }, ` (${docName(s.doc)}, ${s.pages[0] === s.pages[1] ? `page ${s.pages[0]}` : `pages ${s.pages[0]} to ${s.pages[1]}`})`), more(s))));

/* what the review could not cover, above everything else in it */
function gapsNote(data) {
  if (!data.gaps?.length) return null;
  return h("details", { class: "gaps", open: !data.items.length }, h("summary", {}, `${plural(data.gaps.length, "thing")} this review could not cover`),
    h("ul", {}, data.gaps.map((g) => h("li", {}, g))));
}

function addendum(text) {
  const t = text.replace(/^Addendum \d+:\s*/i, "");
  const cap = (x) => x.charAt(0).toUpperCase() + x.slice(1);
  let m;
  if ((m = t.match(/^revise date:\s*(.*)$/i))) return `The due date is now ${m[1]}`;
  if ((m = t.match(/^replace paragraph (\S+) in ([\d ]+?):\s*(.*)$/i))) return `Paragraph ${m[1]} of section ${m[2]} now reads: ${m[3]}`;
  if ((m = t.match(/^check manually\s*[-–]\s*(.*)$/i))) return `To check by hand: ${cap(m[1])}`;
  return cap(t);
}

/* the drafted files */
function fileRows(files, base) {
  return h("ul", { class: "files" }, files.map((o) => {
    const name = o.file.split("/").pop();
    const [title, what] = FILES[name] || (name.endsWith("_marked.pdf") ? [`Marked-up ${lower(docName(name.replace("_marked.pdf", "")))}`, "The verdicts written into the margins as C, R and D notes"] : [name, ""]);
    return h("li", {}, h("a", { href: base + o.file, download: name }, `${title} (${name.split(".").pop().toUpperCase()}, ${bytes(o.bytes)})`), what && h("span", {}, what));
  }));
}
function drafts(data, calls) {
  return h("div", { class: "pages" },
    h("section", {}, h("h2", {}, "The drafts"),
      h("p", {}, "Written from the copilot's statuses, so each one is marked DRAFT until an engineer has decided every item."),
      fileRows(data.outputs, data.from.base)),
    data.from.live && data.items.length ? ownDrafts(data, calls.get, fileRows) : null);
}

/* routes */
let onKeys = null, visit = 0;
const settled = new Map();  // visitors' reviews known to be done: they don't change any more
const plainText = (s) => { try { return decodeURIComponent(s); } catch { return s; } };  // a mangled link still opens
async function route() {
  const here = ++visit, still = () => here === visit;
  const seg = location.hash.replace(/^#\/?/, "").split("/").map(plainText), live = seg[0] === "r";
  const view = live ? "review" : ["review", "try", "accuracy", "how"].includes(seg[0]) ? seg[0] : "home";
  for (const v of document.querySelectorAll(".view")) v.hidden = v.dataset.view !== view;
  const nav = live ? "try" : view;
  for (const a of document.querySelectorAll("[data-nav]")) a.dataset.nav === nav ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current");
  onKeys = null;
  if (view === "home") { document.title = "Spec Review Copilot"; renderHome(); return; }
  if (view !== "review") {
    document.title = `${$(`[data-view="${view}"] h1`).textContent}, Spec Review Copilot`;
    if (view === "try") openTry();
    return;
  }
  if (live) await openVisitors(seg, still); else await openReview(sample(seg[1] || "lakeview"), seg, still);
}

const body = $("#rv-body");
function head(title, about, tabs = []) {
  document.title = `${title}, Spec Review Copilot`;
  $("#rv-title").textContent = title;
  $("#rv-about").replaceChildren(...[about].flat().filter(Boolean));
  $("#rv-tabs").replaceChildren(...tabs);
}
function nothing(title, ...words) {
  head(title, "");
  body.replaceChildren(h("p", { class: "loading" }, words));
}

/* a visitor's own review: the steps while it runs, then the same desk as the sample */
async function openVisitors(seg, still) {
  const token = seg[1], again = () => { if (still()) route(); };
  const gone = () => { if (isToken(token)) mine().drop(token); nothing("No review here", "There is no review at this address. Reviews are deleted after 7 days. ", h("a", { href: "#/try" }, "Review your own bid"), "."); };
  if (!isToken(token)) return gone();
  let status = settled.get(token);
  if (!status) {
    nothing("Your review", "Opening the review. The service may have to wake up first.");
    try { status = await ask(`/reviews/${token}`); } catch (e) {
      if (!still()) return;
      if (e.status === 404) return gone();
      return nothing("Your review", e.message, " ", h("a", { href: location.hash, onclick: again }, "Try again"), ".");
    }
    if (!still()) return;
  }
  if (status.state !== "done") {
    head(status.title, `${status.files.join(", ")}. ${plural(status.pages, "page")}.`);
    watch(body, token, status, { here: still, done: again, told: (word) => { document.title = `${word}: ${status.title}`; } });
    return;
  }
  settled.set(token, status);
  await openReview(reviewAt(await service(), token), seg, still, status.expires);
}

async function openReview(from, seg, still, expires) {
  const tab = ["brief", "drafts"].includes(seg[2]) ? seg[2] : "review";
  let data;
  try { data = await load(from); } catch (e) {
    if (!still()) return;
    if (e.status === 404 && !from.live) nothing("No review here", "There is no review at this address. ", h("a", { href: "#/review/lakeview" }, "Open the Lakeview review"), ".");
    else nothing("This review didn't load", e.said || "Check your connection.", " ", h("a", { href: location.hash, onclick: () => route() }, "Try again"), ".");
    return;
  }
  if (!still()) return;  // the visitor went elsewhere while it loaded
  const tabs = [["review", "Requirements", from.route], ["brief", "Brief", `${from.route}/brief`], ["drafts", "Drafts", `${from.route}/drafts`]];
  head(data.title, [`${data.about} Reviewed for ${data.company || "a fictional manufacturer"} on ${new Date(`${data.run_date}T12:00`).toLocaleDateString(undefined, { dateStyle: "long" })}.${expires ? ` It is deleted on ${day(expires)}. ` : ""}`, expires && copyLink()],
    tabs.map(([k, label, href]) => h("a", { href, "aria-current": k === tab ? "page" : null }, label)));
  if (!desks.has(from.key)) desks.set(from.key, desk(data));
  const d = desks.get(from.key), show = (...els) => body.replaceChildren(...els.filter(Boolean));
  if (tab === "brief") { show(gapsNote(data), brief(data)); return; }
  if (tab === "drafts") { show(drafts(data, d.calls)); return; }
  if (!data.items.length) { show(gapsNote(data), h("p", { class: "loading" }, "There is nothing to review here. ", h("a", { href: `${from.route}/brief` }, "The brief"), " shows the sections it found.")); return; }
  show(gapsNote(data), d.el);
  d.open(seg[2]);
  onKeys = d.keys;
}
addEventListener("hashchange", () => { route(); $("#main").focus({ preventScroll: true }); scrollTo(0, 0); });
addEventListener("keydown", (e) => onKeys?.(e));
$(".skip").addEventListener("click", (e) => { e.preventDefault(); $("#main").focus(); $("#main").scrollIntoView(); });  // the address bar holds the route

/* theme: follows the system until the visitor picks one */
const root = document.documentElement, themeBtn = $("#theme");
const isDark = () => (root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches);
const label = () => { themeBtn.textContent = isDark() ? "Light" : "Dark"; };
try { const t = localStorage.getItem("spec-review:theme"); if (t) root.dataset.theme = t; } catch { /* follow the system */ }
themeBtn.addEventListener("click", () => {
  root.dataset.theme = isDark() ? "light" : "dark";
  try { localStorage.setItem("spec-review:theme", root.dataset.theme); } catch { /* this visit only */ }
  label();
});
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", label);
label();
route();
