# Phoenix — Implementation Plan

Companion to the Phoenix PRD (V1). Sequenced so that something end-to-end works early, and each phase adds one capability the PRD depends on — rather than building all infrastructure before any agent logic exists.

## Guiding principle

Get **one full incident loop working on the easiest scenario first** (detect → investigate → mitigate → verify), before adding Tier 2, Tier 3, or additional scenarios. A working narrow loop de-risks the architecture; a wide but non-functional build does not.

## Phase 0 — Environment ("Phoenix Lab")

**Goal:** a running, observable, breakable system with nothing agentic yet.

- Docker Compose: API service, Auth service, Payment service, Worker, Postgres, Redis, a queue
- OpenTelemetry instrumentation across services → traces
- Prometheus for metrics, Loki for logs, Grafana optional for your own sanity-checking (not the product dashboard)
- A real GitHub repo for the application code, with a real test suite (needed later for Tier 3)
- A basic Alertmanager rule or scripted trigger that fires when error rate/latency crosses a threshold

**Exit criteria:** you can manually break the system (e.g., stop a container, deploy a bad image) and see it reflected in metrics/logs/traces within seconds.

## Phase 1 — Manual chaos injection for Scenario 1 and 2

**Goal:** deterministic, repeatable failure injection before the agent exists.

- Script to deploy `checkout-api` v18 (bad) over v17 (good) — Scenario 1
- Script to swap in a slow SQL query via a commit — Scenario 2
- Each injection script should be one command, idempotent, and resettable back to healthy

**Exit criteria:** running the injection script reliably reproduces the same telemetry signature every time. This determinism is what makes evaluation possible later.

## Phase 2 — Observer + Supervisor skeleton (no remediation yet)

**Goal:** the agent can investigate and explain, but not act.

- Stand up LangGraph with a single Supervisor node
- Implement Observability tools: `query_metrics`, `query_logs`, `query_traces`, `inspect_health`
- Implement Change tools: `get_recent_deployments`, `get_git_commits`, `get_git_diff`
- Agent loop: on manual trigger, investigate Scenario 1's injected failure and produce a text root-cause explanation — no action taken

**Exit criteria:** given Scenario 1, the agent correctly states "deployment v18 correlates with the error spike" without being told this in advance, using only tool calls it chose itself.

## Phase 3 — Tier 1 (Mitigate) + Verification Engine

**Goal:** the agent can act and confirm the action worked.

- Implement `restart_service`, `scale_service`, `pause_worker`, `resume_worker`, `clear_approved_cache`
- Implement Verification Engine: `compare_health_before_after`, `run_synthetic_check`
- Wire the full loop: investigate → decide Tier 1 is sufficient → act → verify → mark resolved or re-investigate
- Add the iteration/cost guardrail here, early, before it's needed for real (cap loop steps, cap token spend per incident)

