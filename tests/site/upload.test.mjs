// The rules behind the upload pages (site/upload.js). tests/test_site.py runs this file with Node.
import assert from "node:assert/strict";
import { test } from "node:test";

import { decisionsToSend, isToken, mine, news, newToken, problem, reviewAt, tookIt } from "../../site/upload.js";

const LIMITS = { files: 5, upload_mb: 25, pages: 40, note_chars: 2000 };
const pdf = (name, size = 1000) => ({ name, size });
const T = "0123456789abcdef".repeat(2), U = "f".repeat(32);

function store(start = {}) {
  const kept = new Map(Object.entries(start));
  return { kept, getItem: (k) => kept.get(k) ?? null, setItem: (k, v) => kept.set(k, String(v)), removeItem: (k) => kept.delete(k) };
}

test("files that fit are fine, and the first problem is named in plain words", () => {
  assert.equal(problem([pdf("a.pdf"), pdf("B.PDF")], LIMITS), null);
  assert.equal(problem([], LIMITS), null);  // nothing chosen yet is not a mistake
  assert.match(problem([pdf("a.pdf"), pdf("notes.docx")], LIMITS), /notes\.docx isn't a PDF/);
  assert.match(problem([pdf("a.pdf", 0)], LIMITS), /a\.pdf is empty/);
  assert.match(problem(Array.from({ length: 6 }, (_, i) => pdf(`${i}.pdf`)), LIMITS), /6 files.*at most 5/);
  assert.match(problem([pdf("a.pdf", 20e6), pdf("b.pdf", 5.2e6)], LIMITS), /25\.2 MB.*at most 25 MB/);
  assert.match(problem([pdf("a.pdf", 25_010_000)], LIMITS), /over 25 MB/);  // never "25.0 MB, at most 25 MB"
});

test("a review's address is 128 random bits in hex", () => {
  const made = new Set(Array.from({ length: 200 }, newToken));
  assert.equal(made.size, 200);
  for (const t of made) assert.ok(isToken(t), t);
  for (const wrong of ["", "abc", T.toUpperCase(), `${T}0`, T.slice(1), `../${T.slice(3)}`, `${T}\n`, null, undefined]) assert.equal(isToken(wrong), false);
});

test("a waiting visitor reads what is happening", () => {
  const s = { state: "queued", ahead: 2, step: "", steps_done: 0, checked: null, requirements: null };
  assert.match(news(s).line, /2 other reviews/);
  assert.match(news({ ...s, ahead: 1 }).line, /1 other review\b/);
  assert.match(news({ ...s, ahead: 0 }).line, /about to start/i);
  const at = { ...s, state: "running", ahead: 0, step: "Checking each requirement against the product data", steps_done: 4, checked: 40, requirements: 128 };
  assert.equal(news(at).line, "Checking each requirement against the product data: 40 of 128");
  assert.equal(news(at).tab, "40 of 128 checked");
  assert.equal(news({ ...at, checked: null }).line, "Checking each requirement against the product data");
  assert.equal(news({ ...at, step: "Reading the pages", steps_done: 0, checked: null, requirements: null }).tab, "Step 1 of 6");
  assert.match(news({ ...s, state: "failed", message: "It stopped." }).line, /It stopped\./);
});

test("the browser remembers the reviews it started until they are deleted", () => {
  const s = store({ [`spec-review:r:${U}`]: "{}" }), list = mine(s), now = Date.parse("2026-12-25T12:00:00Z");
  list.put({ token: T, title: "Plant", expires: "2027-01-01T12:00:00Z", created: "2026-12-25T12:00:00Z" });
  list.put({ token: U, title: "Old one", expires: "2026-12-25T11:00:00Z", created: "2026-12-18T11:00:00Z" });
  assert.deepEqual(list.all(now).map((r) => r.token), [T]);
  assert.equal(s.kept.has(`spec-review:r:${U}`), false);  // the visitor's decisions on it go too
  list.put({ token: T, title: "Plant, renamed", expires: "2027-01-01T12:00:00Z", created: "2026-12-25T12:00:00Z" });
  assert.deepEqual(list.all(now).map((r) => r.title), ["Plant, renamed"]);
  list.drop(T);
  assert.deepEqual(list.all(now), []);
});

test("an upload whose answer was lost is remembered for a while, not for ever", () => {
  const s = store(), list = mine(s), now = Date.parse("2026-12-25T12:00:00Z");
  list.put({ token: T, title: "Plant", created: "2026-12-25T12:00:00Z" });  // no expiry: the service has not confirmed it
  assert.equal(list.all(now + 5 * 60e3).length, 1);
  assert.equal(list.all(now + 61 * 60e3).length, 0);
});

test("a browser that keeps nothing, or something odd, does not break the page", () => {
  const refuses = { getItem() { throw new Error("denied"); }, setItem() { throw new Error("denied"); }, removeItem() { throw new Error("denied"); } };
  const list = mine(refuses);
  list.put({ token: T, title: "Plant", expires: "2027-01-01T12:00:00Z", created: "2026-12-25T12:00:00Z" });
  list.drop(T);
  assert.deepEqual(list.all(), []);
  for (const odd of ["{", "7", "null", '{"a":1}', '[null,{"token":"x"},"y"]']) assert.deepEqual(mine(store({ "spec-review:mine": odd })).all(), []);
});

test("only real decisions on this review's requirements are sent", () => {
  const items = [{ id: "a" }, { id: "b" }, { id: "c" }];
  const decided = { a: { s: "comply" }, b: { n: "a note without a call" }, c: { s: "deviation", n: "x".repeat(3000) }, gone: { s: "comply" } };
  const sent = decisionsToSend((id) => decided[id], items, 2000);
  assert.deepEqual(sent.map((d) => [d.id, d.status, d.note.length]), [["a", "comply", 0], ["c", "deviation", 2000]]);
});

test("a review lives at one place on the site and one at the service", () => {
  const at = reviewAt("https://gateway.example", T);
  assert.deepEqual([at.key, at.base, at.route, at.live], [`r:${T}`, `https://gateway.example/reviews/${T}/`, `#/r/${T}`, true]);
});

test("after a lost answer it looks for the review, longer when the files had all been sent", async () => {
  const slept = [], pause = async (ms) => { slept.push(ms); };
  let asked = 0;
  const later = (n) => async () => { asked += 1; return asked >= n ? { state: "queued" } : null; };
  assert.deepEqual(await tookIt(later(3), true, pause), { state: "queued" });
  assert.equal(asked, 3);
  asked = 0; slept.length = 0;
  assert.equal(await tookIt(later(Infinity), false, pause), null);
  const short = slept.reduce((a, b) => a + b, 0);
  slept.length = 0;
  assert.equal(await tookIt(later(Infinity), true, pause), null);
  const long = slept.reduce((a, b) => a + b, 0);
  assert.ok(short <= 10_000 && long >= 60_000 && long <= 240_000, `${short} ${long}`);
});
