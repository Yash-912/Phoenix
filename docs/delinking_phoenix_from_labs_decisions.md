# Delinking Phoenix from the lab: decisions

Source: a design interview with the project owner (2026-12-25 to 2026-12-30). Every item below is a decision the owner made, except the build order in section 12, which was proposed and not objected to. Do not reopen a decision. If one blocks you, ask the owner.

Read first: `phoenix-v1-decisions.md`, `phoenix-implementation-plan.md`, `README.md`, `GLOSSARY.md`. This file adds to them. Where it differs from `phoenix-v1-decisions.md`, this file wins for the delinking work. The standing rules in section 2 of that file (gates sit outside the model, fail closed, tool output is data, redact before the LLM) still apply.

The release being built is **v1.0**.

## 1. Goal

Phoenix is currently tied to the checkout lab it was built against. The goal is an open-source Phoenix that someone attaches to their own project, and that does the site reliability work for that project. The lab was only a place to verify that things worked. It is no longer needed, so it is moved out of Phoenix and no longer maintained.

Phoenix v1.0 is approach B in the owner's naming: config-driven generalisation of the current stack. Approach A (a full adapter layer with Kubernetes) and approach C (a connector protocol such as MCP) come later.

## 2. Scope of v1.0

- Supported target: a project that runs on **Docker Compose**, with **Prometheus** metrics and **Loki** logs. Kubernetes, ECS and other backends are out of scope until approach A.
- The README says this plainly.
- All three remediation tiers ship, configured per service in `phoenix.yaml`: restart (Tier 1), rollback of a deployment or a config value (Tier 2), and a patch plus pull request (Tier 3).
- The lab is not part of the shipped product and is not kept passing. It is moved to `examples/lab/` as an unmaintained example, and the README says so.
- The lab's five scenarios are **not** an acceptance gate for v1.0.
- The second, foreign test app is not part of v1.0. It is built after the delinking ships (section 11). Until then the README says: delinked, not yet proven on a foreign app.

## 3. Why Phoenix is coupled today (facts, checked 2026-12-27 and 2026-12-30)

- Phoenix and the lab are one git repository. `REPO_ROOT = Path(__file__).resolve().parents[2]` is repeated in `repo_tool`, `git_tool`, `worktree_tool`, `patch_tool`, `github_tool` and `test_runner_tool`. Tier 3 reads, branches, patches and opens PRs against Phoenix's own repo.
- `repo_tool` assumes service source lives in `services/<name>`. The test runner is pinned to `phoenix/`, calls `sys.executable -m pytest` and pyflakes, and finds tests by scanning `phoenix/test_*.py`.
- Rollback is hardcoded: `ALLOWED_ROLLBACK_VERSIONS = {"v17", "v18"}` in `remediation_tool.py`, and config rollback only knows `auth-service` `DB_POOL_SIZE`. `chaos/lib/deployer.py` hardcodes `DEPLOYABLE_SERVICES`, `KNOWN_VERSIONS`, the image repo and the compose file, and it builds images from a `CHECKOUT_VERSION` build argument in the lab's compose file.
- Lab service names, ports and versions also appear in `remediation_policy.py`, `verification.py`, `llm_client.py`, `health_tool.py`, `scoring.py`, `rollback_target.py`, `config_rollback_target.py` and a few others. An audit of these is part of the work (section 12, step 3).
- The Prometheus alert rules and queries assume the metric names `http_requests_total` and `http_request_duration_seconds` with a `job` label. The lab's alert names are `HighErrorRate`, `HighLatency`, `ServiceDown` and `WorkerServiceMemoryGrowth`.
- The lab's payment service writes to Phoenix's own Postgres (database `phoenix`, role `payment_app`) through migrations `005_charges.sql` and `006_create_payment_role.sh`.
- The webhook reads `alert.labels["service"]` directly, so an alert without that label fails with a KeyError instead of being ignored.
- Deployment history is files on disk under `deployments/<service>/`, written by the chaos scripts (`chaos/lib/deploy_tracker.py`).
- The agent runs on the host, and rollback shells out to `docker compose` on the same machine. The socket proxy allows only `GET /containers/{name}/json` plus `POST` restart, pause and unpause, so a container cannot recreate a service through it.

## 4. Repository layout

- One monorepo.
- Phoenix core stays in `phoenix/`.
- The lab (`services/`, `chaos/`, its compose file, its alert rules) moves to `examples/lab/`. It is not maintained and may stop working.
- Phoenix must never import from or reference the lab. A test enforces this.
- Phoenix's own database is the only database. Migrations `005` and `006` leave `phoenix/db/init/`, the lab's payment database is disabled and has no replacement, and Phoenix's schema holds nothing from the lab. The lab's payment service will not work.

