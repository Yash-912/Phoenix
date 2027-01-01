// Routing, loading and events. The views are pure; everything that touches the page is here.
import { api } from "./api.js";
import { toString } from "./html.js";
import { decide, loadCredentials, markGood, saveCredentials } from "./approve.js";
import { renderMarkers } from "./views/markers.js";
import { renderList } from "./views/list.js";
import { renderDetail, renderNotFound } from "./views/detail.js";
import { renderApprovals } from "./views/approvals.js";
import { renderIgnored } from "./views/ignored.js";
import { emptyState } from "./views/shared.js";
import { bindChrome, countUp, intro, jumpTo, reveal, watchSections } from "./motion.js";

const app = document.getElementById("app");
const REFRESH_MS = 8000;

const state = {
  config: { approvals_enabled: false, outcomes: {}, tiers: {} },
  filter: "all",
  ui: { showMinor: false, showAllSteps: false, audit: null, auditLoading: false, auditError: "", decision: null, creds: loadCredentials(window.sessionStorage) },
  last: { key: "", data: null },
};

function parseRoute() {
  const hash = window.location.hash.replace(/^#/, "") || "/";
  const detail = hash.match(/^\/incidents\/(\d+)$/);
  if (detail) return { name: "detail", id: Number(detail[1]) };
  if (hash === "/approvals") return { name: "approvals" };
  if (hash === "/ignored") return { name: "ignored" };
  if (hash === "/markers") return { name: "markers" };
  return { name: "list" };
}

function setNav(route, pending) {
  document.querySelectorAll("[data-nav]").forEach((link) => {
    const here = link.dataset.nav === (route.name === "list" ? "incidents" : route.name);
    if (here && route.name !== "detail") link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  const badge = document.getElementById("pending-badge");
  badge.hidden = !pending;
  badge.textContent = pending ? String(pending) : "";
}

// animate is true for a page the person just arrived at, and false for a background refresh or
// a small interaction, so a live update never replays the entrance.
function paint(markup, animate = false) {
  app.classList.toggle("no-anim", !animate);
  app.innerHTML = toString(markup);
  app.classList.remove("is-loading");
  reveal(app, animate);
  countUp(app, animate);
  watchSections(app);
}

const live = document.getElementById("live");
function markLive(ok) {
  if (!live) return;
  live.dataset.state = ok ? "live" : "stale";
  live.textContent = ok ? `Live · ${new Date().toLocaleTimeString([], { hour12: false })}` : "Not reachable, retrying";
}

// The tab title says where you are, and moving to a new page puts keyboard focus on its
// heading, so a screen reader announces the page instead of staying on the old link.
function titleFor(route, data) {
  if (route.name === "detail" && data.trace) return `${data.trace.incident.alertname} on ${data.trace.incident.service_name} · Phoenix`;
  if (route.name === "approvals") return "Approvals · Phoenix";
  if (route.name === "ignored") return "Ignored alerts · Phoenix";
  if (route.name === "markers") return "Markers · Phoenix";
  return "Incidents · Phoenix";
}

function focusHeading() {
  const heading = app.querySelector("h1");
  if (!heading) return;
  heading.setAttribute("tabindex", "-1");
  heading.focus({ preventScroll: true });
}

function failure(error) {
  markLive(false);
  const text = error.status === 503 ? "The database behind Phoenix is not reachable right now." : "Phoenix did not answer.";
  paint(emptyState(text, "This page will keep trying.", null));
}

async function load(route) {
  if (route.name === "detail") {
    return { trace: await api.trace(route.id) };
  }
  if (route.name === "approvals") {
    return { approvals: (await api.pending()).approvals };
  }
  if (route.name === "ignored") {
    return { ignored: (await api.ignored()).ignored };
  }
  if (route.name === "markers") {
    return { markers: (await api.markers()).markers };
  }
  return { incidents: (await api.overview()).incidents };
}

function view(route, data) {
  const now = Date.now();
  if (route.name === "detail") return renderDetail({ trace: data.trace, ui: state.ui, config: state.config, now });
  if (route.name === "approvals") return renderApprovals({ approvals: data.approvals, now });
  if (route.name === "ignored") return renderIgnored({ ignored: data.ignored, now });
  if (route.name === "markers") return renderMarkers({ markers: data.markers, config: state.config, ui: state.ui, now });
  return renderList({ incidents: data.incidents, filter: state.filter, now });
}

async function show({ force = false, animate = force } = {}) {
  const route = parseRoute();
  try {
    const data = await load(route);
    const key = JSON.stringify([route, data]);
    if (!force && key === state.last.key) return;
    state.last = { key, data };
    paint(view(route, data), animate);
    markLive(true);
    document.title = titleFor(route, data);
    if (force && state.focusNext) {
      state.focusNext = false;
      focusHeading();
    }
    const pending = route.name === "approvals" ? data.approvals.length : route.name === "list" ? data.incidents.reduce((n, r) => n + (r.pending_approvals ? 1 : 0), 0) : null;
    if (pending !== null) state.pending = pending;
    setNav(route, state.pending || 0);
  } catch (error) {
    if (route.name === "detail" && error.status === 404) {
      paint(renderNotFound(route.id));
      return;
    }
    failure(error);
  }
}

function rerender(animate = false) {
  const route = parseRoute();
  if (state.last.data) paint(view(route, state.last.data), animate);
}

window.addEventListener("hashchange", () => {
  // A different page starts with its own raw rows, its own message and its own folds.
  state.ui = { ...state.ui, audit: null, auditLoading: false, auditError: "", decision: null, markGood: null, showAllSteps: false };
  state.last = { key: "", data: null };
  state.focusNext = true;
  window.scrollTo(0, 0);
  app.classList.add("is-loading");
  show({ force: true });
});

app.addEventListener("click", async (event) => {
  const target = event.target.closest("[data-action]");
  if (!target) return;
  const action = target.dataset.action;
  if (action === "filter") {
    state.filter = target.dataset.filter;
    rerender(true);
    app.querySelector(`[data-filter="${state.filter}"]`)?.focus();
  } else if (action === "toggle-minor") {
    state.ui.showMinor = !state.ui.showMinor;
    rerender();
    app.querySelector('[data-action="toggle-minor"]')?.focus();
  } else if (action === "jump") {
    jumpTo(target.dataset.jump);
  } else if (action === "show-all-steps") {
    state.ui.showAllSteps = true;
    rerender();
  } else if (action === "load-audit") {
    const route = parseRoute();
    state.ui.auditLoading = true;
    state.ui.auditError = "";
    rerender();
    try {
      state.ui.audit = await api.audit(route.id);
    } catch {
      state.ui.auditError = "Could not load the audit rows.";
    }
    state.ui.auditLoading = false;
    rerender();
  }
});

app.addEventListener("submit", async (event) => {
  const markForm = event.target.closest('form[data-action="mark-good-form"]');
  if (markForm) {
    event.preventDefault();
    const approver = markForm.elements.approver.value;
    const token = markForm.elements.token.value;
    const markerId = Number(markForm.dataset.marker);
    state.ui.creds = { approver, token };
    saveCredentials(window.sessionStorage, state.ui.creds);
    state.ui.markGood = { markerId, busy: true, message: "", ok: false };
    rerender();
    const result = await markGood(window.fetch.bind(window), { markerId, approver, token });
    state.ui.markGood = { markerId, busy: false, message: result.message, ok: result.ok };
    if (result.ok) await show({ force: true, animate: false });
    else rerender();
    return;
  }
  const form = event.target.closest('form[data-action="decide-form"]');
  if (!form) return;
  event.preventDefault();
  const decision = event.submitter?.dataset.decision;
  if (!decision) return;
  const approver = form.elements.approver.value;
  const token = form.elements.token.value;
  const approvalId = Number(form.dataset.approval);
  state.ui.creds = { approver, token };
  saveCredentials(window.sessionStorage, state.ui.creds);
  state.ui.decision = { approvalId, busy: true, message: "", ok: false };
  rerender();
  const result = await decide(window.fetch.bind(window), { approvalId, decision, approver, token });
  state.ui.decision = { approvalId, busy: false, message: result.message, ok: result.ok };
  if (result.ok) await show({ force: true, animate: false });
  else rerender();
});

// Keep the page current without disturbing someone who is typing an answer.
setInterval(() => {
  if (document.hidden) return;
  if (app.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;
  show();
}, REFRESH_MS);

bindChrome();
intro();

// The skip link cannot be a #anchor: the page routes on the URL hash.
document.querySelector(".skip-link")?.addEventListener("click", (event) => {
  event.preventDefault();
  app.focus();
});

(async function start() {
  try {
    state.config = await api.config();
  } catch {
    // The page still reads; it just cannot offer answering until the config arrives.
  }
  await show({ force: true });
})();
