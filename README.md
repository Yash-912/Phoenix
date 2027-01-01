# Phoenix

Phoenix is an agentic reliability engineer. You attach it to your own running project. It is given an objective, resolve the incident and restore the SLO, rather than a runbook. It investigates telemetry, deployment history and source code, tests competing root-cause hypotheses, and picks the least invasive remediation the evidence supports.

The remediation tiers, from least to most permanent:

| Tier | Action | Examples |
|---|---|---|
| 1. Mitigate | Act on a running container | restart a service |
| 2. Recover | Reverse a specific change | redeploy the last good marker's image, restore a config value from the last good marker |
| 3. Fix | Change the code | generate a scoped patch, run your tests, open a pull request (a human merges) |

All three tiers are configured per service in `phoenix.yaml`. Phoenix can also decide not to act. When no hypothesis has two independent sources behind it, a run ends in `insufficient_evidence` and escalates, and no remediation is reached.

**Supported target in v1.0:** a project that runs on Docker Compose, with Prometheus metrics and Loki logs, and Python code for Tier 3. Nothing else is supported yet. See [Known limitations](#known-limitations).

**Delinked, not yet proven on a foreign app.** Phoenix was built against a small lab of its own. In v1.0 it no longer depends on that lab, but it has not yet been attached to a project other than the lab. Treat the first real attachment as the test. See [What has been verified](#what-has-been-verified).

The product requirements are in [phoenix-prd.md](phoenix-prd.md) and the build sequence is in [phoenix-implementation-plan.md](phoenix-implementation-plan.md). The decisions behind v1.0 are in [docs/phoenix-v1-decisions.md](docs/phoenix-v1-decisions.md) and [docs/delinking_phoenix_from_labs_decisions.md](docs/delinking_phoenix_from_labs_decisions.md). Terms used below are defined in [GLOSSARY.md](GLOSSARY.md).

## Status

### What has been done

- **Everything specific to your project lives in `phoenix.yaml`.** All three tiers are driven by it: the services Phoenix protects, the backends, per-service queries and selectors, the alert settings, the actuator, the soak window, the execution policy and the model. Phoenix refuses to start, naming the field, if the file is invalid. Secrets are never written in it: a `*_env` setting holds the name of an environment variable. See `phoenix.example.yaml`.
- **The alert allowlist.** An alert opens an incident only when its service label names a service listed in `phoenix.yaml` and its alert name is on the allowlist (`HighErrorRate`, `HighLatency` and `ServiceDown`, plus `alerts.extra_names`). Anything else, including an alert with no service label, is recorded as ignored with the reason, listed at `GET /alerts/ignored` and on the dashboard, and never investigated.
- **Markers and the good rule.** Your deploy step records each deployment as a marker (`POST /deployments`). A marker starts unverified. After the soak window (default 600 seconds, `soak_window_seconds`), Phoenix asks Prometheus's `ALERTS` series whether any alert carrying that service's label fired in the window. If none did, the marker is good. Only a good marker can be a rollback target, a marker Phoenix rolls back from becomes bad and is never a target again, and code, not the model, picks the target. An approver can mark an unverified marker good by hand.
- **Both actuator drivers.** The actuator offers restart, redeploy and set-config, and you choose one driver in `phoenix.yaml`. `builtin` is a small separate container that holds the Docker access and runs only a fixed `docker compose` command. `webhook` sends a signed request to your own pipeline and Phoenix holds no Docker write access. After a redeploy, Phoenix re-reads the running image through the read-only socket proxy and does not accept the driver's own success message. See [Choose a driver](#4-choose-a-driver).
- **`check-config`.** `python -m phoenix check-config` checks that every service's container, compose service and Prometheus job exist, and that every metric query and log selector returns data, before you go live.
- **Per-service Tier 3.** Each service has a `repo` block (clone path, source directory, base branch, install and test commands). Phoenix cuts a git worktree of your clone, patches it, runs your tests with a scrubbed environment and opens a pull request with `gh`. It can open a pull request and comment on one. There is no merge or approve function.
- **Phoenix's own Compose stack.** `docker-compose.yml` at the repository root runs the API, the watcher, Postgres, a read-only Docker socket proxy and the actuator, with the Slack bridge behind a profile. Phoenix no longer runs on the host.
- **The execution policy and approvals.** `guarded` (the default) holds Tier 2 for a person, and `autonomous_lab` does not. An unanswered request expires into an escalation, never an approval. See [Execution policy and approvals](#execution-policy-and-approvals).
- **Incident memory.** When an incident reaches a terminal status, a compact record is written to `incident_memory`. A later incident on the same service with the same root-cause category gets a "matches incident #X" note in the audit trail, written after the run finishes so it never influences scoring or the action taken.
- **The dashboard.** A static page served by the API at `/dashboard/` that lists incidents, narrates each investigation from its audit trail, lists ignored alerts and markers, and shows pending approvals. It is read-only apart from the approve, deny and mark-good buttons, which need `PHOENIX_APPROVAL_TOKEN`.
- **Slack approvals.** An optional outbound-only bridge. See [Slack approvals](#slack-approvals).
- **Offline replay** (`python -m phoenix.graph.replay`): re-scores stored incidents with the current evidence logic, without calling a model.

Tools that the lab-era agent had and that are gone: the pause, resume and clear-cache tools were removed, and the socket proxy's write rules went with them. Phoenix's `restart`, `redeploy` and `set-config` now go through the actuator only.

### What has been verified

- **Offline tests.** On 2027-01-02 the non-live suite, run from the repository root with `python -m pytest -q -p no:cacheprovider` on Python 3.12.4, gave **2596 passed, 6 skipped, 0 failed** in 2 minutes 36 seconds. This needs no containers, database, model or GitHub access. The 6 skips are modules or tests whose optional dependency or host feature is missing. `pytest.ini` deselects tests marked `live`, and the suite now has none to deselect, because the lab's live tests moved out with the lab.
- **The 2026-12-24 live lab run.** Before the lab was moved, Phoenix was run live against it in `autonomous_lab` mode, with the results in [docs/live-test-results-2026-12-24.md](docs/live-test-results-2026-12-24.md). These were **single runs, not the ten-run stability gate**. The bad deployment and config regression scenarios each passed three times, and the ambiguous blip ended in `insufficient_evidence` three times (one with warnings). The slow-query and memory-leak scenarios reached a scoped patch that passed tests, but both found an existing pull request and stopped for a person, so opening a new pull request was not exercised. One slow-query run failed first (a missing test dependency), and one direct run failed for lack of a deployment marker. Guarded approval, denial and expiry were each run once. That run was against the lab's old hardcoded design, before delinking, so it says little about the current code paths.
- **The lab is now unmaintained.** It moved to [examples/lab/](examples/lab/README.md) and is kept as a reference only. It is not part of the product, not part of the test suite, and may stop working. Its payment service is disabled. The lab's five scenarios are not an acceptance gate for v1.0, and this README no longer claims they pass.

### What has NOT been verified

- **No Docker image was built and no stack was started** in the work that produced this release. The root `docker-compose.yml`, the four Dockerfiles and the actuator's `include` have been checked by tests that read and validate the files, never by running them.
- **Nothing has been run against a live Postgres, Prometheus or Loki** in that work. `check-config`, `baseline` and the soak check were tested against fakes.
- **No foreign app has been tried.** Phoenix has not been attached to any project but the lab. Assumptions about real compose files, metric names and deploy steps may fail, and the second application exists to find out.
- The `builtin` actuator's real `docker compose` call, the `webhook` driver against a real receiver, and a Tier 3 pull request on a foreign repository have not been run live.

## How it works

```
Alertmanager --> phoenix-api --> incidents table (Postgres)
                                        |
                          watcher polls for uninvestigated incidents
                                        v
   observer --> diagnoser --> router --> remediator --> verifier
   (tools)      (scoring)       |            |             |
                                |            |             +--> resolved / re-investigate
                                |            +--> approval gate (Tier 2, guarded mode)
                                |            +--> actuator (restart, redeploy, set config)
                                +--> Tier 3 subgraph (investigate, patch, validate, open PR)
                                +--> escalated / insufficient_evidence
```

- **Observer** calls read-only tools: Prometheus metrics, Loki logs, container health, deployment history, git. The queries and selectors come from `phoenix.yaml`, with defaults for the standard names.
- **Diagnoser** scores hypotheses by how many independent evidence sources support them, instead of asking the model to guess. The confidence threshold is 0.75, and a run is capped at 5 iterations and a token budget.
- **Router** applies the confidence threshold, the token budget and the iteration cap.
- **Remediator** maps the root-cause category to an action through a fixed table in `phoenix/graph/remediation_policy.py`, re-reads the live state before acting, and asks for approval when the execution policy requires it. A rollback target is the newest good marker older than the suspect one. If the running image differs from the newest marker, someone deployed without reporting it, and Phoenix refuses to roll back and escalates.
- **Verifier** checks recovery against live signals, not against the service's own `/health` claim.
- **Tier 3** investigates the service's code, generates a scoped patch in a git worktree of your clone, runs your tests with a scrubbed environment and opens a pull request through `gh`.
- Every tool call and decision is written to an append-only `audit_log`, and every actuator call writes a started row before it runs and a finished row after. The database role the agent uses has `SELECT` and `INSERT` only on that table, and on `incident_memory`.

The model proposes a hypothesis and names its category. Code decides the threshold, the action, its target, whether approval is needed, execution and verification.

## Attach a project

Phoenix joins your system. It does not run it, and it never edits your compose file. The steps are in this order because each one needs the one before it.

### 1. Write `phoenix.yaml`

Copy `phoenix.example.yaml` to `phoenix.yaml` and edit the names. A service is named once and its container, compose service, Prometheus job and alert label value default to that name. A service that is not listed is invisible to Phoenix.

Each service can set `restart` (whether Tier 1 may restart it), `config_keys` (the keys config rollback may restore), a `repo` block for Tier 3, `health_url` and `business_url` for verification (neither is guessed), and `queries` and `selector` overrides. Query and selector templates use a `{service}` placeholder, and the defaults match `http_requests_total`, `http_request_duration_seconds` and the `job` label. `backends.compose` (project and file) is required by the `builtin` driver, and the file path must be under `/compose`, where the stack mounts `COMPOSE_DIR`.

### 2. Start the stack

```
cp .env.example .env
cp phoenix.example.yaml phoenix.yaml     # then edit it
docker compose up -d                      # add --profile slack for the Slack bridge
```

Needs Docker Compose 2.20 or newer. In `.env`, set the database passwords, the three `LLM_*` values, `COMPOSE_DIR` (the folder holding your own compose file), `REPOS_DIR` (the folder holding your repo clones), `DOCKER_GID` (the host's docker group id) and the tokens in the table under [Configuration and environment](#configuration-and-environment). The URLs in `phoenix.yaml` for Prometheus, Loki and your health endpoints must be reachable from the `phoenix-net` network. To join a network of your own, attach `phoenix-api` and `phoenix-watcher` to it in a `docker-compose.override.yml`. The API is published on `127.0.0.1:5000` (`PHOENIX_API_BIND` and `PHOENIX_API_PORT`), and nothing else in the stack is published.

### 3. Add the Alertmanager receiver and the service label

Add one webhook receiver that points at Phoenix:

```
receivers:
  - name: phoenix-webhook
    webhook_configs:
      - url: "http://<phoenix-api host>:5000/webhooks/alertmanager"
        send_resolved: true
```

Your own alert rules must carry the service label, with the value you set for that service (`alert_label_value`, which defaults to its name). The label key defaults to `service` and is set with `alerts.service_label`. Use the alert names `HighErrorRate`, `HighLatency` and `ServiceDown`, or add your own to `alerts.extra_names`. An alert without the label, for an unlisted service or with a name off the list, is ignored and shown on the dashboard. `observability/alertmanager/alertmanager.yml` is an example of the receiver.

### 4. Choose a driver

Set `actuator.driver` in `phoenix.yaml` to one of the two. An install uses one.

- **`builtin`** (`url`, `token_env`). A separate actuator container holds the Docker socket and the Docker CLI with the compose plugin. It is not published and sits on an internal network. It accepts only fixed actions, checks the service and config key against `phoenix.yaml`, and runs one fixed `docker compose -f <your file> -f <override file> up -d --no-deps --no-build <service>`. It never pulls an image. It needs `PHOENIX_ACTUATOR_TOKEN` in `.env`. It holds root-equivalent access to the host's Docker (see [Known limitations](#known-limitations)).
- **`webhook`** (`url`, `secret_env`). Phoenix sends a signed JSON request to a URL you own, for example a pipeline trigger. The signature is in the `X-Phoenix-Signature` header, as `sha256=` and the HMAC-SHA256 of the request body. Your pipeline does the redeploy with its own credentials, and keeping the old image available is then your responsibility. The URL is validated and the driver sends nothing if the secret is blank.

### 5. Report your deployments

Call the deployments endpoint from your deploy step, after the deploy, with its own bearer token (`PHOENIX_DEPLOYMENTS_TOKEN`, separate from the approval token). With no token set, the endpoint refuses everything (503).

```
curl -X POST http://localhost:5000/deployments \
  -H "Authorization: Bearer $PHOENIX_DEPLOYMENTS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"service": "orders", "image": "shop/orders:1.4.2", "git_ref": "a1b2c3d", "config": {"POOL_SIZE": "10"}}'
```

`service` must be listed in `phoenix.yaml`, and `config` may only hold keys in that service's `config_keys`, or the call is refused (422). The body accepts nothing else, so a caller cannot set a marker's state. The reply includes the marker's id and `state`, which is `unverified`. The image is also tagged `phoenix-keep/<service>:<marker id>` so that `docker image prune -a` cannot delete a rollback target. A failed tag is reported beside the marker as `keep_error`, and the marker stays recorded. Phoenix does not detect deployments itself.

`GET /deployments/{service}` lists a service's markers and `GET /markers` lists every service's.

### 6. Record the baseline

Without a baseline, the first rollback has no target. The baseline is the first marker for a service, recorded from what is running now and confirmed good by you:

```
python -m phoenix baseline orders            # asks you to confirm the image it found
python -m phoenix baseline orders --yes      # confirm without asking
```

The command reads the image from the running container, shows it, and records it only after you answer `yes`. There is no option to type an image. It exits 0 when recorded, 1 when declined or the image could not be read, and 2 on a usage error, an unlisted service or an unreadable configuration.

### 7. Run `check-config`

```
python -m phoenix check-config               # optional: --config PATH
```

It reports every item as `pass`, `no data` or `error`. It exits 0 when everything passes, 1 when anything has no data or errored, and 2 when `phoenix.yaml` is invalid or unreadable. It only reads. Fix every line before an incident does it for you.

**Where these two commands run.** `baseline` and `check-config` are not copied into the API or watcher images, so they do not run inside the stack's containers. Run them from a checkout of this repository (`pip install -r phoenix/graph/requirements.txt`) on a host that can reach Prometheus, Loki, the Docker socket proxy (`DOCKER_PROXY_URL`) and, for `baseline`, Postgres (`DATABASE_URL`). The stack does not publish the proxy or Postgres, so how you reach them is yours to arrange. This path has not been run against the stack.

### 8. Supply GitHub credentials

Tier 3 opens its pull request with the GitHub CLI. Put a token scoped to the repositories you list in `GH_TOKEN` in `.env`. With it empty, no pull request is opened. Phoenix cannot merge or approve, so Tier 3 always stops at a pull request. Your clones under `REPOS_DIR` must be writable by the watcher, and each needs a remote `gh` can push to.

## Configuration and environment

`phoenix.yaml` is validated when the API, the watcher and the actuator start, and an invalid value stops the process instead of falling back to something looser. The variables below are read from the environment, and `docker-compose.yml` passes them from `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `PHOENIX_CONFIG` | `./phoenix.yaml` | Path to the configuration file. The stack sets it. |
| `PHOENIX_EXECUTION_POLICY` | `guarded` | `guarded` or `autonomous_lab`. In `autonomous_lab` nothing waits for approval. |
| `PHOENIX_TIER1_REQUIRES_APPROVAL` | `false` | Set `true` to hold Tier 1 actions for approval too. |
| `PHOENIX_TIER2_REQUIRES_APPROVAL` | unset | Tier 2 always requires approval in `guarded` mode. Setting this to `false` is refused at startup. |
| `PHOENIX_APPROVAL_TTL_SECONDS` | `900` | How long a request stays open before it expires into an escalation. |
| `PHOENIX_APPROVERS` | empty | Comma-separated identities allowed to answer. Read by the watcher and the API. |
| `PHOENIX_APPROVAL_TOKEN` | unset | Bearer token the API requires on `/approvals/{id}/decision` and `/markers/{id}/mark-good`. With no token these refuse everything (503). |
| `PHOENIX_DEPLOYMENTS_TOKEN` | unset | Bearer token the API requires on `POST /deployments`. With no token it refuses everything (503). |
| `PHOENIX_ACTUATOR_TOKEN` | unset | Shared secret between Phoenix and the `builtin` actuator. |
| `PHOENIX_WATCH_INTERVAL_SECONDS` | `10` | Watcher poll interval. |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | required | An OpenAI-compatible endpoint. The stack will not start without them. |
| `GH_TOKEN` | empty | Lets Tier 3 open a pull request. |
| `COMPOSE_DIR`, `REPOS_DIR`, `DOCKER_GID` | required, required, `999` | Host paths for your compose directory and repo clones, and the host's docker group id. |
| `PHOENIX_API_BIND`, `PHOENIX_API_PORT` | `127.0.0.1`, `5000` | Where the API is published. |

The execution policy, the approver list and the approval TTL are also settings in `phoenix.yaml` (`policy`).

## Execution policy and approvals

In `guarded` mode a Tier 2 action stops and waits for a person to approve it. The run pauses, and an approve or deny call resumes it. An unanswered request expires into an escalation, never an approval. Tier 3 never reaches an approval gate: it stops at a pull request, and a human merges.

To answer a pending request:

```
curl -X POST http://localhost:5000/approvals/<id>/decision \
  -H "Authorization: Bearer $PHOENIX_APPROVAL_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"decision": "approve", "approver": "<name on the approver list>"}'
```

The body also accepts an optional `"channel"` (`api`, `dashboard` or `slack`), which is recorded with the answer and defaults to `api`. A request can be answered from the dashboard, from Slack or with this call, and `GET /approvals/{id}` returns one request in any status.

The first answer wins and a later one is ignored. An answer after the deadline is refused. The watcher resumes the paused run, and the remediator re-reads the real system state before it acts.

## Slack approvals

The Slack bridge is a separate process, `phoenix/slack/`, and it is optional. With it running, each request held for approval appears in one Slack channel with Approve and Deny buttons, and the message is closed (buttons removed, who, how and when shown) once the request is decided by any channel or expires. Without it, nothing changes: approvals still work from the dashboard and the HTTP endpoint, so an approval never lives only in Slack.

How it behaves:

- **Outbound only.** It uses Slack's Socket Mode, so it opens no port and needs no public URL.
- **One decision path.** A click goes to the same `POST /approvals/{id}/decision` as everything else, so the token, the approver list, the deadline and "the first answer wins" are checked in one place. The bridge reads approvals through the API, which redacts them, and its database role can only touch its own bookkeeping table.
- **Who may answer.** `PHOENIX_SLACK_APPROVERS` maps Slack user IDs to approver names (`U012ABCDEF=alice`). A Slack user who is not in the map gets a private refusal and nothing is sent. The name must also be in `PHOENIX_APPROVERS`, which the API checks. The recorded answer carries the name and the channel `slack`.
- **What the message contains.** The action, target, tier, a one-line diagnosis, the three most recent evidence lines, the deadline and a link to the incident in the dashboard. Everything from logs and tools is escaped for Slack and redacted by the API, and it still leaves your network. Redaction lowers the risk of a secret reaching Slack and does not remove it, so use a private channel that only approvers can read.
- **Expiry is never an approval.** A request nobody answers is closed in Slack as expired and escalates, exactly as it does without Slack.

### Set it up

1. **Create the Slack app.** At <https://api.slack.com/apps> choose **Create New App**, then **From a manifest**, pick your workspace, choose YAML and paste:

   ```yaml
   display_information:
     name: Phoenix Approvals
     description: Approve or deny actions Phoenix is holding for a person
   features:
     bot_user:
       display_name: Phoenix
       always_online: false
   oauth_config:
     scopes:
       bot:
         - chat:write
   settings:
     interactivity:
       is_enabled: true
     org_deploy_enabled: false
     socket_mode_enabled: true
     token_rotation_enabled: false
   ```

2. **Install it and copy two tokens.** Under **Install App**, install it to the workspace. The **Bot User OAuth Token** under **OAuth & Permissions** starts with `xoxb-`. Under **Basic Information**, **App-Level Tokens**, generate one with the scope `connections:write`. It starts with `xapp-`.
3. **Make a private channel and invite the app.** Create the channel, then type `/invite @Phoenix` in it. Open the channel's details and copy the **Channel ID** (it starts with `C`). Only people in this channel can read the requests.
4. **Find your Slack user ID.** Open your profile, choose the three-dot menu and **Copy member ID** (it starts with `U`). Do this for every approver.
5. **Add to `.env`.** The template lists them with placeholders.

   | Variable | Meaning |
   |---|---|
   | `SLACK_APP_TOKEN` | The `xapp-` token. |
   | `SLACK_BOT_TOKEN` | The `xoxb-` token. |
   | `PHOENIX_SLACK_CHANNEL` | The channel ID, not its name. |
   | `PHOENIX_SLACK_APPROVERS` | Slack user ID to approver name, comma separated: `U012ABCDEF=alice,U034DEFGHI=bob`. Every name must also be in `PHOENIX_APPROVERS`. |
   | `PHOENIX_DASHBOARD_URL` | Where your browser reaches the dashboard, for the link in each message, for example `http://localhost:5000`. |
   | `SLACK_BRIDGE_PASSWORD` | The database password of the bridge's own role. Avoid `'`, `"`, `$` and `\` in it, because the role script writes it into SQL. |
   | `PHOENIX_SLACK_POLL_SECONDS` | Optional. How often it checks for new and closed requests. Default `5`. |

   `PHOENIX_APPROVAL_TOKEN` and `PHOENIX_APPROVERS` are the same settings the API already uses.

6. **Give the database its table and role.** A fresh `docker compose up` does this on its own, because the Postgres image runs everything in `phoenix/db/init/` on an empty volume. A database you already have is not touched, so apply the missing files there once, in order. The two the bridge needs are `009_approval_notifications.sql` and `010_create_slack_bridge_role.sh`. From the repository root in Git Bash or WSL:

   ```
   docker compose exec -T postgres psql -U phoenix -d phoenix -v ON_ERROR_STOP=1 < phoenix/db/init/009_approval_notifications.sql
   tr -d '\r' < phoenix/db/init/010_create_slack_bridge_role.sh | docker compose exec -T -e SLACK_BRIDGE_PASSWORD='<the password from .env>' postgres bash -s
   ```

   The `tr` removes Windows line endings that a Windows checkout can leave in the script. Each file fails if you run it a second time, because the table and the role already exist. The bridge checks for them when it starts and exits with this instruction if they are missing. These two commands were written for the new stack and have not been run against it.

7. **Start it.** It is behind a compose profile, so it only runs when you ask:

   ```
   docker compose --profile slack up -d --build slack-bridge
   docker compose logs -f slack-bridge
   ```

   Look for `connected to Slack over Socket Mode`.

### What a click does

| What happens | What the person sees |
|---|---|
| Mapped user clicks Approve or Deny | The message is edited in place: buttons gone, "Approved by alice via slack at <time>". The watcher resumes the run. |
| Someone else answered first | A private note, "Already approved". The message itself is closed by the next poll. |
| The deadline passed | A private note, "The deadline passed. This request escalates and is never an approval." |
| A Slack user who is not in the map | A private refusal. Nothing is sent to the API. |
| The API or database is down | A private note saying nothing was recorded, and to use the dashboard. |

A request answered on the dashboard or through the API is closed in Slack within one poll. The dashboard currently records its answers as `via api`.

## Repository layout

| Path | Contents |
|---|---|
| `phoenix/api/` | FastAPI service: receives Alertmanager webhooks, records deployments, lists incidents, ignored alerts and markers, records approval decisions, serves the dashboard |
| `phoenix/graph/` | The LangGraph agent: nodes, scoring, router, verification, safety policy, approvals, markers and rollback, soak check, incident memory, replay, persistence, watcher |
| `phoenix/tools/` | Tools the agent can call (metrics, logs, docker view, git, repo search, patch, worktree, test runner, GitHub PR) |
| `phoenix/actuator_service/` | The `builtin` actuator container |
| `phoenix/slack/` | The optional Slack approval bridge |
| `phoenix/db/init/` | Postgres schema, roles and migrations |
| `phoenix/config.py`, `phoenix/cli.py` | The `phoenix.yaml` loader and the `python -m phoenix` commands (`check-config`, `baseline`) |
| `docker-compose.yml` | Phoenix's own stack |
| `infra/docker-socket-proxy/` | The HAProxy allowlist for the read-only Docker socket proxy |
| `observability/` | Example Prometheus-side configs: Alertmanager, Loki and Promtail |
| `examples/lab/` | The lab Phoenix was built against: unmaintained, not part of the product |
| `docs/` | Design decisions, baselines and earlier phase plans |

The Docker socket proxy only allows `GET /containers/{name}/json` plus ping and version. It allows no `POST`, and no create or exec, so Phoenix's containers cannot change anything through it. Its image is pinned by digest because the rule order lives inside the image. All writes go through the actuator or your webhook.

## Tests

```
pip install pytest
python -m pytest -q
```

On 2027-01-02 this gave 2596 passed, 6 skipped and 0 failed (Python 3.12.4, about 2.5 minutes), with no containers running. `pytest.ini` deselects tests marked `live` and limits collection to `phoenix`, `infra` and `observability`. The lab's own tests under `examples/lab/` are not collected and are not maintained. The Slack bridge's tests run offline, with Slack, the API and the database faked. One lint test, `phoenix/test_modules_define_what_they_use.py`, also scans copies of the repository under `.claude/worktrees/` when they exist, and fails on undefined names in them. Other tests check that Phoenix never imports from the lab and that the lab's names do not appear in Phoenix's code.

## Known limitations

- **Docker Compose with Prometheus and Loki only.** Kubernetes, ECS and every other backend are not supported.
- **Python only for Tier 3.** The install and test commands run in a fresh virtualenv, and other languages are unsupported.
- **A quiet broken service can be called good.** The good rule only asks whether an alert fired in the soak window. A service that is broken but raises no alert passes the window, and its marker is called good.
- **Config rollback is for non-secret values, and you own the list.** A snapshot holds only the keys in the service's `config_keys`. Phoenix does not guess from key names or scan values for secrets, so what you list is your decision and your responsibility. It cannot undo a change to a secret. The actuator checks that a value is well-formed, which is a format check, not secret detection.
- **The next `docker compose up` undoes a rollback.** Phoenix layers an override file over your compose file and does not edit yours. A later ordinary `compose up` of the service without that override puts back whatever your own file says.
- **The `builtin` actuator holds root-equivalent access.** It holds the Docker socket, so a bug in it, such as argument injection, would be severe. It is kept small and tested with hostile inputs, its arguments are checked against `phoenix.yaml`, it is not published and it runs one action at a time. The `webhook` driver gives Phoenix no Docker write path at all.
- **Not yet proven on a foreign app.** See [What has NOT been verified](#what-has-not-been-verified).
- **The Alertmanager webhook is unauthenticated.** Anyone who can reach the API port can create an incident for a listed service. The API is published on loopback by default.
- **Approvals share one bearer token**, and the approver name is whatever the caller asserts. There is no per-user identity yet. Slack identities are real (Slack signs each click), but they are only trusted through the map in `PHOENIX_SLACK_APPROVERS`.
- **LLM calls leave your network.** Evidence from your metrics, logs and source goes to the model endpoint you configure. A request message in Slack, including its evidence, is readable by everyone in that channel and also leaves your network.
- **Redaction of tool output before the model is not built.** The API redacts what it returns to the dashboard and Slack, which lowers the risk of a secret getting out and does not remove it.
- The dashboard records its approvals as `via api`, not `via dashboard`.
- A run waiting for approval lives in the watcher's memory. If the watcher restarts, the run is dropped and its request expires into an escalation.
- The watcher runs one investigation at a time, and it ignores incidents that existed when it started.
- The `baseline` and `check-config` commands are not in the stack's images (see step 7).

## Future work

This list matches the out-of-scope section of the [delinking spec](docs/superpowers/specs/2026-12-30-delinking-design.md).

- The second, foreign application (a separate repository), and the fixes it finds.
- The stricter good-deployment check (a request-count floor and a comparison with the pre-deploy baseline).
- A CI verdict endpoint.
- Phoenix detecting deployments itself, by watching containers.
- The SSH driver.
- The preflight authorisation step, an optional webhook through which your system allows or denies an action before the `builtin` actuator runs.
- Kubernetes and the adapter layer for other backends.
- A connector protocol such as MCP.
- Languages other than Python for Tier 3.
- Redaction of tool output before the model, alert grouping and per-service locks.
- The evaluation runner and the ten-run stability gate.
- Traces. Phoenix reads metrics and logs only.
- Per-user identity for approvals.

Not planned: maintaining the lab or its scenarios as a regression suite, migrating existing marker files, and any secret detection.

## License

[MIT](LICENSE)
