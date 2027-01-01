# The lab (unmaintained example)

This folder holds the lab Phoenix was built against: five small services, the
chaos scripts that break them, a Compose file that runs them with Prometheus,
Loki and Alertmanager, and the Prometheus alert rules.

**It is not maintained and may stop working.** It is kept so a reader can see
what Phoenix was developed and tested against. It is not part of the product and
Phoenix does not depend on it.

What is known to be broken or odd:

- The payment service is disabled. It stored its charges in Phoenix's own
  database; that table and role are gone from `phoenix/db/init` and there is no
  replacement. Its compose service sits behind a profile nothing starts, and
  `api-gateway` no longer depends on it.
- The Compose file lives here but its mounts point back at `../../observability` (except Prometheus's scrape config, which is here),
  `../../infra` and `../../phoenix`. Compose reads `.env` from this folder, so copy
  or link the repo's `.env` here, or pass `--env-file ../../.env`.
- The chaos scripts run from the repository root as
  `python -m examples.lab.chaos.reset_all`. They use the `chaos/lib` package
  beside them (deployment history and the Compose actuator), which is the lab's
  own and no longer part of Phoenix.
- The tests under `tests/` and `chaos/` are not part of Phoenix's suite. Run them
  by path (for example `python -m pytest examples/lab/tests`). Tests marked `live`
  need the running lab.
