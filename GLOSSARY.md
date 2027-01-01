# Phoenix

Phoenix is an agentic reliability engineer. It is attached to someone else's running project, investigates incidents in it, and takes the least invasive remediation the evidence supports.

## Language

**Phoenix**:
The agent and the stack around it that investigates and remediates incidents. It is separate from the project it protects.
_Avoid_: the bot, the SRE

**Project**:
The user's own application that Phoenix is attached to.
_Avoid_: the app, the target system, the lab

**Service**:
One container of the user's project that Phoenix protects. It is named once in `phoenix.yaml`, and a service that is not listed is invisible to Phoenix.
_Avoid_: microservice, workload, component

**Incident**:
One investigation opened by an accepted alert for a service.
_Avoid_: ticket, outage, event

**Alert allowlist**:
The set of alert names Phoenix will investigate. An alert outside it, or without a recognised service, is recorded as ignored.
_Avoid_: alert filter, alert rules

**Tier**:
How permanent a remediation is. Tier 1 acts on a running container, Tier 2 reverses a specific change, and Tier 3 changes the code through a pull request.
_Avoid_: level, severity

**Escalation**:
Ending an incident by handing it to a person without acting. `insufficient_evidence` is the escalation used when no hypothesis has two independent sources behind it.
_Avoid_: failure, giving up

**Execution policy**:
The setting that decides whether Phoenix waits for a person before acting. `guarded` holds Tier 2 for approval and `autonomous_lab` does not.
_Avoid_: mode, safety mode

**Approval**:
A person's answer to a held action. The first answer wins, and expiry is never an approval.
_Avoid_: confirmation, sign-off

## Deployments and rollback

**Marker**:
A record that a service was deployed, with its image, git ref, allowed-config snapshot and the marker it replaced. It states what was intended, not what is running.
_Avoid_: deployment record, release, history entry

**Baseline marker**:
The first marker for a service, recorded from what is running at onboarding and confirmed good by the user.
_Avoid_: initial deploy, seed

**Soak window**:
The time after a marker is written during which Phoenix watches for alerts on that service.
_Avoid_: bake time, probation

**Good marker**:
A marker whose soak window passed with no alert for its service. Only a good marker can be a rollback target.
_Avoid_: healthy deploy, stable release

**Bad marker**:
A marker Phoenix rolled back from. It is never a rollback target again.
_Avoid_: failed deploy

**Rollback marker**:
The marker Phoenix records itself after a deployment rollback: a copy of the target's image and config snapshot that names the marker it rolled back from. It starts unverified, and Phoenix never rolls back from it again.

**Rollback target**:
The newest good marker older than the suspect one, chosen by code and never by the model.
_Avoid_: previous version, last release

**Actuator**:
The part of Phoenix that changes the project's running state. It offers three operations: restart, redeploy and set a config value.
_Avoid_: executor, deployer, remediator

**Driver**:
The way an actuator is carried out: `builtin` (a narrow container with Docker access) or `webhook` (a signed request to the user's own system).
_Avoid_: backend, plugin, adapter

**Override file**:
A small file Phoenix owns that is layered over the user's compose file to change which image or config value a service runs. The user's own file is never edited.
_Avoid_: patch file, compose edit

**Keep tag**:
A tag Phoenix puts on a deployed image so that pruning cannot delete a rollback target.
_Avoid_: backup image, snapshot
