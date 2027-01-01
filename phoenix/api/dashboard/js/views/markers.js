// Deployment markers and their state. A marker is good, bad or unverified. An approver may mark
// an unverified one good by hand; a bad marker cannot be overridden, and a good one needs nothing.
// The page only asks: the server checks the token and the approver list itself.
import { html, raw } from "../html.js";
import { relativeTime } from "../format.js";
import { emptyState } from "./shared.js";

const TONE = { good: "good", bad: "bad", unverified: "warn" };

const WHY_UNVERIFIED = {
  alert_firing: "An alert fired in the soak window, so it stays unverified.",
  prometheus_unreachable: "Prometheus could not be reached at the last check.",
  prometheus_unreadable: "Prometheus gave an answer Phoenix could not read at the last check.",
};

function overrideForm(marker, ui, state) {
  const busy = state && state.busy ? "disabled" : "";
  return html`<form data-action="mark-good-form" data-marker="${marker.id}" autocomplete="off">
    <div class="form-row">
      <label class="field">Marking as<input name="approver" value="${ui.creds.approver}" required autocomplete="off" spellcheck="false"></label>
      <label class="field">Approval token<input name="token" type="password" value="${ui.creds.token}" required autocomplete="off" spellcheck="false"></label>
    </div>
    <div class="actions" style="margin-top: var(--space-3)">
      <button class="btn btn--quiet" type="submit" ${busy}>Mark good</button>
      <span class="muted label">Recorded under your name. A later rollback can target it.</span>
    </div></form>`;
}

function detailLine(marker) {
  if (marker.state === "good" && marker.overridden_by) {
    return html`<span class="row__sub">marked good by ${marker.overridden_by} at <time datetime="${marker.overridden_at}" title="${marker.overridden_at}">${marker.overridden_at}</time></span>`;
  }
  if (marker.state === "unverified" && marker.soak_result && WHY_UNVERIFIED[marker.soak_result]) {
    return html`<span class="row__sub">${WHY_UNVERIFIED[marker.soak_result]}</span>`;
  }
  if (marker.state === "bad") return html`<span class="row__sub">A bad marker cannot be overridden.</span>`;
  return "";
}

function row(marker, { config, ui, now }, index) {
  const message = ui.markGood && ui.markGood.markerId === marker.id ? ui.markGood : null;
  const form = marker.state === "unverified" && config.approvals_enabled ? overrideForm(marker, ui, message) : "";
  const note = message && message.message ? html`<p class="notice ${message.ok ? "" : "notice--bad"}" role="status" style="margin-top: var(--space-3)">${message.message}</p>` : "";
  return html`<div class="row" data-reveal style="--i:${Math.min(index, 12)}">
    <span class="row__id">#${marker.id}</span>
    <span><span class="row__title">${marker.service}</span><br><span class="row__sub">${marker.image}${marker.git_ref ? html` · ${marker.git_ref}` : ""}</span></span>
    <span class="row__outcome"><span class="chip chip--${TONE[marker.state] || "neutral"}">${marker.state}</span></span>
    <span class="row__cause">${detailLine(marker)}${form}${note}</span>
    <span class="row__time" title="${marker.recorded_at}">${relativeTime(marker.recorded_at, now)}</span>
    <span></span>
  </div>`;
}

export function renderMarkers({ markers, config, ui, now }) {
  const off = config.approvals_enabled ? "" : html`<p class="notice">Marking good from the dashboard is switched off: this server has no approval token or approver list configured.</p>`;
  const body = markers.length
    ? html`<div class="rows" role="list" aria-label="Deployment markers">${markers.map((marker, index) => row(marker, { config, ui, now }, index))}</div>`
    : emptyState("No markers yet", "When a deploy step records a deployment, its marker is listed here with its state.", raw('<a class="btn btn--quiet" href="#/">See all incidents</a>'));
  return html`<header class="page-head"><p class="label">Markers</p><h1 class="display">What Phoenix may roll back to.</h1>
    <p class="lead">Only a good marker can be a rollback target. One becomes good when its soak window passes quietly, or when an approver marks it good here. A bad marker stays bad.</p></header>${off}${body}`;
}
