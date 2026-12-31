// The ignored-alerts page, over inline rows (no fixtures needed, so it never skips).
import test from "node:test";
import assert from "node:assert/strict";
import { toString } from "../js/html.js";
import { renderIgnored } from "../js/views/ignored.js";

const NOW = Date.parse("2026-12-31T12:00:00Z");
const row = (extra = {}) => ({
  id: 1, service_name: "billing", alertname: "HighLatency", severity: "high",
  reason: "service 'billing' is not listed in phoenix.yaml", seen_count: 3,
  first_seen_at: "2026-12-31T10:00:00Z", last_seen_at: "2026-12-31T11:00:00Z", ...extra,
});

test("each ignored alert shows its reason beside the alert", () => {
  const out = toString(renderIgnored({ ignored: [row()], now: NOW }));
  assert.match(out, /HighLatency/);
  assert.match(out, /billing/);
  assert.match(out, /is not listed in phoenix\.yaml/);
  assert.match(out, /3×/);
});

test("an alert with no service says so instead of printing null", () => {
  const out = toString(renderIgnored({ ignored: [row({ service_name: null, reason: "no 'service' label" })], now: NOW }));
  assert.doesNotMatch(out, /null/);
  assert.match(out, /no service/);
});

test("a reason that looks like markup is shown as text", () => {
  const out = toString(renderIgnored({ ignored: [row({ reason: "<img src=x onerror=alert(1)>" })], now: NOW }));
  assert.doesNotMatch(out, /<img/);
});

test("an empty list says nothing was ignored", () => {
  assert.match(toString(renderIgnored({ ignored: [], now: NOW })), /No alerts ignored/);
});
