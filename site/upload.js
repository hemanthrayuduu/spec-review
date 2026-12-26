// Review your own bid: choose the files, send them to the review service, and watch until the review is done.
// The rules come first as plain functions, so tests/site/upload.test.mjs can check them without a browser.
import { $, bytes, clock, day, h, plural } from "./dom.js";

// The engine's steps, in order: STEPS in spec_review/public/work.py.
export const STEPS = ["Reading the pages", "Finding the sections", "Listing every requirement", "Building the brief",
  "Checking each requirement against the product data", "Drafting the outputs"];
const SAMPLE = ["rfp.pdf", "specs.pdf", "addendum_1.pdf"];  // under data/try/, written by scripts/make_try_files.py
const MINE = "spec-review:mine";
const UNCONFIRMED = 60 * 60e3;  // how long to remember an upload whose answer was lost
const HANDING_OVER = 10 * 60e3;  // and how long to keep looking for it by itself
const ASK_EVERY = 5e3, ASK_HIDDEN = 30e3;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

/* A review's address: 128 random bits. This browser makes it up, so it can find the review again when the connection drops. */
export const newToken = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
export const isToken = (text) => typeof text === "string" && /^[0-9a-f]{32}$/.test(text);

/* What is wrong with these files, in one sentence, or null. The service checks again, and it counts the pages. */
export function problem(files, limits) {
  const odd = files.find((f) => !/\.pdf$/i.test(f.name)), empty = files.find((f) => !f.size);
  if (odd) return `${odd.name} isn't a PDF.`;
  if (empty) return `${empty.name} is empty.`;
  if (files.length > limits.files) return `These are ${files.length} files, and a review takes at most ${limits.files}.`;
  const total = files.reduce((sum, f) => sum + f.size, 0) / 1e6, most = limits.upload_mb;
  if (total <= most) return null;
  return total.toFixed(1) > most ? `These files are ${total.toFixed(1)} MB together, and a review takes at most ${most} MB.` : `These files are just over ${most} MB together, the most a review takes.`;
}

/* What a waiting visitor reads: a line for the page and a short one for the browser tab. */
export function news(s) {
  if (s.state === "failed") return { line: s.message || "This review stopped before it was finished.", tab: "Not finished" };
  if (s.state === "queued") return s.ahead ? { line: `Waiting for ${plural(s.ahead, "other review")} to finish first`, tab: "Waiting" } : { line: "Your review is about to start", tab: "Starting" };
  const counted = s.checked != null && s.requirements > 0;
  return { line: counted ? `${s.step}: ${s.checked} of ${s.requirements}` : s.step,
    tab: counted ? `${s.checked} of ${s.requirements} checked` : `Step ${Math.min(s.steps_done + 1, STEPS.length)} of ${STEPS.length}` };
}

/* The reviews this browser started, until they are deleted. One without expires is an upload whose answer was lost. */
export function mine(store = browserStore()) {
  const read = () => {
    try { const all = JSON.parse(store.getItem(MINE)); return Array.isArray(all) ? all.filter((r) => isToken(r?.token)) : []; } catch { return []; }
  };
  const write = (all) => { try { store.setItem(MINE, JSON.stringify(all)); } catch { /* nothing is kept here: the address still opens the review */ } };
  const forget = (token) => { try { store.removeItem(`spec-review:r:${token}`); } catch { /* nothing was kept */ } };
  const until = (r) => (r.expires ? Date.parse(r.expires) : Date.parse(r.created) + UNCONFIRMED);
  return {
    all(now = Date.now()) {
      const all = read(), kept = all.filter((r) => now < until(r));
      if (kept.length < all.length) { all.filter((r) => !kept.includes(r)).forEach((r) => forget(r.token)); write(kept); }
      return kept.sort((a, b) => Date.parse(b.created) - Date.parse(a.created));
    },
    put(review) { write([review, ...read().filter((r) => r.token !== review.token)]); },
    drop(token) { forget(token); write(read().filter((r) => r.token !== token)); },
  };
}
function browserStore() { try { return localStorage; } catch { return null; } }

/* The visitor's calls on this review, as the service takes them. A note without a call stays here. */
export const decisionsToSend = (get, items, most) => items.map((i) => [i.id, get(i.id)]).filter(([, d]) => d?.s)
  .map(([id, d]) => ({ id, status: d.s, note: Array.from(d.n || "").slice(0, most).join("") }));

export const reviewAt = (api, token) => ({ key: `r:${token}`, base: `${api}/reviews/${token}/`, route: `#/r/${token}`, live: true, token });

