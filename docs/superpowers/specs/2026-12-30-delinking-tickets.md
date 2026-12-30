# Delinking Phoenix from the lab: Tickets

Date: 2026-12-30
Spec: `docs/superpowers/specs/2026-12-30-delinking-design.md` (GitHub issue #41).
Decisions: `docs/delinking_phoenix_from_labs_decisions.md`. Vocabulary: `GLOSSARY.md`.

Each ticket is a tracer-bullet slice. Tickets 5 to 7 and 22 follow expand-contract for removing hardcoded lab names. A ticket can start when every ticket it is blocked by is closed.
Rule for every ticket: write the failing test first, then the code. Do not commit unless the owner asks. No Claude or co-author lines in commits.

## Foundation

### 01: Recorded green baseline (#42)

**Blocked by:** None (can start immediately)

**What to build:** Separate the tests that need a running lab from the offline suite, so the offline suite runs with no containers up. Record the result so every later ticket has a "before".

**Acceptance criteria:**

- [ ] The documented command runs the non-live suite with no lab or containers running
- [ ] The pass, fail and skip counts are recorded in a short document
- [ ] Every pre-existing failure is listed and either fixed or quarantined with a stated reason
- [ ] Live tests are excluded by marker or configuration and are not deleted

### 02: Move the lab out of Phoenix (#43)

**Blocked by:** #42

**What to build:** The lab becomes an unmaintained example under an examples folder. Phoenix's database holds only Phoenix's tables, and nothing in Phoenix can reach the lab.

**Acceptance criteria:**

- [ ] The lab services, chaos scripts, lab compose file and alert rules live under the examples folder with a note that they are unmaintained
- [ ] Tests that exercise lab services move with the lab and no longer run in Phoenix's suite
- [ ] The charges migration and the payment role script are removed from Phoenix's database initialisation, and the lab's payment database is disabled with no replacement
- [ ] A test fails if any Phoenix module imports from or refers to the lab
- [ ] A test fails if a database built from Phoenix's initialisation scripts contains any lab table or role
- [ ] Phoenix's non-live suite is green

### 03: phoenix.yaml loader and startup validation (#44)

**Blocked by:** #43

**What to build:** The API and the watcher read one configuration file at startup. A bad file stops the process with a message that names the problem.

**Acceptance criteria:**

- [ ] A valid file loads the backends, services, alerts, queries, selectors, actuator, soak window, policy and model sections
- [ ] A missing or invalid required part makes the process exit non-zero and name the field
- [ ] An unknown actuator driver, a duplicate service name and an empty service list are each rejected
- [ ] Secrets are referenced by environment variable name, and a missing variable gives a named error
- [ ] An invalid value never falls back to a looser setting
- [ ] A sample configuration file ships with the repository
- [ ] Both the API and the watcher load the file at startup

## Intake and service identity

### 04: Alert intake from config (#45)

**Blocked by:** #44

**What to build:** Only alerts for listed services with allowlisted names open incidents. Everything else is stored as ignored, with the reason, and shown on the dashboard.

**Acceptance criteria:**

- [ ] An alert with a listed service and an allowlisted name opens an incident as before
- [ ] An alert for an unlisted service, or with a name not on the allowlist, is stored as ignored with its reason
- [ ] An alert with no service label is stored as ignored and the webhook returns success, never a server error
- [ ] The service label key is configurable and defaults to service
- [ ] The default allowlist is HighErrorRate, HighLatency and ServiceDown, and user additions are honoured
- [ ] Ignored alerts are stored in their own table added by a migration and never enter investigation
- [ ] The dashboard lists ignored alerts with their reasons
- [ ] A resolved notification for an ignored alert never errors

### 05: Service registry (expand) (#46)

**Blocked by:** #44

**What to build:** One service name resolves to its container, compose service, Prometheus job, alert label value and log selector. The old lab constants still exist beside it.

**Acceptance criteria:**

- [ ] Defaults equal the service name and each identifier can be overridden
- [ ] An unknown service gives an explicit error
- [ ] Existing behaviour is unchanged because nothing uses the registry yet
- [ ] Unit tests cover defaults, overrides and the unknown-service error

### 06: Observer tools on the registry and query templates (migrate) (#47)

**Blocked by:** #46

**What to build:** An incident for a differently named service gets its metrics and logs from its own Prometheus job and Loki selector, using default queries or the user's overrides.

**Acceptance criteria:**

- [ ] The Prometheus, Loki, container health, latency, error-rate and memory tools take identifiers from the registry
- [ ] Default queries use the standard request-count and request-duration metric names and the job label
- [ ] A per-service override replaces any default query or selector
- [ ] A test with fakes shows an incident for a service whose names differ from the defaults reads data from its own job and selector
- [ ] A query that returns no data is reported as no evidence and never as healthy

### 07: Graph, policy, verification and prompts off lab names (migrate) (#48)

**Blocked by:** #47

**What to build:** An incident for a non-lab service runs through diagnosis, routing and verification with no lab name involved.

**Acceptance criteria:**

- [ ] An incident run with fakes for a non-lab service passes through observer, diagnoser, router and verifier
- [ ] No lab service name, port or version remains in the prompts, policy tables, verification or health defaults, checked by a test
- [ ] Service URLs used for verification come from configuration and not from localhost defaults
- [ ] Existing graph tests are updated and the suite is green

### 08: phoenix check-config (#49)

**Blocked by:** #47

**What to build:** A command that tells the user, before any incident, which names, queries and selectors resolve to real data.

**Acceptance criteria:**

- [ ] It exits zero only when every configured name resolves and every query and selector returns data, tested against fakes
- [ ] The report lists each item as passing, returning no data or erroring
- [ ] An unreachable backend is reported and does not crash the command
- [ ] Any failure gives a non-zero exit code

## Markers

### 09: Deployment markers (#50)

**Blocked by:** #44

**What to build:** A deploy step records each deployment with one authenticated call, and Phoenix's observer reads that history from Postgres instead of files.

**Acceptance criteria:**

- [ ] A migration adds a markers table with the states unverified, good and bad
- [ ] The deployments endpoint records the service, image, optional git reference, allowed config values, time and the marker it replaced
- [ ] An unknown service or a config key not listed for the service is rejected
- [ ] A missing token configuration gives 503 and a wrong token gives 401
- [ ] A listing endpoint returns a service's markers newest first
- [ ] The observer's deployment evidence is read from Postgres with its timing annotation
- [ ] Markers survive a restart

### 10: Baseline command (#51)

**Blocked by:** #50

**What to build:** A command that records what a service is running now as a good marker, after the user confirms.

**Acceptance criteria:**

- [ ] It reads the running image through the read-only view and shows it to the user
- [ ] It records a good marker only after explicit confirmation
- [ ] Declining writes nothing
- [ ] An unknown service is refused

### 11: Soak check (#52)

**Blocked by:** #50, #46

**What to build:** After the soak window, Phoenix checks Prometheus for alerts on the service and makes a quiet marker good.

**Acceptance criteria:**

- [ ] The watcher queries Prometheus's alert series for the service's label over the soak window, default 10 minutes and configurable
- [ ] A marker with no firing alert becomes good
- [ ] Any firing alert, including one not on the allowlist, leaves it unverified
- [ ] An unreachable Prometheus leaves it unverified and is recorded, never good
- [ ] A marker is not evaluated before its window ends, tested with a fake clock

### 12: Mark-good override (#53)

**Blocked by:** #52

**What to build:** An approver can mark a marker good by hand from the dashboard.

**Acceptance criteria:**

- [ ] An approver with the token can mark an unverified marker good through the API and the dashboard
- [ ] A user who is not an approver is refused
- [ ] The change is recorded with the name and time
- [ ] A bad marker cannot be overridden
- [ ] The dashboard shows each marker's state

## Actuator

### 13: Actuator interface and restart through it (#54)

**Blocked by:** #46

**What to build:** Tier 1 restart goes through a new Actuator interface with audited started and finished records and a safe recovery after a crash.

**Acceptance criteria:**

- [ ] The interface offers restart, redeploy, set config and keep
- [ ] A restart goes through it, tested with a fake driver
- [ ] An action-started row is written before and an action-finished row after every call
- [ ] A driver failure is recorded once, not retried without limit, and escalates
- [ ] At startup, a started row with no finished row makes Phoenix read the real state, record it and verify or escalate, and the action is not run again
- [ ] Configuration selects the driver and an unknown driver is refused at startup
- [ ] No direct Docker restart call remains in agent logic

### 14: Builtin actuator service (#55)

**Blocked by:** #54, #50

**What to build:** A separate small container, with the only Docker write access, that carries out four fixed actions.

**Acceptance criteria:**

- [ ] It exposes restart, redeploy, set config and keep endpoints and requires a bearer secret
- [ ] It rejects an unlisted service, an unlisted config key, a malformed value, a redeploy for a marker whose retained image is not present locally, and a missing or wrong secret
- [ ] The compose command is a fixed argument list run without a shell, asserted in tests through a fake runner
- [ ] It writes an override file setting only image, environment and a no-pull policy, and never changes the user's compose file
- [ ] Keep tags the image the service's container is currently running, found by inspection
- [ ] Recording a marker with this driver triggers keep
- [ ] It sits on an internal network with no published port and runs without a shell

### 15: Webhook driver (#56)

**Blocked by:** #54

**What to build:** Phoenix can hand a redeploy to the user's own pipeline with a signed request.

**Acceptance criteria:**

- [ ] The request carries the service, action, image, incident id and timestamp
- [ ] It is signed with a shared secret and a test verifies the signature
- [ ] A non-success response or a timeout is recorded once and escalates
- [ ] The secret comes from the environment and the URL is validated
- [ ] Independent verification runs afterwards exactly as for the builtin driver

## Rollback

### 16: Deployment rollback from markers (#57)

**Blocked by:** #52, #54

**What to build:** For any listed service, a deploy regression rolls back to the newest good marker older than the suspect one.

**Acceptance criteria:**

- [ ] The target is the newest good marker older than the suspect one, skipping unverified and bad markers
- [ ] With no target Phoenix escalates
- [ ] If the running image differs from the newest marker Phoenix refuses, records why and escalates
- [ ] Guarded mode waits for approval and autonomous mode does not
- [ ] It calls redeploy with the marker id and then re-reads the running image through the read-only view
- [ ] A mismatch within the timeout escalates
- [ ] Phoenix writes its own rollback marker
- [ ] The marker rolled back from becomes bad and is never selected again even if it is the newest good one
- [ ] The old hardcoded versions are gone and the model never supplies a version

### 17: Config rollback from snapshots (#58)

**Blocked by:** #57

**What to build:** A config regression restores the listed keys from the last good marker through the actuator.

**Acceptance criteria:**

- [ ] A snapshot holds only the keys listed for the service
- [ ] Restoring uses the last good marker's snapshot through set config
- [ ] A key not listed is refused
- [ ] With no good snapshot Phoenix escalates
- [ ] A change to a secret is not rolled back and Phoenix escalates
- [ ] Live metrics are checked afterwards and approval follows the execution policy

### 18: Read-only socket proxy (#59)

**Blocked by:** #54, #55

**What to build:** The socket proxy allows reads only, so all writes go through the actuator or the user's webhook.

**Acceptance criteria:**

- [ ] The proxy configuration allows GET only and a test proves no write verb is allowed
- [ ] The restart, pause and unpause rules are removed
- [ ] The unrouted pause, resume and clear-cache tools are removed or disabled
- [ ] Observer and verification reads still work

## Tier 3

### 19: Tier 3 investigation on a per-service repo (#60)

**Blocked by:** #44

**What to build:** Code search, file reading and git history use the service's own clone and source folder.

**Acceptance criteria:**

- [ ] Repository search, file read and git history use the service's repo path and source folder
- [ ] A path outside the clone is refused and secret files stay excluded
- [ ] A test runs against a temporary repository that is not Phoenix's
- [ ] A service with no repo block is not eligible for Tier 3 and Phoenix escalates
- [ ] Phoenix's own root is not used anywhere in these tools

### 20: Tier 3 patch, test and pull request on a per-service repo (#61)

**Blocked by:** #60

**What to build:** Phoenix patches a worktree of the user's clone, tests it with the user's commands and opens a pull request with the user's credentials.

**Acceptance criteria:**

- [ ] The worktree comes from the user's clone at the base branch and patches are written only inside it
- [ ] The install and test commands run in a fresh virtual environment with credentials removed, asserted by a test
- [ ] Failing tests mean no pull request
- [ ] The pull request is opened with the user's GitHub credentials against that clone's remote, tested with a fake
- [ ] No merge or approve capability exists
- [ ] A language other than Python is refused at startup
- [ ] A temporary non-Phoenix repository is used in the tests

## Packaging and close-out

### 21: Phoenix as its own Compose stack (#62)

**Blocked by:** #45, #50, #55, #59, #61

**What to build:** A stranger starts Phoenix with Compose and a sample configuration.

**Acceptance criteria:**

- [ ] The stack holds the API, the watcher in its own container, Postgres, the read-only proxy, the actuator and an optional Slack bridge
- [ ] The watcher container mounts the user's compose directory and repo clones
- [ ] The actuator is not published and has no lab services in the stack
- [ ] Compose definition tests validate it, following the existing compose tests
- [ ] A fresh database volume gets every migration
- [ ] Healthchecks exist

### 22: Contract: remove lab constants (#63)

**Blocked by:** #43, #48, #57, #58, #61, #62

**What to build:** The last hardcoded lab names and versions are deleted and a test keeps them out.

**Acceptance criteria:**

- [ ] Lab versions, service sets, image repo and config maps no longer exist in Phoenix
- [ ] A test scanning Phoenix's code finds no lab service name, version or port
- [ ] No Phoenix module references the old chaos library
- [ ] The non-live suite is green
- [ ] No test that passed in the recorded baseline is lost without an explanation

### 23: README for v1.0 (#64)

**Blocked by:** #63

**What to build:** The README is rewritten to match what was built, what was verified, and what is left for later.

**Acceptance criteria:**

- [ ] It states what has been done: all three tiers driven by phoenix.yaml, the alert allowlist, markers and the good rule, both actuator drivers, check-config, per-service Tier 3 and the Phoenix Compose stack
- [ ] It states what was verified, namely the 2026-12-24 live lab run as single runs and not the ten-run gate, and that the lab is now unmaintained
- [ ] It explains how to attach a project: write phoenix.yaml, add the Alertmanager receiver and service label, call the deployments endpoint from the deploy step, record the baseline, run check-config, choose a driver and supply GitHub credentials
- [ ] It lists the known limitations: Docker Compose with Prometheus and Loki only, Python-only Tier 3, a quiet broken service can be called good, config rollback is for non-secret values and the user owns the list, the next compose up undoes a rollback, the builtin actuator holds root-equivalent access, not yet proven on a foreign app, and the existing limits (unauthenticated webhook, shared approval token, LLM calls leave the network, redaction not built)
- [ ] It lists future work: the second foreign app and the fixes it finds, the stricter good check, a CI verdict endpoint, Phoenix detecting deployments itself, the SSH driver, the preflight authorisation step, Kubernetes and the adapter layer, the connector protocol, redaction, alert grouping and per-service locks, the evaluation runner and ten-run gate, traces and per-user identity
- [ ] The future-work list matches the spec's Out of Scope section
- [ ] The README no longer calls the lab supported, and the stale October test counts and the all-five-scenarios claim are replaced

## Notes

- After ticket 3, tickets 4, 5, 9 and 19 can run in parallel. After 5, so can 13. The serial spine is 1, 2, 3.
- Tickets 6 and 7, and 16 and 17, touch the same large modules, which is why they are chained.
- Ticket 2 assumes the tests that exercise lab services move with the lab. Verify when starting it.
