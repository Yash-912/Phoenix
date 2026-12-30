# Delinking Phoenix from the lab: Spec

Date: 2026-12-30
Status: Draft for the owner's review. Nothing is implemented.
Source decisions: `docs/delinking_phoenix_from_labs_decisions.md` (all items are the owner's decisions and are not reopened here) and `GLOSSARY.md` (the vocabulary used throughout). Standing rules from `docs/phoenix-v1-decisions.md` still apply: gates sit outside the model, fail closed, tool output is data.
Release: v1.0.

## Problem Statement

A person who runs a Docker Compose project with Prometheus and Loki wants Phoenix to watch it, investigate incidents and fix them. Today they cannot, because Phoenix only works for the lab it was built against:

- Rollback is limited to two hardcoded versions of one lab service, and config rollback to one key of another.
- Tier 3 reads, patches and opens pull requests against Phoenix's own repository, never the user's.
- The lab's service names, ports, versions and alert names are written into Phoenix's code and prompts.
- The lab's payment service stores its data in Phoenix's own database.
- An alert that carries no service label crashes the webhook instead of being ignored.
- Deployment history is files on disk written by the lab's own test scripts, so a real project has no way to record its deployments.
- Phoenix runs on the host and shells out to Docker, so it cannot run as a stack that a stranger starts.

The owner wants Phoenix to be open source and attachable to someone else's project through configuration, with the lab reduced to an unmaintained example.

## Solution

A user clones Phoenix, writes one configuration file naming their backends and the services Phoenix may protect, adds one receiver to their Alertmanager and starts the Phoenix stack with Compose. From then on:

- Alerts for listed services and allowlisted alert names open incidents. Everything else is recorded as ignored, with the reason.
- The user's deploy step records each deployment as a marker. After a soak window with no alert, the marker becomes good. A marker Phoenix rolls back from becomes bad forever.
- When the evidence supports a deploy regression or a config regression, Phoenix picks the newest good marker older than the suspect one, asks for approval in guarded mode, and redeploys through an actuator. It then verifies the result itself, without trusting the actuator's reply.
- When the evidence supports a code fix, Phoenix patches a worktree of the user's own repository, runs the user's declared install and test commands, and opens a pull request with the user's GitHub credentials. A person merges.
- A configuration check command tells the user, before any incident, which names, queries and selectors resolve to real data.

The lab moves to an examples folder and is no longer maintained. Phoenix's own database is the only database. The proof on a foreign application comes after this release.

## User Stories

Setting up
1. As a project owner, I want to describe my system in one configuration file, so that I can attach Phoenix without changing its code.
2. As a project owner, I want Phoenix to refuse to start with a clear message when the configuration is missing or invalid, so that a typo never leaves me running a half-configured agent.
3. As a project owner, I want to list only the services I trust Phoenix with, so that any service I leave out is invisible to it.
4. As a project owner, I want to write a service's name once and have the container name, compose service, Prometheus job, alert label value and log selector default to it, so that a simple project needs very little configuration.
5. As a project owner, I want to override any one of those identifiers for a service, so that Phoenix works when my names differ.
6. As a project owner, I want a configuration check command, so that I find wrong names and queries on day one and not during an incident.
7. As a project owner, I want that command to report which queries and selectors return data and which return nothing, so that I know what to fix.
8. As a project owner, I want default metric queries for the standard request and latency metric names, so that a conventional project works without writing any.
9. As a project owner, I want to override any query or log selector for any service, so that Phoenix works with my own metric names.
10. As a project owner, I want secrets to come from environment variables and never from the configuration file, so that I can commit the file.
11. As a project owner, I want to start Phoenix as its own Compose stack, so that I do not run an agent by hand on my host.
12. As a project owner, I want my only required change to my own stack to be one Alertmanager receiver, so that onboarding is small.
13. As a project owner, I want a baseline step during onboarding that records what is running now and asks me to confirm it as good, so that my first rollback has a target.
14. As a project owner, I want the README to state plainly that v1.0 supports Docker Compose with Prometheus and Loki only, so that I know before I try.

Alerts
15. As a project owner, I want Phoenix to investigate only alerts whose service label matches a listed service, so that unrelated alerts never start an investigation.
16. As a project owner, I want an allowlist of alert names with a sensible default, so that I control which problems Phoenix handles.
17. As a project owner, I want to add my own alert names, such as a memory alert, to that allowlist, so that Phoenix handles problems specific to my project.
18. As a project owner, I want the name of the service label to be configurable, so that Phoenix works with my existing alert rules.
19. As a project owner, I want an alert without a service label to be recorded as ignored with the reason and never to cause an error, so that a malformed alert cannot break intake.
20. As an on-call engineer, I want ignored alerts and their reasons shown on the dashboard, so that I can see what Phoenix chose not to touch.

Recording deployments
21. As a deploy script author, I want a single call to record a deployment, so that I can add it to my pipeline in a few lines.
22. As a deploy script author, I want to send the service, image, git reference and the values of the config keys I allowed, so that the marker holds what a rollback needs.
23. As a deploy script author, I want the call to be authenticated with a token, so that strangers cannot write history.
24. As a deploy script author, I want a clear error when the service is unknown or a config key is not allowed, so that I fix my script and do not store garbage.
25. As a project owner, I want each marker to point to the marker it replaced, so that the order of deployments is explicit.
26. As a project owner, I want markers stored in Phoenix's database, so that history survives restarts and is shared by all its components.
27. As a project owner, I want a saved copy of each deployed image that pruning cannot delete, so that a rollback target always exists.

Good and bad deployments
28. As a project owner, I want a marker to become good only after a soak window passes with no alert on that service, so that Phoenix never rolls back to something unproven.
29. As a project owner, I want the check to read Prometheus's own alert series, so that it does not depend on Phoenix having received a webhook.
30. As a project owner, I want an alert not on the allowlist to still block a marker from being good, so that a noisy neighbour is not mistaken for health.
31. As a project owner, I want a marker that Phoenix rolled back from to be bad forever, so that it can never become a target again.
32. As an approver, I want a dashboard override to mark a marker good by hand, so that I can use my judgment when the automatic rule cannot.
33. As a project owner, I want the README to say that a broken service which raises no alert can still be called good, so that I understand the limitation.

Rollback
34. As an on-call engineer, I want a deploy regression to roll back to the newest good marker older than the suspect one, so that the fix is the last thing known to work.
35. As a security reviewer, I want the target chosen by code and never by the model, so that a model error cannot pick a version.
36. As an on-call engineer, I want Phoenix to escalate when no good marker exists, so that it never guesses a target.
37. As an on-call engineer, I want Phoenix to refuse a deployment rollback when the running image differs from the newest marker, and to escalate with the reason, so that it never rolls back on stale history.
38. As an on-call engineer, I want a config regression to restore the listed keys from the last good marker's snapshot, so that a bad setting is reversed.
39. As a project owner, I want only the config keys I list to be recorded, so that nothing else from a container's environment is stored.
40. As a project owner, I want the README to say that config rollback is for non-secret values and that I am responsible for my list, so that I do not list a secret.
41. As an approver, I want a rollback to wait for my approval in guarded mode, so that nothing irreversible happens without a person.
42. As an on-call engineer, I want Phoenix to record its own rollback as a marker, so that history stays truthful.
43. As a project owner, I want Phoenix never to edit my compose file, so that my source of truth stays mine.
44. As a project owner, I want the README to warn that my next ordinary compose up returns to the version in my own file, so that I know to revert the bad commit.

The actuator
45. As a security reviewer, I want Phoenix to hold no Docker write permission, so that a compromised Phoenix cannot create arbitrary containers.
46. As a security reviewer, I want all writes to go through a small actuator with a fixed list of actions, so that the powerful component is small enough to audit.
47. As a security reviewer, I want the actuator to accept only a service name, a marker id, an allowed key and a well-formed value, so that no free text reaches Docker.
48. As a security reviewer, I want the actuator reachable only on an internal network and only with a secret, so that nothing outside the stack can call it.
49. As a project owner who does not want Phoenix to have any Docker power, I want a webhook driver that sends a signed request to my own pipeline, so that my own credentials do the redeploy.
50. As a pipeline owner, I want each webhook request signed, so that my system can reject forgeries.
51. As a project owner, I want to choose exactly one driver, so that there is no ambiguity about who acts.
52. As an on-call engineer, I want Phoenix to verify the running image and live metrics itself after any redeploy, so that a reply from the driver is never taken as proof.
53. As an on-call engineer, I want Phoenix to escalate when the running image does not match within a timeout, so that a silent failure is not called a success.
54. As a project owner, I want an action started record before and a finished record after every actuator call, so that a crash mid-action is visible.
55. As an on-call engineer, I want a restarted watcher that finds a started record with no finished record to read the real state and verify or escalate, so that an action is never run twice blindly.
56. As a security reviewer, I want the socket proxy to allow reads only, so that the investigation credentials cannot change anything.

Tier 3
57. As a service owner, I want to declare my repository path, the folder holding the service's code, the base branch, and my install, test and optional lint commands, so that Phoenix patches my code and not its own.
58. As a service owner, I want Phoenix to patch a worktree of my clone and never my working copy, so that my checkout is untouched.
59. As a service owner, I want my tests to run in a fresh virtual environment with credentials removed from the environment, so that generated code cannot read secrets.
60. As a service owner, I want the pull request opened against my repository with the credentials I supplied, so that no one but me controls access.
61. As a service owner, I want Phoenix never to merge or approve, so that a person always decides.
62. As a service owner, I want the README to say v1.0 supports Python repositories only, so that I do not try another language.

Operating it
63. As an on-call engineer, I want incidents, hypotheses, evidence, approvals and verification shown on the dashboard, so that I can follow an investigation.
64. As an approver, I want to approve or deny from the dashboard or Slack as before, so that delinking does not change how I answer.
65. As a contributor, I want a test proving Phoenix never imports or references the lab, so that the delinking cannot silently regress.
66. As a contributor, I want Phoenix's schema to contain nothing from the lab, so that a new install has only Phoenix's tables.
67. As a contributor, I want the lab kept under an examples folder with a note that it is unmaintained, so that I can read it without it being mistaken for the product.

## Implementation Decisions

**Repository and the lab**
- One repository. Phoenix core stays where it is. The lab (its services, chaos scripts, compose file and alert rules) moves to an examples folder and is not maintained. It may stop working.
- A test fails the build if any Phoenix module imports from or names the lab.
- Phoenix's database is the only database. The two lab migrations (charges table and the payment role) leave Phoenix's initialisation scripts. The lab's payment database is disabled and has no replacement.

**Configuration**
- One configuration file, `phoenix.yaml`, validated at startup. Phoenix refuses to start on a missing or invalid required part and names the problem. Secrets come from environment variables.
- Top-level sections: backends (Prometheus URL, Loki URL, compose project and compose file path), services, alerts, metric queries, log selectors, the actuator, the soak window, policy (execution policy, approver list, approval TTL) and model settings.
- A service has one `name`. Its container name, compose service, Prometheus job, alert label value and Loki selector default to it, and each is separately overridable. A service is one container of the user's own project and is distinct from Phoenix's observability.
- Per service: whether restart is allowed, the list of config keys allowed for config rollback, the repository block, and optional query and selector overrides. A service not listed is invisible.
- The repository block holds: path to a local clone, the source folder inside the clone, base branch, install command, test command and optional lint command.
- The metric queries are templates with a `{service}` placeholder for error rate, p95 latency, request rate, up and memory. Defaults use the standard request-count and request-duration metric names and the `job` label. The log selector template defaults to selecting by container name.
- The configuration check command verifies that every name resolves to a real container, compose service and Prometheus job, runs every query and selector, and reports which return data. It exits non-zero on any failure.

**Alert intake**
- The webhook reads the service label named in the configuration (default `service`). An alert is investigated only when the label matches a listed service and the alert name is on the allowlist.
- The built-in default allowlist is HighErrorRate, HighLatency and ServiceDown. Users add names.
- Any other alert, including one with no service label, is persisted as ignored with its reason and shown on the dashboard. It never enters investigation and never produces an error response.

**Deployment markers**
- A marker records: service, image reference, git reference, a snapshot of the allowed config keys, the time, the marker it replaced and a state of unverified, good or bad.
- Markers live in a new database table added by a new migration, replacing the files on disk.
- A deployments endpoint records a marker. It accepts the service, image, optional git reference and an optional map of allowed config keys, and returns the marker's id, state and time. It rejects an unknown service and any config key not listed for the service. It requires a bearer token and refuses everything when no token is configured.
- A listing endpoint returns a service's markers newest first, annotated with each marker's timing relative to an incident as today.
- Phoenix records its own marker for every rollback it performs.
- Phoenix does not detect deployments by itself in v1.0. The user's deploy step records them.
- A baseline command reads what a service is running now, shows it to the user and, on explicit confirmation, records a marker already marked good.
- Existing marker files on disk are not migrated.

**Good and bad**
- After the soak window (default 10 minutes, configurable) Phoenix queries Prometheus's built-in alerts series for the service's label over the window. If nothing fired, including alerts not on the allowlist, the marker becomes good. If anything fired, it stays unverified and is never a target.
- A marker Phoenix rolled back from becomes bad permanently.
- A dashboard override lets an approver mark a marker good by hand, recorded under their name.
- The stricter check (a request floor and a comparison with the pre-deploy baseline) is not part of v1.0.

**Rollback target and guards**
- Code selects the target: the newest good marker older than the suspect one. The model supplies only the category. Phoenix escalates when none exists.
- Before a deployment rollback, Phoenix reads the running image through the read-only proxy. If it differs from the newest marker, Phoenix refuses, records why and escalates.
- Config rollback restores the allowed keys from the last good marker's snapshot.
- Phoenix re-reads the live state just before acting, and in guarded mode waits for approval, as today.

**Config snapshots**
- A snapshot holds only the keys the user listed. Phoenix does not infer secrecy from key names or values. The user decides what is safe by listing it.
- Config rollback cannot undo a change to a secret. Phoenix escalates in that case.

**The actuator**
- Phoenix knows one interface with three operations: restart, redeploy and set config. A fourth, keep, saves the running image under a retained tag.
- Exactly one driver is chosen in configuration. Two ship: builtin and webhook. An SSH driver and a preflight authorisation step are reserved and not built, and the interface must not prevent them.
- The builtin driver is a separate small container on an internal network with no published port. It holds the Docker socket, the compose tooling, the user's compose directory read-only, a writable folder for override files, a read-only copy of the validated configuration and a bearer secret. It exposes four fixed endpoints: restart (service), redeploy (service, marker id), set config (service, key, value) and keep (service, marker id).
- It validates every argument. The service must be listed. Redeploy builds the retained tag from the service and marker id itself and checks the image exists locally. Keep tags the image the service's container is currently running, found by inspection. The key must be allowed for the service. The value must match a strict character pattern.
- It never edits the user's compose file. It writes its own override file setting only the image, environment and a no-pull policy, then runs a fixed argument list, with no shell, that layers the override over the user's file and recreates one service without building.
- It has no database access, so it cannot confirm a set-config value came from a real snapshot. A compromised Phoenix could set an allowed key to a wrong, well-formed value. The blast radius ends there.
- The webhook driver sends a signed request containing the service, action, image, incident id and timestamp to a user-supplied URL, signed with a shared secret. The user's pipeline performs the action. Keeping the old image available is the user's responsibility.
- Every actuator call writes an action-started audit row before it and an action-finished row after. On restart, a started row with no finished row makes Phoenix read the real state, record it, and verify or escalate. It never re-runs the action.
- After any redeploy Phoenix verifies independently: it re-reads the running image through the read-only proxy and checks live metrics. A mismatch within the timeout is an escalation.
- The socket proxy becomes read-only. Its restart, pause and unpause rules are removed.

**Tier 3**
- Repository access moves from a single module-level root to per-service repository blocks in all six affected tools (repository search and read, git history, worktree, patch, GitHub and the test runner).
- The install and test commands run in a fresh Python virtual environment inside the Phoenix container with credentials removed from the environment. Other languages are unsupported in v1.0.
- Phoenix patches a worktree of the user's clone, runs the declared commands, and opens a pull request with the user's GitHub credentials. It cannot merge or approve.

**Runtime and packaging**
- Phoenix is its own Compose stack: API, watcher, Postgres, the optional Slack bridge, a read-only socket proxy and, for the builtin driver, the actuator.
- The watcher container mounts the user's compose directory and repository clones.
- The user's one required change to their own stack is an Alertmanager receiver and alert rules carrying the service label.
- Hardcoded lab names in prompts, policy and verification are removed. An audit of every module that names a lab service is part of the work.

**Build order** (each step ends with Phoenix's own tests passing)
1. Move the lab, move the two migrations, add the isolation test.
2. Configuration schema, loader and startup validation.
3. Audit and remove hardcoded names.
4. Alert allowlist and label handling.
5. Markers table, deployments endpoint, good and bad rules, baseline.
6. Rollback from markers.
7. Actuator interface, builtin actuator, webhook driver, independent verification, started and finished rows, read-only proxy.
8. Tier 3 per-service repository blocks.
9. Query and selector templates and the configuration check.
10. Containerise Phoenix, rewrite the README, full non-live suite green.

## Testing Decisions

**What a good test is.** It exercises behaviour that someone outside the module can observe: a response, a database row, a call made through an interface, a refusal. It does not assert on private helpers, call order or internal data structures. Every dependency outside Phoenix is replaced by a fake that is faithful at the boundary.

**Proposed seams** (to be confirmed by the owner before tickets are written). Three, each at an existing boundary, with the first doing most of the work:
1. **An incident run, end to end.** An alert enters through the webhook. Prometheus, Loki, the read-only Docker view, GitHub and the model are fakes. The actuator is a fake implementing the interface. The test asserts on what is observable afterwards: the incident's final status, the audit rows, the calls the fake actuator received, and the approval record. Most behaviours above (allowlist, target selection, unrecorded-deployment refusal, escalation, independent verification, started and finished rows) are tested here.
2. **The builtin actuator's HTTP interface.** Tested through its endpoints with a fake that records the compose command it would have run. This is where hostile inputs are exercised: unlisted services, unlisted keys, malformed values, a missing secret, shell metacharacters.
3. **The configuration file.** A configuration goes in, and either a loaded set of settings or a named error comes out. The configuration check runs against fake Prometheus and Loki.

**Modules covered.** The alert intake, the markers store and endpoints, the good and bad rules (with a fake clock and a fake Prometheus), target selection, the actuator interface and both drivers, the six Tier 3 tools against a temporary repository, the configuration loader and check, and the proxy configuration.

**Specific checks.**
- The lab isolation test (no Phoenix module references the lab).
- Phoenix's schema contains no lab tables.
- A Tier 3 run against a temporary repository that is not Phoenix's own, with no mention of Phoenix's root.
- The proxy allows only reads.
- A marker that Phoenix rolled back from is never selected, even when it is the newest good one.
- The webhook never returns an error for an unlabelled alert.

**Prior art in the codebase.**
- Graph, remediation and watcher tests that drive the agent with fakes (the graph, remediation dispatch, remediation redundancy and watcher approval tests).
- API tests that call endpoints with a test client (the approval endpoint tests and dashboard endpoint tests).
- The Slack bridge's offline tests, where the API, database and Slack are faked and logic is kept pure so tests need no network. This is the pattern to follow for the actuator and the configuration check.
- The existing tests that read the compose and proxy configuration (the compose environment and Docker socket proxy tests) are the model for the proxy and stack tests.
- The module lint test that fails on undefined names stays in force.

**No live acceptance.** The lab's five scenarios are not an acceptance gate. Real-world proof is the deferred second application.

## Out of Scope

- Kubernetes, ECS and any backend other than Docker Compose with Prometheus and Loki (approach A).
- A connector protocol such as MCP (approach C).
- Maintaining the lab or its five scenarios as a regression suite.
- The second foreign application (a separate repository), and any fixes it exposes.
- Languages other than Python for Tier 3.
- The stricter good-deployment check, a CI verdict endpoint, and Phoenix detecting deployments by watching containers.
- The SSH driver and the preflight authorisation step.
- Migrating existing marker files.
- Redaction of tool output before the model, alert grouping, per-service locks, traces, the evaluation runner and the ten-run stability gate.
- Secret detection of any kind.
- Per-user identity for approvals.

## Further Notes

**Assumptions I made that the decisions file does not state. Confirm or correct before tickets are written:**
- The deployments endpoint is authenticated with its own token (a new environment setting), separate from the approval token, and refuses everything when it is unset, mirroring the approval endpoint.
- The baseline step and the configuration check are command-line commands shipped with Phoenix.
- Ignored alerts are stored in their own table, separate from incidents, so they cannot enter investigation.
- The soak window default is 10 minutes, and the default timeout for the post-redeploy image check is left to the tickets to choose.
- The dashboard override for marking a marker good reuses the approver list and the existing approval token.

**Risks.**
- The builtin actuator holds root-equivalent access. A bug such as argument injection would be severe, which is why it is kept small and tested with hostile inputs, and why the webhook driver exists.
- A service that is quiet and broken passes the soak window and is called good.
- A user's next ordinary compose up undoes a rollback. The README must say so.
- The build order is mostly serial. The configuration loader blocks nearly everything, and the audit of hardcoded names touches several large modules at once, so parallel work is limited.
- Phoenix has not been run on a foreign project, so some assumptions about real compose files may fail. The second application exists to find those.
- The last full non-live test run in the repository predates the Slack bridge. A fresh baseline run should precede step 1.

**Delivery.** No issue tracker is configured for this repository, so this spec is a file only. Run `/setup-matt-pocock-skills` if you want it published as an issue with the `ready-for-agent` label. The file is uncommitted.