/* The connection dropped before the answer came, but the review may have started. Look for it: for some minutes when every file had
   been sent, because the service may still be waking up, and only for a moment when not. */
export async function tookIt(look, sent, pause = sleep) {
  for (const seconds of sent ? [0, 3, 5, 8, 12, 17, 25, 30, 40] : [0, 3, 5]) {
    if (seconds) await pause(seconds * 1e3);
    const status = await look();
    if (status) return status;
  }
  return null;
}

/* ---- the review service ---- */

/* An answer in words a visitor can read. said: they are the service's own, so it is certain what happened. */
class Trouble extends Error {
  constructor(message, status = 0, said = false) { super(message); Object.assign(this, { status, said }); }
}
const NO_ANSWER = "The review service can't be reached. Check your connection, or try again in a few minutes.";

let address = null;
export async function service() {
  if (address === null) {
    let config;
    try { config = await (await fetch("config.json", { cache: "no-cache" })).json(); } catch { throw new Trouble(NO_ANSWER); }
    address = String(config.api || "").replace(/\/$/, "");
  }
  if (!address) throw new Trouble("This copy of the site has no review service behind it, so it can't take uploads.", 0, true);
  return address;
}
function answer(status, text) {
  let body = null;
  try { body = JSON.parse(text); } catch { /* not the service's own answer */ }
  if (status >= 200 && status < 300 && body) return body;
  throw typeof body?.detail === "string" ? new Trouble(body.detail, status, true) : new Trouble(NO_ANSWER, status);
}
export async function ask(path, options) {
  const base = await service();
  let status, text;
  try { const r = await fetch(base + path, options); [status, text] = [r.status, await r.text()]; } catch { throw new Trouble(NO_ANSWER); }
  return answer(status, text);
}
function send(url, form, onSent) {  // fetch can't tell how much has been sent
  return new Promise((done, failed) => {
    const x = new XMLHttpRequest();
    x.open("POST", url);
    x.upload.onprogress = (e) => { if (e.lengthComputable) onSent(e.loaded / e.total); };
    x.upload.onload = () => onSent(1);
    x.onload = () => { try { done(answer(x.status, x.responseText)); } catch (e) { failed(e); } };
    x.onerror = x.onabort = x.ontimeout = () => failed(new Trouble(NO_ANSWER));
    x.send(form);
  });
}

/* ---- the upload page ---- */

const up = { files: [], limits: null, asking: null, sending: false, wired: false };

function say(text, { bad = false, part = null } = {}) {
  const el = $("#up-say");
  el.className = bad ? "up-say bad" : "up-say";
  el.textContent = text || "";
  $("#up-bar").hidden = part == null;
  if (part != null) $("#up-bar").value = part;
}
function drawForm() {
  $("#up-chosen").replaceChildren(...up.files.map((f) => h("li", {}, h("span", { class: "name" }, f.name), h("span", { class: "size" }, bytes(f.size)),
    h("button", { type: "button", class: "plain small-button", "aria-label": `Remove ${f.name}`, onclick: () => { up.files = up.files.filter((x) => x !== f); drawForm(); $("#up-files").focus(); } }, "Remove"))));
  const wrong = up.limits && problem(up.files, up.limits);
  say(wrong || (up.limits?.open === false ? up.limits.message : ""), { bad: Boolean(wrong) });
}
function add(files) {
  const has = (f) => up.files.some((x) => x.name === f.name && x.size === f.size);
  up.files.push(...[...files].filter((f) => !has(f)));
  drawForm();
}
function lock(on) {
  up.sending = on;
  $("#up-fields").disabled = on;
}
/* The limits as they are for this visitor now. Asking also wakes the service, which sleeps when nobody uses it. */
function askLimits() {
  up.asking ||= ask("/limits").then((l) => {
    up.limits = l;
    $("#up-most").textContent = `At most ${plural(l.files, "PDF")}, ${l.upload_mb} MB and ${plural(l.pages || 40, "page")} together`;
    return l;
  }).finally(() => { up.asking = null; });
  return up.asking;
}