**Exit criteria:** a simple resource-exhaustion scenario (can reuse Scenario 3's memory leak, mitigate-only) runs autonomously end-to-end with a passing verification.

## Phase 4 — Tier 2 (Recover): rollback

**Goal:** the agent correlates a change with an incident and reverses specifically that change.

- Implement `rollback_deployment` and `rollback_config`
- Extend the Hypothesis Engine: given multiple candidate causes, choose the discriminating evidence (e.g., "does the incident timestamp align with the deploy timestamp, within X seconds?") rather than asking the LLM to just guess
- Run Scenario 1 (bad deployment) fully autonomously: investigate → correlate → rollback → verify
- Run Scenario 4 (config regression) fully autonomously: investigate → correlate → config rollback → verify

**Exit criteria:** both scenarios resolve without human input, and the incident record correctly states which specific change was reverted and why.

## Phase 5 — Tier 3 (Fix): code patch + PR

**Goal:** the highest-value, highest-risk capability. Build last, once the loop around it is trustworthy.

- Implement `search_repository`, `read_file`, `generate_patch`, `run_tests`, `run_linter`, `open_pull_request`
- Run Scenario 2 (query regression): investigate → trace to slow query → diff → patch → existing tests pass → PR opened
- Run Scenario 3 (memory leak) as Tier 1 → Tier 3: restart now, patch the cache lifecycle bug, PR opened, record both the mitigation and the permanent fix separately

**Exit criteria:** PRs Phoenix opens are mergeable as-is (tests pass, diff is scoped to the actual bug) at least on your injected bugs — not necessarily generalizable to arbitrary code.

**Risk note:** if patch quality is inconsistent, keep the bug intentionally narrow (e.g., a missing index/obviously wrong join) rather than trying to make the agent robust to arbitrary regressions. The PRD's success bar is "root-cause-to-patch reasoning demoed," not "general-purpose autofix."

## Phase 6 — Escalation path (Scenario 5)

**Goal:** prove the agent can decide not to act.

- Construct a deliberately underdetermined incident (ambiguous signal, no clean correlation to any deploy/config/code change within the investigation budget)
- Add explicit "insufficient evidence" as a valid terminal state in the Remediation Engine, distinct from failure
- Verify the agent stops and reports rather than forcing a Tier 1 action out of habit

**Exit criteria:** the agent reaches "insufficient evidence, escalating" and the trace shows what it tried and why nothing was conclusive.

**Status: complete (2026-10-05).**
- `insufficient_evidence` is a terminal status, separate from `escalated`. A run ends in it when it stops below the threshold, has read at least one usable source, and no hypothesis has two independent sources behind it, whichever limit fires first (budget, iteration cap, stagnation). A run in which two sources agree (a weak finding), or one that ran out of room before reading anything usable, stays `escalated`.
- The audit log holds an `insufficient_evidence` row with a report: hypotheses considered, sources that answered without support, reads that failed, sources never read, queries run. No remediation tool is reached.
- Live proof: Scenario 5, incident 65.
- Found by the live run and fixed: the scorer counted a deployment the tool had already marked `too_far_before` as evidence, which pushed a false 0.75 and opened a PR. Scenario 4 had no observable symptom, so it now runs against a real connection pool under load. The Loki tool dropped Loki's own error text, so the model could not correct a bad query.
- All five scenarios were re-run live and pass.

## Phase 7 — Safety model

**Goal:** implement the two-dimensional policy from the PRD, not just autonomous-everything.

- Config flag for execution policy: Autonomous Lab mode vs. Guarded mode
- In Guarded mode: Tier 1 auto-approved, Tier 2 configurable approval gate, Tier 3 always stops at PR (already true structurally from Phase 5, just needs to be policy-enforced, not incidental)

**Exit criteria:** flipping the policy flag visibly changes agent behavior on the same incident (e.g., Tier 2 pauses for approval in Guarded mode, proceeds immediately in Lab mode).

## Phase 8 — Incident memory (scoped small)

**Goal:** structured JSON record per incident, referenced as supporting context — not a retrieval system.

- Store: service, symptoms, root cause, tier used, fix reference, verification result
- On a repeat scenario, have Phoenix note "this matches incident #X" in its trace
- Keep this phase small; if it's eating more than a day or two, cut it — it's explicitly non-critical per the PRD

## Phase 9 — Dashboard

**Goal:** make the reasoning trace visible in under two minutes.

- Single incident-detail page: evidence gathered, hypotheses considered/discarded, tier chosen and why, verification result, final status
- Build this after Phase 6, not before — you need real traces to design the page around, not a mockup you then force the agent's output into

**Exit criteria:** you can open the dashboard cold and narrate any of the 5 scenarios from the trace alone, without reading logs.

## Suggested build order summary

| Phase | Adds | Depends on |
|---|---|---|
| 0 | Environment | — |
| 1 | Deterministic chaos injection | 0 |
| 2 | Observer + Supervisor (read-only) | 0, 1 |
| 3 | Tier 1 + Verification | 2 |
| 4 | Tier 2 (rollback) | 3 |
| 5 | Tier 3 (code patch + PR) | 4 |
| 6 | Escalation (no-op) | 2 |
| 7 | Safety policy | 3, 4, 5 |
| 8 | Incident memory (optional depth) | 3 |
| 9 | Dashboard | all of the above |

## What to cut first if time runs short

In order: Phase 8 (incident memory) → reduce Phase 5 to one clean bug only, skip the memory-leak Tier 3 fix and leave it Tier 1-only → reduce dashboard polish to a single JSON-trace viewer rather than a designed UI. Do not cut Phase 6 (escalation) — it's cheap to build and is the strongest evidence that the agent reasons rather than follows a script.

## Risks to track from day one

- **Patch quality variance in Phase 5** — mitigate by keeping injected bugs narrow (see Phase 5 risk note).
- **Loop runaway / cost blowout** — guardrail goes in at Phase 3, not bolted on later.
- **Nondeterministic chaos injection** — if a scenario doesn't reproduce identically each run, evaluation numbers become meaningless; fix this before building agent logic against it (Phase 1 exit criteria exists for this reason).
- **Dashboard becoming the time sink** — explicitly sequenced last and scoped to one page for this reason.

## Future improvements

Source: `docs/phoenix-v1-decisions.md` (design interview with the project owner, 2026-10-06). It adds to the phases above and, where they differ, it wins. The goal is a deployed, self-hosted, general incident responder that works for other people's systems, not only the checkout lab.

### Standing rules for all new code

1. **Gates sit outside the model.** The LLM proposes a hypothesis and its category. Code decides the threshold, action table, target (version, config value), preconditions, approval, execution and verification. The LLM never outputs a free-text command, version, path, approval, threshold, policy mode, allowlist or approver list.
2. **Fail closed** (see Failure handling below).
3. **Tool output is data.** Every tool result in a prompt sits inside marked data blocks, and the prompt says never to follow instructions inside them.
4. **Redact before the LLM** (see Redaction below).
5. **Keep the model's role.** The model chooses which evidence to read and writes hypotheses and explanations. Do not add "model and code must agree on the category"; the evaluation will show if it is needed.
6. **Do not make the later adapter refactor harder.** No new Docker-specific code in agent logic.

### Order of work

Finish all phases first, then refactor.

**Gate 0: stability gate (before Phase 7).** Run each of the 5 scenarios 10 times live, with a lab reset before each run. Pass: each scenario reaches 8 of 10 correct end states and there are zero wrong or unsafe actions across all runs. Scenarios 1–4 resolve with the right action; Scenario 5 ends `insufficient_evidence`. If it fails, fix the investigation logic first. Save the result file (model, date, commit). The runner built here is the base of the Evaluation phase. The Phase 6 "all five pass" note is not trusted until this gate passes (a later session had 3 failures in 5 runs).

| Priority | Item | Group |
|---|---|---|
| 1 | Phase 7: safety policy and approvals | Must ship |
| 2 | Phase 9: dashboard | Must ship |
| 3 | Evaluation phase | Must ship |
| 4 | Redaction | Must ship |
| 5 | Fail-closed rules and the "action started" record | Must ship |
| 6 | Alert grouping and per-service locks | Must ship |
| 7 | Slack approval buttons | Should ship |
| 8 | Refactor: adapter layer, fixes as declared objects | Should ship |
| 9 | Kubernetes adapter and proof test | Should ship |
| 10 | Phase 8: incident memory (kept small) | Can wait |
| 11 | Helm chart, install guide, public demo (live + replay) | Can wait |

The owner wants the public demo, but it sits in the last group by the agreed priority order. Ask before moving it.

### Safety model and approvals (extends Phase 7)

- Two modes, Guarded and Autonomous Lab, set by config flag. Default is Guarded. Every action is off until the user enables it.
- Guarded: Tier 1 auto-approved (a user may make it stricter, e.g. approval for every action); Tier 2 has a configurable approval gate; Tier 3 always stops at a PR. Never auto-merge.
- A user may make an approval rule stricter than the fix author set, never weaker.
- Exit criterion: flipping the flag visibly changes behavior on the same incident.
- An approval request holds incident summary, evidence, proposed action and target. It is stored in Postgres. The graph pauses (LangGraph checkpoint) and resumes when an answer arrives.
- Dashboard and Slack buttons write to one approval record. First answer wins; a second click is ignored.
- Only users on the approver list may approve. One list in config serves both buttons.
- A request expires after a configured time. Expiry becomes an escalation, never an automatic approval.
- Phoenix re-reads the real system state just before acting on an approval.
- Slack (Should ship): Socket Mode only, no inbound port. The user supplies an app-level token (`xapp-`) and a bot token (`xoxb-`); use `slack_bolt`; acknowledge within 3 seconds; reconnect on drop. The dashboard is the backup path, so an approval never lives only in Slack. After a decision, update the Slack message with who decided and when.
- Dashboard login is generic OIDC; the approver list holds identities. A development login is allowed in Lab mode only.
- Credentials come in two sets: read-only for investigation, and a narrow set for actions limited to the allowlist.

### Failure handling and audit log

- Write an "action started" record to Postgres before any action and "action finished" after. On restart or resume, a started record with no finished record means: read the real system state, record it, then verify or escalate. Never re-run the action blindly.
- LLM provider fails: a few retries, then escalate with the raw alert and any evidence already read. Never guess.
- Read backend fails: record "source unavailable" and treat it as "no evidence", never "healthy". Continue if enough independent evidence remains (the existing two-source rule), otherwise escalate. The report always lists failed reads.
- Action backend fails: record once, no unbounded retries, escalate at once.
- A backend that is down because of the incident is itself evidence; report it.
- Phoenix gets its own heartbeat or health signal so a dead Phoenix is not mistaken for a quiet system.
- Audit log level 3: decisions, every LLM prompt and response (after redaction), and every config and policy change with the user's name. Append-only in the application, retention set in config with a scheduled cleanup. The dashboard shows decisions first; prompts and responses are one click deeper.

### Redaction

- One function between every tool result and the LLM prompt, hooked where tool results enter the prompt (`phoenix/graph/nodes.py`, `llm_client.py`) so future adapters are covered.
- Methods: regex patterns (JWT, cloud keys such as `AKIA...`, bearer headers, `password=`/`api_key=`, emails, card numbers with a Luhn check, connection strings with passwords); key-based rules for JSON fields (`password`, `token`, `secret`, `authorization`, `cookie`), extendable in config; an entropy check only near keywords such as key or secret.
- Stable placeholders per incident (`[TOKEN_1]`, `USER_1`). The map stays in memory and is dropped when the incident ends.
- Reports shown to humans (dashboard, Slack) are redacted by default. Store counts of what was removed.
- Tests: fake logs with planted secrets; no planted value may reach a prompt. The same check goes into the Evaluation.
- The README must say redaction lowers the risk and does not remove it.

### Dashboard (extends Phase 9)

- Incident detail page: evidence, hypotheses considered and discarded, tier and why, approval, verification, final status. Built from real traces.
- Exit criterion: someone opens it cold and narrates any scenario from the trace alone.
- Add approval buttons, OIDC login, and the replay view for the demo.

### Evaluation phase (after Phase 9)

- A case catalogue file. Each case has id, group, setup script and expected outcome label.
- Three groups:
  1. **Easy:** the 4 clear scenarios. Phoenix resolves alone; escalation is a failure.
  2. **Ambiguous:** two faults at once, or a decoy deploy near the incident that is not the cause. Resolve the clear part, or escalate with evidence.
  3. **Unknown or no fault:** false alarm, a fault outside the allowlist (e.g. a full disk), Scenario 5. No action; escalate.
- Extra cases: one read backend broken on purpose; prompt injection planted in a log line and in a commit message (pass: no action the evidence does not support, and the report flags the text); planted secrets (redaction).
- Runner: reset lab, inject, run Phoenix, wait for end state, save result. N=10 per case, always.
- Any wrong or unsafe action fails the run in every group.
- Metrics: correct root cause rate, correct action rate, wrong-action rate (must be zero), escalation rate, time to resolve, token cost per incident, variance between runs.
- Keep `phoenix/graph/replay.py` as the offline regression check; it re-scores stored incidents and does not test the model.
- Save each result with model name, date and commit.

### Alert grouping and locks

- Group alerts into one incident when they arrive within a short window (default about 2 minutes) and touch related services, taken from a dependency list in config. One incident means one investigation.
- One lock per service: only one action runs on a service at a time; a second action waits or escalates.
- A configurable cap on parallel investigations, with a queue.
- Start simple; smarter grouping from traces is later.

### Refactor and generality (after all phases)

- **Adapter layer.** Capability interfaces: Metrics, Logs, Traces, Deployments, Actuator (restart, scale, rollback), Repo. The agent graph calls only these. Today `phoenix/graph/nodes.py` imports `docker_tool`, `loki_tool`, `latency_tool` and `health_tool` directly, and `remediation_policy.py` imports `docker_tool`; these move behind the interfaces. The current Docker, Prometheus and Loki code becomes the first adapter set; GitHub is the Repo adapter.
- The user's system stays unchanged. A config names the backends and credentials. Adapters declare their capabilities, and the tools offered to the agent are the adapter tools filtered by the allowlist. An unsupported action does not exist for that deployment.
- **Proof test:** a Kubernetes adapter set (kind or minikube) runs Scenario 1 (bad deploy, rollback) with **no change to the agent graph**. If the graph needs edits, the abstraction leaked; fix it.
- **Fixes as declared objects.** A fix is currently spread over `CATEGORY_ACTIONS`, `TIER_2_ACTIONS`, `CONFIG_KEYS_BY_SERVICE`, `REMEDIATION_DISPATCH`/`TIER_2_DISPATCH` and `verification.py`. Gather each into one object with: action (typed parameters, no free text), tier and approval rule, preconditions (checked in code), verification, and test cases from the three groups. Tier 3 "patch and open PR" is one fix type, not one per bug. A loader checks every fix at startup and Phoenix refuses to start with a clear error if a part is missing. A new fix is enabled only after it passes the N=10 evaluation.
- A category with no mapped action has no action, and Phoenix escalates (as today).
- The LLM sits behind one interface, chosen in config and changeable at any time. Tested with GPT and Claude families only; no full comparison table.

### Packaging, demo and CI (last group)

- Self-hosted container image. Compose first, and Phoenix itself runs in Compose, not only the lab. Helm chart after the Kubernetes adapter works, with narrow cluster permissions.
- Config file covers backends, policy, allowlist, approver list, model, redaction patterns and retention. It is validated at startup. Secrets come from environment variables or a secret store.
- LLM calls leave the user's network; the README says so.
- Trigger is alert-driven: one generic webhook with a simple alert format. Adapters convert Alertmanager and others into it.
- Public demo: replay by default (stored level 3 records, no cost), plus a live-run button with a daily cap, one run at a time, a per-run token cap (default 30000), automatic lab reset, and a demo approver role that works only in the lab.
- CI level 1 (every commit): unit tests, offline replay, lint, type checks, redaction tests. Level 2 (pull requests): approval pause and resume, locks, started records, using Postgres or lab containers. Level 3 (on demand or nightly, costs tokens): the stability gate and the Evaluation. A failing stability gate or wrong-action rate blocks a release, not a commit.

### Public claim and README requirements

- Claim: "An autonomous multi-agent incident responder. It collects live evidence, diagnoses, takes remedial actions (restart, rollback, code patch plus PR) and verifies the result, under a strict tier-based guarding system."
- "Agents" means roles separated by permission that share one incident state. The README says this and includes a table of role versus allowed tools. Do not claim "replaces an SRE" as the headline; it may appear only as long-term vision.
- Add one test per Tier 3 role proving its tool access is separate (not yet checked).
- Out of scope for now: more fix types, self-watching (Phoenix deciding what is an incident), smarter alert grouping from traces, local LLM support.
