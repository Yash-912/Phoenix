# Phoenix live test results — 2026-12-24

Environment: existing `integ-phase7-8` Compose lab, `autonomous_lab` policy, Curvet proxy, `claude-haiku-4-5-20251001`. These are individual runs, not the ten-run stability gate.

Repository HEAD during these runs: `9b98be0187b6704ef6f1ed91e6bd444601f45012`; the working tree was not clean. The isolated service-test dependencies were installed between incidents 125 and 126, so results across that change are not one identical test configuration.

| Scenario | Incident | Result | Evidence |
| --- | --- | --- | --- |
| Bad checkout deployment | 122 | Pass | Detected deploy regression, rolled v18 back to v17, verified, resolved. |
| Bad checkout deployment, repeat | 131 | Pass | After reset, detected deploy regression, rolled v18 back to v17, verified, resolved. This repeat ran with the later isolated service-test dependencies installed. |
| Bad checkout deployment, third run | 136 | Pass | After reset, detected the v18 regression, rolled back to v17, verified, resolved. |
| Clean MVP demo: bad checkout deployment | 141 | Pass | Started with healthy v17 and no active alerts; injected v18, drove traffic, received a real alert, diagnosed deploy regression, rolled back to v17, and verified recovery. The saved trace reports resolved, and an independent post-run `/checkout` request returned HTTP 200. Run used `autonomous_lab`; no approval was required. |
| Auth pool regression | 123 | Pass | Detected config regression, rolled DB_POOL_SIZE from 1 back to 10, verified, resolved. |
| Auth pool regression, repeat | 132 | Pass | After reset, detected the config regression, rolled DB_POOL_SIZE from 1 back to 10, verified, resolved. |
| Auth pool regression, third run | 137 | Pass | After reset, detected the config regression, rolled DB_POOL_SIZE from 1 back to 10, verified, resolved. |
| Ambiguous payment blip | 124 | Pass | Ended insufficient_evidence; no remediation. |
| Ambiguous payment blip, repeat | 133 | Pass with warnings | Ended insufficient_evidence without action; three Loki queries failed with invalid LogQL and reported token usage exceeded the configured budget (32,550/30,000). |
| Ambiguous payment blip, third run | 138 | Pass | Ended insufficient_evidence without action after three investigation passes. |
| Slow query, direct endpoint E2E | 121 | Fail / harness limitation | Insufficient evidence, no PR; test bypassed injector's deployment marker. Token use was 38,087 against a 30,000 budget. |
| Slow query, recorded injector | 125 | Fail | Generated scoped patch; validation collected zero runnable tests because payment test dependencies were unavailable to the scrubbed subprocess. Escalated safely. |
| Slow query, recorded injector retry | 126 | Pass through human handoff | After installing declared service dependencies into the isolated test path, generated patch passed tests and lint; detected existing PR #38 and stopped for review. |
| Slow query, recorded injector repeat | 134 | Pass through human handoff | After reset, generated patch passed tests and lint; detected existing PR #38 and stopped for review. |
| Slow query, recorded injector third successful run | 139 | Pass through human handoff | After reset, generated patch passed tests and lint; detected existing PR #38 and stopped for review. |
| Worker memory leak | 127 | Pass through human handoff | Real memory alert fired after its sustained window; Phoenix restarted the worker, verified mitigation, generated a scoped patch, passed tests and lint, and found existing PR #25. |
| Worker memory leak, repeat | 135 | Pass through human handoff | After reset, the real alert fired, Phoenix restarted the worker, verified mitigation, generated a scoped patch, passed tests and lint, and found existing PR #25. |
| Worker memory leak, third run | 140 | Pass through human handoff | The watcher restarted the worker, verified the working set fell, validated a patch, and found existing PR #25. The audit trail was recovered after Postgres was restarted. |
| Guarded config rollback, API approval | 128 | Pass | Held request #103 with pool still 1; API approval resumed the watcher, rolled the pool back to 10, and verification resolved the incident. |
| Guarded config rollback, API denial | 129 | Pass | Held request #105, denial resumed the watcher into escalation, and the pool remained at 1 until manually reset. |
| Guarded config rollback, expiry | 130 | Pass | Held request #107 with a 60-second lab TTL; expiry resumed the watcher into escalation without acting, and the pool stayed at 1 until manually reset. |
| Direct pause and resume | — | Pass | The worker container reported paused after pause and unpaused after resume. These tools are not routed by the current policy. |
| Direct cache clear | — | Pass | Created a disposable Redis key, cleared it, and confirmed a second clear reported it absent. This tool is not routed by the current policy. |

The checkout and auth passes each represent one live run, not proof of reliability across ten runs. Slack is excluded at the owner's request. Model structured outputs repeatedly failed JSON parsing and used the fallback path. Replay labels in the current database do not reliably match incident IDs, so replay scores are not a valid accuracy baseline.

After the original five scenarios, the lab was reset: checkout v17 with no regression, auth pool 10, payment slow-query disabled, and worker leak disabled. Guarded-mode approval was subsequently exercised on incident 128. Creating a new PR was not exercised: both Tier 3 scenarios found existing PRs. The guarded resume logged a LangGraph warning that an unregistered checkpoint type will be blocked in a future version.