async function start(e) {
  e.preventDefault();
  if (up.sending) return;
  if (!up.files.length) { say("Choose at least one PDF first.", { bad: true }); $("#up-files").focus(); return; }
  if (!$("#up-public").checked) { say("Tick the box first. This service is for public documents only.", { bad: true }); $("#up-public").focus(); return; }
  lock(true);
  say("Waking the review service. It sleeps when nobody uses it, so this can take a minute.");
  const token = newToken(), title = $("#up-title").value.trim();
  let sent = false;
  try {
    const limits = await askLimits(), wrong = problem(up.files, limits);
    if (wrong || !limits.open) throw new Trouble(wrong || limits.message, 0, true);
    const form = new FormData(), url = `${await service()}/reviews/${token}`;
    form.append("title", title);
    for (const f of up.files) form.append("files", f, f.name);
    mine().put({ token, title: title || up.files[0].name, created: new Date().toISOString() });
    const status = await send(url, form, (part) => {
      sent = part >= 1;
      say(sent ? "The files have arrived. They are being checked, which can take a minute." : `Sending the files: ${Math.floor(part * 100)}%`, { part: sent ? null : part });
    }).catch(async (trouble) => {
      if (trouble.said && trouble.status !== 409) throw trouble;  // 409: this very review exists, so it did start
      say("The connection dropped. Looking for your review, which can take two minutes.");
      const found = await tookIt(() => ask(`/reviews/${token}`).catch(() => null), sent);
      if (!found) throw trouble;
      return found;
    });
    took(token, status);
  } catch (trouble) {
    if (trouble.said || !sent) mine().drop(token);
    say(trouble.message, { bad: true });
  } finally {
    lock(false);
  }
}
function took(token, status) {
  mine().put({ token, title: status.title, created: status.created, expires: status.expires });
  up.files = [];
  $("#up").reset();
  drawForm();
  if (location.hash.startsWith("#/try")) location.hash = `#/r/${token}`; else drawMine();
}

let looking = 0;
async function drawMine() {
  clearTimeout(looking);
  for (const r of mine().all().filter((x) => !x.expires && !up.sending)) {  // an upload whose answer was lost: did it start?
    const s = await ask(`/reviews/${r.token}`).catch(() => null);
    if (s) mine().put({ token: r.token, title: s.title, created: s.created, expires: s.expires });
  }
  // The page can be loaded again while the files are still being handed over, so look until that must be over.
  if (location.hash.startsWith("#/try") && mine().all().some((r) => !r.expires && Date.now() - Date.parse(r.created) < HANDING_OVER)) looking = setTimeout(drawMine, 10e3);
  const rows = mine().all().filter((r) => r.expires);
  $("#mine").hidden = !rows.length;
  $("#mine-list").replaceChildren(...rows.map((r) => h("li", {}, h("a", { href: `#/r/${r.token}` }, r.title), h("span", {}, `Started ${day(r.created)} at ${clock(r.created)}. Deleted on ${day(r.expires)}.`))));
}

