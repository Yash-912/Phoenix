// Alerts Phoenix chose not to investigate, each with the reason. Read only: nothing here opens an incident.
import { html, raw } from "../html.js";
import { relativeTime } from "../format.js";
import { emptyState } from "./shared.js";

function row(alert, now, index) {
  const service = alert.service_name ? alert.service_name : html`<span class="muted">no service</span>`;
  const repeats = alert.seen_count > 1 ? html` · seen ${alert.seen_count}×` : "";
  return html`<div class="row" data-reveal style="--i:${Math.min(index, 12)}">
    <span class="row__id">#${alert.id}</span>
    <span><span class="row__title">${alert.alertname || html`<span class="muted">no alert name</span>`}</span><br><span class="row__sub">${service} · ${alert.severity}${repeats}</span></span>
    <span class="row__outcome"><span class="chip chip--plain muted">ignored</span></span>
    <span class="row__cause row__sub">${alert.reason}</span>
    <span class="row__time" title="${alert.last_seen_at}">${relativeTime(alert.last_seen_at, now)}</span>
    <span></span>
  </div>`;
}

export function renderIgnored({ ignored, now }) {
  const body = ignored.length
    ? html`<div class="rows" role="list" aria-label="Ignored alerts">${ignored.map((alert, index) => row(alert, now, index))}</div>`
    : emptyState("No alerts ignored", "An alert for a service that is not listed, or with a name that is not on the allowlist, is shown here with the reason.", raw('<a class="btn btn--quiet" href="#/">See all incidents</a>'));
  return html`<header class="page-head"><p class="label">Ignored alerts</p><h1 class="display">What Phoenix chose not to touch.</h1>
    <p class="lead">These alerts never opened an incident and were never investigated. Each one says why.</p></header>${body}`;
}
