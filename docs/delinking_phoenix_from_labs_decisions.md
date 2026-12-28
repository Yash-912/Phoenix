# Delinking Phoenix from the lab: decisions

Source: a design interview with the project owner (2026-12-25 to 2026-12-28). Every item below is a decision the owner made, except the build order in section 12, which was proposed and not objected to. Do not reopen a decision. If one blocks you, ask the owner.

Read first: `phoenix-v1-decisions.md`, `phoenix-implementation-plan.md`, `README.md`. This file adds to them. Where it differs from `phoenix-v1-decisions.md`, this file wins for the delinking work. The standing rules in section 2 of that file (gates sit outside the model, fail closed, tool output is data, redact before the LLM) still apply.

## 1. Goal

Phoenix is currently tied to the checkout lab it was built against. The goal is an open-source Phoenix that someone attaches to their own project, and that does the site reliability work for that project. The lab becomes one worked example of such a project.

Phoenix v0.1 is B in the owner's naming: config-driven generalisation of the current stack. A (a full adapter layer with Kubernetes) and C (a connector protocol such as MCP) come later.

## 2. Scope of v0.1

- Supported target: a project that runs on **Docker Compose**, with **Prometheus** metrics and **Loki** logs. Kubernetes, ECS and other backends are out of scope until approach A.
- The README says this plainly.
- All three remediation tiers ship, configured per service in `phoenix.yaml`: restart (Tier 1), rollback of a deployment or a config value (Tier 2), and a patch plus pull request (Tier 3).
- The five lab scenarios are demo only. They are not part of the shipped product.
- The second, foreign test app is **not** part of v0.1. It is built after the delinking ships (section 11). Until then the README says: delinked, with the lab as a worked example, not yet proven on a foreign app.

## 3. Why Phoenix is coupled today (facts, checked 2026-12-27)

- Phoenix and the lab are one git repository. `REPO_ROOT = Path(__file__).resolve().parents[2]` is repeated in `repo_tool`, `git_tool`, `worktree_tool`, `patch_tool`, `github_tool` and `test_runner_tool`. Tier 3 reads, branches, patches and opens PRs against Phoenix's own repo.
- `repo_tool` assumes service source lives in `services/<name>`. The test runner is pinned to `phoenix/`.
- Rollback is hardcoded: `ALLOWED_ROLLBACK_VERSIONS = {"v17", "v18"}` in `remediation_tool.py`, and config rollback only knows `auth-service` `DB_POOL_SIZE`.
- Lab service names, ports and versions also appear in `remediation_policy.py`, `verification.py`, `llm_client.py`, `health_tool.py`, `scoring.py`, `rollback_target.py`, `config_rollback_target.py` and a few others. An audit of these is part of the work (section 12, step 3).
- The Prometheus alert rules and queries assume the metric names `http_requests_total` and `http_request_duration_seconds` with a `job` label.
- Deployment history is files on disk under `deployments/<service>/`, written by the chaos scripts (`chaos/lib/deploy_tracker.py`).
- The agent runs on the host, and rollback shells out to `docker compose` on the same machine. The socket proxy allows only `GET /containers/{name}/json` and `POST` restart, pause and unpause, so a container cannot recreate a service through it.

## 4. Repository layout

- One monorepo.
- Phoenix core stays in `phoenix/`.
- The lab (`services/`, `chaos/`, its compose file, its alert rules and its config) moves to `examples/lab/`.
- Phoenix must never import from or reference the lab. A test enforces this.
- The lab's own `examples/lab/phoenix.yaml` goes through the same code path as any foreign app. No lab-only special cases remain.

## 5. Configuration: `phoenix.yaml`

One file names everything that is specific to a user's system. It is validated at startup, and Phoenix refuses to start with a clear error if a required part is missing or invalid. Secrets come from environment variables, never from the file.

It holds:

- **Services.** The list Phoenix may touch. A service that is not listed is invisible to Phoenix.
- **Per service:** whether restart is allowed; the config keys allowed for config rollback; the `repo` block for Tier 3 (section 8); and any overrides of the default queries and selectors.
- **Alerts.** An allowlist of alert names (section 6).
- **Metric queries.** Templates with a `{service}` placeholder for error rate, p95 latency, request rate, `up` and memory. Defaults match the standard names (`http_requests_total`, `http_request_duration_seconds`, label `job`). Any service can override any query.
- **Log selectors.** A Loki selector template per service. The default is `{container="{service}"}`, and it can be overridden.
- **Backends.** The Prometheus and Loki URLs and the compose project path.
- **Actuator.** The driver and its settings (section 9).
- **Soak window and tolerances** for the good-deployment check (section 7).
- **Policy.** The execution policy, approver list and approval TTL already read from environment variables remain, and are named here so one file describes an install.
- **Model.** The LLM endpoint settings.