async function useSample(e) {
  const button = e.currentTarget;
  button.disabled = true;
  try {
    const files = await Promise.all(SAMPLE.map(async (name) => {
      const r = await fetch(`data/try/${name}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return new File([await r.blob()], name, { type: "application/pdf" });
    }));
    up.files = [];
    add(files);
    if (!$("#up-title").value) $("#up-title").value = "Lakeview sample";
    $("#up-public").checked = true;  // it is ours, and fictional
    $("#up-go").focus();
  } catch { say("The sample didn't load. Check your connection and try again.", { bad: true }); } finally { button.disabled = false; }
}

function wire() {
  const drop = $("#up-drop"), input = $("#up-files"), page = $('[data-view="try"]');
  input.addEventListener("change", () => { add(input.files); input.value = ""; });
  for (const kind of ["dragover", "drop"]) page.addEventListener(kind, (e) => e.preventDefault());  // a file dropped beside the box must not replace the page
  page.addEventListener("dragover", () => { if (!up.sending) drop.classList.add("over"); });
  page.addEventListener("dragleave", (e) => { if (!page.contains(e.relatedTarget)) drop.classList.remove("over"); });
  page.addEventListener("drop", (e) => { drop.classList.remove("over"); if (!up.sending) add(e.dataTransfer.files); });
  $("#up").addEventListener("submit", start);
  $("#up-sample").addEventListener("click", useSample);
  addEventListener("beforeunload", (e) => { if (up.sending) e.preventDefault(); });
  up.wired = true;
}

export async function openTry() {
  if (!up.wired) wire();
  drawMine();
  if (up.sending) return;
  const slow = setTimeout(() => { if (!up.sending) say("Waking the review service. You can choose your files meanwhile."); }, 1500);
  try { await askLimits(); if (!up.sending) drawForm(); } catch (trouble) { if (!up.sending) say(trouble.message, { bad: true }); } finally { clearTimeout(slow); }
}

/* ---- waiting for a review ---- */

export function copyLink() {
  return h("button", { type: "button", class: "plain", onclick: async (e) => {
    const button = e.currentTarget;
    try { await navigator.clipboard.writeText(location.href.replace(/(#\/r\/[0-9a-f]{32}).*/, "$1")); button.textContent = "Copied"; } catch { button.textContent = "Copy it from the address bar"; }
  } }, "Copy the link");
}

/* Shows the steps and asks again until the review is done or has failed. here: whether the visitor is still on this page. */
export function watch(el, token, first, { here, done, told }) {
  let s = first, timer = 0, missed = 0, step = -1;
  const list = h("ol", { class: "ticks" }), line = h("p", { class: "now-line" }), aloud = h("p", { class: "sr", role: "status" });
  const keep = h("div", { class: "keep" }, h("p", {}, `Started at ${clock(s.created)}. You can close this page: the review goes on, and this address opens it until ${day(s.expires)}.`), copyLink());
  el.replaceChildren(h("div", { class: "pad" }, h("div", { class: "waiting" }, h("div", { class: "ticket" }, line, list), keep, aloud)));

  const draw = () => {
    const now = news(s), failed = s.state === "failed", at = s.state === "running" ? s.steps_done : -1;
    line.textContent = missed > 2 ? `${NO_ANSWER} This page keeps trying.` : failed || s.state === "queued" ? now.line : "Reviewing";
    line.className = failed ? "now-line bad" : "now-line";
    list.replaceChildren(...STEPS.map((name, n) => h("li", { class: n < s.steps_done ? "done" : n === at ? "now" : null, "aria-current": n === at ? "step" : null },
      h("span", {}, name, n < s.steps_done && h("span", { class: "sr" }, " (done)")),
      n === at && s.checked != null && s.requirements > 0 && h("span", { class: "tally" }, h("progress", { max: s.requirements, value: s.checked, "aria-label": "Checked so far" }), `${s.checked} of ${s.requirements}`))));
    list.hidden = failed;
    if (failed) keep.replaceChildren(h("a", { class: "button", href: "#/try" }, "Upload again"));
    if (at !== step || failed) { step = at; aloud.textContent = now.line; }  // once a step, not at every count
    told(now.tab);
  };
  const stop = () => { clearTimeout(timer); document.removeEventListener("visibilitychange", seen); };
  const again = () => { clearTimeout(timer); timer = setTimeout(tick, document.hidden ? ASK_HIDDEN : ASK_EVERY); };
  const seen = () => { if (!document.hidden) tick(); };
  async function tick() {
    clearTimeout(timer);
    if (!here()) return stop();
    try { s = await ask(`/reviews/${token}`); missed = 0; } catch (trouble) {
      if (trouble.status === 404) { stop(); if (here()) done(null); return; }
      missed += 1;
    }
    if (!here()) return stop();
    if (s.state === "done") { stop(); done(s); return; }
    draw();
    if (s.state === "failed") stop(); else again();
  }
  draw();
  if (s.state !== "failed") { document.addEventListener("visibilitychange", seen); again(); }
}

/* ---- drafts from the visitor's own calls ---- */

export function ownDrafts(data, get, fileRows) {
  const said = h("div", { role: "status" });
  const button = h("button", { type: "button", class: "button", onclick: write }, "Write drafts from my calls");
  const decided = data.items.filter((i) => get(i.id)?.s).length;
  async function write() {
    button.disabled = true;
    said.replaceChildren(h("p", {}, "Writing them. The service may have to wake up first, so this can take a minute."));
    try {
      const made = await ask(`/reviews/${data.from.token}/drafts`, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ decisions: decisionsToSend(get, data.items, 2000) }) });
      said.replaceChildren(h("p", {}, made.draft ? `Written with your ${plural(made.decided, "call")} out of ${made.of}. The files say DRAFT because the other requirements still wait for one.` : "Written with your call on every requirement."),
        fileRows(made.files, `${data.from.base}drafts/${made.id}/`));
    } catch (trouble) { said.replaceChildren(h("p", { class: "bad" }, trouble.message)); } finally { button.disabled = false; }
  }
  return h("section", {}, h("h2", {}, "Drafts with your calls"),
    h("p", {}, decided ? `You made a call on ${decided} of ${plural(data.total, "requirement")}. The same files can be written again with your calls and notes in place of the copilot's.` : "Make your call on a few requirements first. Then the same files can be written again with your calls and notes in place of the copilot's."),
    decided ? h("p", { class: "actions" }, button) : h("p", { class: "actions" }, h("a", { href: data.from.route }, "Go to the requirements")), said);
}