## 5. Configuration: `phoenix.yaml`

One file names everything that is specific to a user's system. It is validated at startup, and Phoenix refuses to start with a clear error if a required part is missing or invalid. Secrets come from environment variables, never from the file.

A **service** is one container of the user's own application that Phoenix protects. It is not Phoenix's own observability. Services are listed under `services`, and a service that is not listed is invisible to Phoenix.

```yaml
backends:
  prometheus: http://prometheus:9090
  loki: http://loki:3100

services:
  - name: checkout            # written once
    restart: true
    repo:
      path: /repos/shop
      source_dir: checkout
      install_command: pip install -r requirements.txt
      test_command: pytest
```

It holds:

- **Backends.** The Prometheus and Loki URLs and the compose project path and file.
- **Services**, each with one `name`. The container name, compose service, Prometheus `job`, alert label value and Loki selector all default to the name, and each can be overridden.
- **Per service:** whether restart is allowed; the config keys allowed for config rollback; the `repo` block for Tier 3 (section 8); and overrides of the default queries and selectors.
- **Alerts.** An allowlist of alert names and the name of the service label (section 6).
- **Metric queries.** Templates with a `{service}` placeholder for error rate, p95 latency, request rate, `up` and memory. Defaults match the standard names (`http_requests_total`, `http_request_duration_seconds`, label `job`). Any service can override any query.
- **Log selectors.** A Loki selector template per service. The default is `{container="{service}"}`, and it can be overridden.
- **Actuator.** The driver and its settings (section 9).
- **Soak window** for the good-deployment check (section 7).
- **Policy.** The execution policy, approver list and approval TTL already read from environment variables remain, and are named here so one file describes an install.
- **Model.** The LLM endpoint settings.

`phoenix check-config` is the "run before live". It checks that every name resolves to something real, and it runs every configured query and selector against the user's Prometheus and Loki, reporting which return data and which return nothing. A wrong name or query is caught on day one, not during an incident.

## 6. Which alerts Phoenix handles

An incoming alert is investigated only when both hold:

1. Its service label matches a service in `phoenix.yaml`. The label key defaults to `service` and is configurable.
2. Its `alertname` is in the `alerts` allowlist. The built-in default is `HighErrorRate`, `HighLatency` and `ServiceDown`. Users add their own names, such as a memory alert.

Anything else is recorded as ignored, with the reason, and shown on the dashboard. This includes an alert with no service label. The webhook never returns 500 for it, and Phoenix never investigates it.

## 7. Deployment markers and "last known good"

**Why markers, not Docker history.** A marker is a record written by whoever deploys: at time T, service S went from X to Y, with the image reference, the git ref, a snapshot of the allowed config keys, and what it replaced. It states intent and order. Docker history only says what is running now, or the build layers of one image. It keeps no ordered list of deployments, and tags such as `latest` are overwritten and old images pruned. Rollback needs the marker record. A marker is never proof of what is running. Only the running container answers that, so Phoenix re-reads the container after acting.

**Storage.** Markers are a Postgres table (migration `011`) with a state of `unverified`, `good` or `bad`, replacing the files on disk.

**Writing a marker.** `POST /deployments` with `{service, image, ref, config}`. The user's deploy step calls it. Phoenix stores the time and a link to the marker it replaced. Phoenix writes its own marker for a rollback so the history stays truthful. Phoenix does not detect deployments by itself in v1.0.

**Baseline.** Onboarding includes a baseline step. Phoenix records one marker from the container running now, and the user explicitly confirms it as `good`. Without a baseline the first rollback has no target.

**When a marker is `good`.** The rule in v1.0 is simple: after the soak window (default 10 minutes), Phoenix queries Prometheus's built-in `ALERTS` series for the service over the window. The marker is `good` if no alert carrying that service's label fired, including alerts that are not on the allowlist. The check does not depend on Phoenix having received the webhook. If an alert fired, the marker stays `unverified` and is never a rollback target. A dashboard "mark good" override is allowed as a manual action.

**Known limitation.** A quiet service that is broken but raises no alert passes the window and is called `good`. A stricter check (a request-count floor and a comparison with the pre-deploy baseline) is deferred.

**Rolled back is `bad`.** A marker that Phoenix rolled back from is `bad` forever and can never be a rollback target. With no `good` marker older than the suspect one, Phoenix escalates.