`phoenix check-config` is the "run before live". It runs every configured query and selector against the user's Prometheus and Loki and reports which ones return data and which return nothing. A wrong query is caught on day one, not during an incident.

## 6. Which alerts Phoenix handles

An incoming alert is investigated only when both hold:

1. Its `service` label matches a service in `phoenix.yaml`.
2. Its `alertname` is in the `alerts` allowlist. The default list is `HighErrorRate`, `HighLatency`, `ServiceDown` and `HighMemory`.

Anything else is recorded as ignored, with the reason, and shown on the dashboard. Phoenix never investigates it.

## 7. Deployment markers and "last known good"

**Why markers, not Docker history.** A marker is a record written by whoever deploys: at time T, service S went from X to Y, with the image digest and tag, the git ref, a snapshot of the allowed config keys, and what it replaced. It states intent and order. Docker history only says what is running now, or the build layers of one image. It keeps no ordered list of deployments, and tags such as `latest` are overwritten and old images pruned. Rollback needs the marker record. A marker is never proof of what is running. Only the running container answers that, so Phoenix re-reads the container after acting.

**Storage.** Markers move from files on disk to a Postgres table (migration `011`) with a state of `unverified`, `good` or `bad`. The lab's chaos scripts call the new endpoint instead of writing files, so the lab uses the same path as a real user.

**Writing a marker.** `POST /deployments` with `{service, image, ref, config}`. The user's deploy step calls it. Phoenix stores the time and a link to the marker it replaced. Phoenix writes its own marker for a rollback so the history stays truthful.

**Baseline.** Onboarding includes a baseline step. Phoenix records one marker from the container running now, and the user explicitly confirms it as `good`. Without a baseline the first rollback has no target.

**When a marker is `good`.** The active metrics check is the only gate in v0.1:

- After the soak window (a configured number of minutes), Phoenix queries Prometheus.
- The marker is `good` if error rate and p95 latency are within a configured tolerance of the pre-deploy baseline, and the request count meets a configured minimum.
- With too little traffic the marker stays `unverified`. Silence is never treated as health.
- Any alert for the service inside the window blocks `good`.
- A marker that Phoenix rolled back from is `bad` forever and can never be a rollback target.
- With no `good` marker older than the suspect one, Phoenix escalates.
- A dashboard "mark good" override is allowed as a manual action.

**CI verdict: deferred.** The owner will consider a CI endpoint at a later stage. When added, it may only veto: a `bad` verdict marks a marker bad at once, and a `good` verdict never skips the window.

**Rollback target.** Code picks it: the newest `good` marker older than the suspect one. The model never chooses a version. This replaces `ALLOWED_ROLLBACK_VERSIONS`. Config rollback restores the allowed keys from the snapshot in the last `good` marker, and the keys come from `phoenix.yaml`.

## 8. Tier 3 against a foreign repo

- Each service in `phoenix.yaml` has a `repo` block: `path` (a local clone), `base_branch`, `test_command`, and optionally `lint_command`.
- Phoenix creates a git worktree of that clone, patches there, runs the declared tests in the scrubbed environment and opens the PR with `gh` against that clone's remote.
- The user supplies the GitHub credentials, scoped to that repo. This is how Phoenix delivers a Tier 3 fix.
- Phoenix still cannot merge or approve. Tier 3 always stops at a PR.
- `REPO_ROOT` is removed from all six tools. Paths come from the service's repo block.

## 9. Acting on the system: the Actuator

**Problem.** Rolling back means recreating a container. The Docker API's `create` call takes an arbitrary body, which could mount the host or run privileged, and an HAProxy allowlist can filter by path but not by body. Widening the socket proxy is therefore rejected.

**Design.** Phoenix's code knows one interface, `Actuator`, with three operations: `restart(service)`, `redeploy(service, digest)` and `set_config(service, key)`. The user chooses one driver in `phoenix.yaml`:

- **`builtin`.** A small separate actuator container holds the real Docker access, and Phoenix never touches the socket. It exposes only the three fixed actions. It validates every argument against the allowlist derived from `phoenix.yaml`, and it runs a fixed `docker compose up -d --no-deps --no-build` with no free text. It sits on an internal Compose network with no published port, requires a bearer secret, runs one action at a time, logs every call, has a read-only filesystem and no shell, and uses only an image digest already present locally, so it never pulls an arbitrary image. Its code must stay small and well tested, because it holds root-equivalent access.
- **`webhook`.** Phoenix sends a signed JSON request to the user's own system: `{service, action, digest, incident_id, timestamp}` with an HMAC signature. That could be a GitHub Actions `workflow_dispatch`, a Jenkins job or a script. The user's pipeline does the redeploy with its own credentials, and Phoenix holds none.
- **`ssh`.** A forced-command SSH driver is documented as a later option and not built in v0.1. It would need sshd on the host, which a Windows Docker Desktop host does not have by default.

Both drivers ship as **alternatives**: an install uses one. A "preflight" step is reserved for later: an optional `actuator.preflight_webhook` through which the user's system answers allow or deny before the builtin actuator runs. It is not built in v0.1, but the interface must not prevent it.

**Unchanged order of events.** Code picks the target from a `good` marker. In `guarded` mode a person approves. Phoenix re-reads the real state just before acting. The driver acts. Phoenix then verifies independently.

**Independent verification.** After any redeploy, Phoenix re-reads the running image digest through the read-only socket proxy and checks live metrics. It never accepts a driver's own success message as proof. If the digest does not match within a timeout, it escalates. A future Kubernetes driver is another driver behind the same interface, which is the seed of approach A.

## 10. Runtime

- Phoenix runs as its own Compose stack: the API, the watcher, Postgres and the optional Slack bridge, plus the actuator when the `builtin` driver is chosen. This replaces "the agent runs on the host" in the README.
- The watcher container mounts the user's compose project directory and their repo clones.
- The read-only socket proxy stays for investigation. The two credential sets stay separate: read-only for investigation, a narrow set for actions.
- The user's only required change to their own stack is one Alertmanager receiver pointing at Phoenix, plus their own alert rules.

## 11. Deferred

- **The second foreign app.** A small Compose app in a separate GitHub repo, outside the monorepo, built after the delinking ships. It would have different service names and ports, deliberately non-default metric names so the query templates are exercised, a real test suite, and its own bad-deploy and slow-query injections. Phoenix would point at it through `phoenix.yaml`, a local clone path and the owner's GitHub token. Rollback and a real PR run against that repo. The owner creates the empty repo and the token. Errors it finds are fixed after.
- The CI verdict endpoint, the SSH driver and the preflight webhook (sections 7 and 9).
- Approach A (the adapter layer and Kubernetes) and approach C (a connector protocol).

## 12. Build order

Each step ends with the lab's tests still passing.

1. Move the lab to `examples/lab/` and add the test that Phoenix never imports from it.
2. Add the `phoenix.yaml` schema, loader and startup validation. The lab's config reproduces today's hardcoded values.
3. Audit and remove hardcoded service names, ports and prompt references.
4. Add the alert allowlist.
5. Add the Postgres markers table (migration `011`), the deployments endpoint, the good and bad rules and the baseline onboarding step.
6. Roll back from markers: remove `ALLOWED_ROLLBACK_VERSIONS` and restore config from the snapshots.
7. Add the `Actuator` interface, the `builtin` actuator container, the `webhook` driver and the independent digest check.
8. Give Tier 3 per-service repo blocks and remove `REPO_ROOT`.
9. Add the query and selector templates and `phoenix check-config`.
10. Containerise the Phoenix stack, rewrite the README, and re-run the five lab scenarios live as the acceptance check. The refactor touches the rollback and Tier 3 paths they depend on.

## 13. Working rules for the implementing agent

- Do one step at a time. State the plan, then implement with tests first.
- Do not commit unless the owner asks. When you commit: no Claude or co-author attribution lines. The owner is the only author.
- Keep new comments and naming in the style of the surrounding code.
- The working tree has uncommitted changes (`.gitignore`, `phoenix-implementation-plan.md`, `phoenix/test_modules_define_what_they_use.py`) and untracked docs. Ask the owner before you commit or revert them.
- If a rule here conflicts with the code, report it. Do not silently pick one.
- The README must keep saying that redaction (when built) lowers the risk and does not remove it, and that LLM calls leave the user's network.
