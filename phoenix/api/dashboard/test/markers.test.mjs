// The markers page and the mark-good call, over inline rows (no fixtures, so it never skips).
import test from "node:test";
import assert from "node:assert/strict";
import { toString } from "../js/html.js";
import { renderMarkers } from "../js/views/markers.js";
import { markGood } from "../js/approve.js";

const NOW = Date.parse("2026-12-31T12:00:00Z");
const marker = (extra = {}) => ({
  id: 7, service: "orders", image: "shop/orders:v2", git_ref: "abc123", state: "unverified", soak_result: null,
  recorded_at: "2026-12-31T11:00:00Z", overridden_by: null, overridden_at: null, ...extra,
});
const ui = { creds: { approver: "", token: "" }, markGood: null };
const CONFIG_ON = { approvals_enabled: true };
const render = (markers, config = CONFIG_ON, extra = {}) => toString(renderMarkers({ markers, config, ui: { ...ui, ...extra }, now: NOW }));

test("each marker shows its state as a word", () => {
  const out = render([marker({ id: 1, state: "unverified" }), marker({ id: 2, state: "good" }), marker({ id: 3, state: "bad" })]);
  assert.match(out, /chip--warn[^>]*>unverified/);
  assert.match(out, /chip--good[^>]*>good/);
  assert.match(out, /chip--bad[^>]*>bad/);
});

test("only an unverified marker offers the override", () => {
  const out = render([marker({ id: 1, state: "unverified" }), marker({ id: 2, state: "good" }), marker({ id: 3, state: "bad" })]);
  assert.equal((out.match(/data-action="mark-good-form"/g) || []).length, 1);
  assert.match(out, /data-marker="1"/);
  assert.doesNotMatch(out, /data-marker="2"/);
  assert.doesNotMatch(out, /data-marker="3"/);
  assert.match(out, /cannot be overridden/);
});

test("a marker made good by hand says who and when", () => {
  const out = render([marker({ state: "good", overridden_by: "alice", overridden_at: "2026-12-31T11:30:00Z" })]);
  assert.match(out, /alice/);
  assert.match(out, /2026-12-31T11:30:00Z/);
});

test("an unverified marker says why it is still unverified", () => {
  assert.match(render([marker({ soak_result: "alert_firing" })]), /alert fired/i);
});

test("with approving switched off, no form is offered and the page says so", () => {
  const out = render([marker()], { approvals_enabled: false });
  assert.doesNotMatch(out, /mark-good-form/);
  assert.match(out, /switched off/);
});

test("the message for the marker just tried is shown beside it", () => {
  const out = render([marker()], CONFIG_ON, { markGood: { markerId: 7, busy: false, message: "That name is not on the approver list.", ok: false } });
  assert.match(out, /not on the approver list/);
});

test("text that looks like markup is shown as text", () => {
  const out = render([marker({ image: "<img src=x onerror=alert(1)>", overridden_by: "<b>x</b>", state: "good", overridden_at: "2026-12-31T11:30:00Z" })]);
  assert.doesNotMatch(out, /<img/);
  assert.doesNotMatch(out, /<b>x/);
});

test("an empty list says no marker has been recorded", () => {
  assert.match(render([]), /No markers/);
});

// --- the call ---------------------------------------------------------------------------

function fakeFetch(status, body) {
  const calls = [];
  const fn = async (url, init) => {
    calls.push({ url, init });
    return { ok: status >= 200 && status < 300, status, json: async () => body };
  };
  fn.calls = calls;
  return fn;
}

test("mark good posts to the marker's endpoint with the bearer token and the name", async () => {
  const fetchFn = fakeFetch(200, { state: "good" });
  const result = await markGood(fetchFn, { markerId: 7, approver: " alice ", token: " secret " });

  assert.equal(result.ok, true);
  const [call] = fetchFn.calls;
  assert.equal(call.url, "/markers/7/mark-good");
  assert.equal(call.init.method, "POST");
  assert.equal(call.init.headers.Authorization, "Bearer secret");
  assert.deepEqual(JSON.parse(call.init.body), { approver: "alice" });
});

test("mark good sends nothing without a name and a token", async () => {
  const fetchFn = fakeFetch(200, {});
  assert.equal((await markGood(fetchFn, { markerId: 7, approver: "", token: "t" })).ok, false);
  assert.equal((await markGood(fetchFn, { markerId: 7, approver: "a", token: " " })).ok, false);
  assert.equal(fetchFn.calls.length, 0);
});

test("each refusal is said in words", async () => {
  const ask = (status, body) => markGood(fakeFetch(status, body), { markerId: 7, approver: "a", token: "t" });
  assert.match((await ask(401, {})).message, /token was not accepted/);
  assert.match((await ask(403, {})).message, /not on the approver list/);
  assert.match((await ask(404, {})).message, /no longer exists/);
  assert.match((await ask(503, {})).message, /switched off/);
  const bad = await ask(409, { detail: { state: "bad", result: "refused: the marker is bad, and only an unverified marker can be marked good" } });
  assert.equal(bad.ok, false);
  assert.match(bad.message, /marker is bad/);
});

test("a network failure is a refusal, not an exception", async () => {
  const result = await markGood(async () => { throw new TypeError("down"); }, { markerId: 7, approver: "a", token: "t" });
  assert.equal(result.ok, false);
  assert.match(result.message, /Could not reach/);
});