**Rollback target.** Code picks it: the newest `good` marker older than the suspect one. The model never chooses a version. This replaces `ALLOWED_ROLLBACK_VERSIONS`. Config rollback restores the allowed keys from the snapshot in the last `good` marker, and the keys come from `phoenix.yaml`.

**Unrecorded deployments.** If the image a service is running differs from its newest marker, someone deployed without calling `POST /deployments`. Phoenix refuses a deployment rollback in that case, records why, and escalates. It never rolls back to a marker that does not match the live state.

**Config snapshots and secrets.** A snapshot holds only the keys listed in the service's `config_keys` in `phoenix.yaml`, so nothing is captured by accident. The user decides what is safe by listing it. Phoenix does not guess from key names or scan values for credentials. Config rollback is for non-secret values such as pool sizes, timeouts and feature flags, it cannot undo a change to a secret (Phoenix escalates), and the README says the user is responsible for what they list. The actuator still checks that a value is well-formed (section 9), which is a format check, not secret detection.

## 8. Tier 3 against a foreign repo

- Each service in `phoenix.yaml` has a `repo` block: `path` (a local clone), `source_dir` (where the service's code lives inside the clone), `base_branch`, `install_command`, `test_command`, and optionally `lint_command`.
- v1.0 supports **Python repos only**. The install and test commands run in a fresh virtualenv inside the Phoenix container, with the scrubbed environment. Other languages are documented as unsupported.
- Phoenix creates a git worktree of that clone, patches there, runs the declared tests and opens the PR with `gh` against that clone's remote.
- The user supplies the GitHub credentials, scoped to that repo. This is how Phoenix delivers a Tier 3 fix.
- Phoenix still cannot merge or approve. Tier 3 always stops at a PR.
- `REPO_ROOT` is removed from all six tools. Paths come from the service's repo block.

## 9. Acting on the system: the Actuator

**Problem.** Rolling back means recreating a container. The Docker API's `create` call takes an arbitrary body, which could mount the host or run privileged, and an HAProxy allowlist can filter by path but not by body. Widening the socket proxy is therefore rejected.

**Where a rollback happens.** In the user's own compose stack: the same project, network and container names. Phoenix never edits the user's compose file, because it is their source of truth. Instead it layers a small Phoenix-owned override file over theirs (compose lets a later file win) that sets only `image`, `environment` and `pull_policy: never`, and runs a fixed `docker compose -f <user file> -f <override> up -d --no-deps --no-build <service>`. When a marker is written, the image it names is also tagged `phoenix-keep/<service>:<marker id>`, so `docker image prune -a` cannot delete a rollback target. The README warns that the user's next `compose up` returns to the version in their own file and undoes the rollback. The real fix is reverting the bad commit.

**Design.** Phoenix's code knows one interface, `Actuator`, with three operations: `restart(service)`, `redeploy(service, image)` and `set_config(service, key)`. The user chooses one driver in `phoenix.yaml`:

- **`builtin`.** A small separate actuator container holds the real Docker access, and Phoenix never touches the socket. It exposes only the three fixed actions. It validates every argument against the allowlist derived from `phoenix.yaml` and runs only the fixed compose command above, with no free text. It sits on an internal Compose network with no published port, requires a bearer secret, runs one action at a time, logs every call, has a read-only filesystem and no shell, and uses only an image already present locally, so it never pulls an arbitrary image. Its code must stay small and well tested, because it holds root-equivalent access.
- **`webhook`.** Phoenix sends a signed JSON request to the user's own system: `{service, action, image, incident_id, timestamp}` with an HMAC signature. That could be a GitHub Actions `workflow_dispatch`, a Jenkins job or a script. The user's pipeline does the redeploy with its own credentials, and Phoenix holds none. Keeping the old image available is then the user's responsibility.
- **`ssh`.** A forced-command SSH driver is documented as a later option and not built in v1.0. It would need sshd on the host, which a Windows Docker Desktop host does not have by default.

Both drivers ship as **alternatives**: an install uses one. A "preflight" step is reserved for later: an optional `actuator.preflight_webhook` through which the user's system answers allow or deny before the builtin actuator runs. It is not built in v1.0, but the interface must not prevent it.

**The builtin actuator's interface.** Phoenix's permission to call the actuator's HTTP API is separate from Docker's own `POST`. The actuator container holds the Docker socket, the Docker CLI with the compose plugin, the user's compose directory (read-only), a writable folder for override files, a read-only copy of the validated `phoenix.yaml` and a bearer secret. Its endpoints are fixed:

- `POST /restart {service}`
- `POST /redeploy {service, marker_id}`
- `POST /set-config {service, key, value}`
- `POST /keep {service, marker_id}`

Nothing free-form reaches Docker. `service` must be in the allowlist from `phoenix.yaml`. `/redeploy` takes a marker id, not an image: the actuator builds the tag `phoenix-keep/<service>:<marker_id>` itself and checks it exists locally. `/keep` tags the image the service's container is currently running, found by the actuator through inspection, never one named by Phoenix. `key` must be in the service's `config_keys`. `value` must match a strict character pattern. The compose command is a fixed argument list run without a shell. The actuator has no database access, so it cannot confirm a `/set-config` value came from a real snapshot. A compromised Phoenix could set an allowlisted key to a wrong non-secret value, and the blast radius stops there. A bug in the actuator would be root-equivalent, so it stays small, has no shell, and has tests for hostile inputs.

**Started and finished records.** Every actuator call writes an "action started" row to the audit log before it runs and an "action finished" row after. On a watcher restart, a started row with no finished row means Phoenix reads the real state, records it, and verifies or escalates. It never re-runs the action.

**Unchanged order of events.** Code picks the target from a `good` marker. In `guarded` mode a person approves. Phoenix re-reads the real state just before acting. The driver acts. Phoenix then verifies independently.

**Independent verification.** After any redeploy, Phoenix re-reads the running image through the read-only socket proxy and checks live metrics. It never accepts a driver's own success message as proof. If the image does not match within a timeout, it escalates. A future Kubernetes driver is another driver behind the same interface, which is the seed of approach A.

## 10. Runtime

- Phoenix runs as its own Compose stack: the API, the watcher, Postgres and the optional Slack bridge, plus the actuator when the `builtin` driver is chosen. This replaces "the agent runs on the host" in the README.
- The watcher container mounts the user's compose project directory and their repo clones.
- The socket proxy becomes read-only (`GET` only) once the actuator exists. The `POST` restart, pause and unpause rules are removed. All writes go through the actuator or the user's webhook, so a `webhook` install gives Phoenix no Docker write path. The two credential sets stay separate: read-only for investigation, a narrow set for actions.
- The user's only required change to their own stack is one Alertmanager receiver pointing at Phoenix, plus their own alert rules carrying the service label.

## 11. Deferred

- **The second foreign app.** A small Compose app in a separate GitHub repo, outside the monorepo, built after the delinking ships. It would have different service names and ports, deliberately non-default metric names so the query templates are exercised, a real test suite, and its own bad-deploy and slow-query injections. Phoenix would point at it through `phoenix.yaml`, a local clone path and the owner's GitHub token. Rollback and a real PR run against that repo. The owner creates the empty repo and the token. Errors it finds are fixed after.
- The stricter good-deployment check, the CI verdict endpoint, Phoenix detecting deployments by watching containers, the SSH driver and the preflight webhook.
- Maintaining the lab or its scenarios as a regression suite.
- Approach A (the adapter layer and Kubernetes) and approach C (a connector protocol).

## 12. Build order

Each step ends with Phoenix's own tests passing.

1. Move the lab to `examples/lab/`, move migrations `005` and `006` out of `phoenix/db/init/`, disable the lab's payment database, and add the test that Phoenix never imports from the lab.
2. Add the `phoenix.yaml` schema, loader and startup validation.
3. Audit and remove hardcoded service names, ports and prompt references.
4. Add the alert allowlist and the service-label handling.
5. Add the Postgres markers table (migration `011`), the deployments endpoint, the good and bad rules and the baseline onboarding step.
6. Roll back from markers: remove `ALLOWED_ROLLBACK_VERSIONS` and restore config from the snapshots.
7. Add the `Actuator` interface, the `builtin` actuator container with the override-file mechanism, the `webhook` driver, the independent image check, the started and finished audit rows, and the read-only socket proxy.
8. Give Tier 3 per-service repo blocks and remove `REPO_ROOT`.
9. Add the query and selector templates and `phoenix check-config`.
10. Containerise the Phoenix stack, rewrite the README, and finish with the full non-live test suite green.

## 13. Working rules for the implementing agent

- Do one step at a time. State the plan, then implement with tests first.
- Do not commit unless the owner asks. When you commit: no Claude or co-author attribution lines. The owner is the only author.
- Keep new comments and naming in the style of the surrounding code.
- If a rule here conflicts with the code, report it. Do not silently pick one.
- The README must keep saying that redaction (when built) lowers the risk and does not remove it, and that LLM calls leave the user's network.
