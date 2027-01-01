"""Choosing which config value a config rollback restores.

The config equivalent of rollback_target.py, and chosen the same way: by code, from the
deployment markers in Postgres. The deploy step records a snapshot of the config keys
phoenix.yaml lists for the service on every marker; the value restored is the one the
last good marker's snapshot holds. The model names a category and nothing else: no key, no
value and no marker id reaches this module from model output.

**The rule.** The suspect marker is the service's newest marker. The target is the newest
marker older than it whose state is good and that no Phoenix rollback marker names as the
one it undid. Only that one marker is looked at: if its snapshot does not hold the key, the
answer is a refusal, and an older good marker is not tried (a value from before a good
release is not the last good value).

**Which keys.** Only a key phoenix.yaml lists for the service can be a target. Phoenix does
not guess that a key is a secret from its name or its value (the spec's decision): the
user decides what is safe by listing it, and a key that is not listed is refused here, in
the rollback itself and again by the Actuator. A change to a secret is therefore never
rolled back: the secret is not listed, so the run escalates. Nothing else in a snapshot is
read, even if a key that is not listed got into one.

**Why it refuses rather than guesses.** Every path that cannot be established returns a
RollbackRefusal with a code, and the caller escalates:

- the key is not listed for the service (or the service is not configured);
- the history cannot be read, holds a row that cannot be read, or is empty;
- the newest marker is Phoenix's own rollback marker (stale evidence still scores after a
  rollback, and rolling back again is how a loop starts);
- no good marker is older than the suspect one (no good snapshot);
- the good marker's snapshot does not hold the key, or holds something that is not plain text;
- the service already reports the snapshot's value, so a rollback would change nothing.

The reasoning names markers and the key, never the value: it is shown to an approver and
kept in the audit trail.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from phoenix.graph import marker_store
from phoenix.graph.rollback_target import RollbackRefusal
from phoenix.registry import UnknownServiceError
from phoenix.tools import observer_config

HISTORY_LIMIT = 50

# The same limits the deployments endpoint puts on a recorded value (phoenix/api/schemas.py):
# plain text, no control characters, not empty. A snapshot that holds anything else was not
# written by the endpoint and is not restored.
_VALUE = re.compile(r"^[^\x00-\x1f\x7f]{1,1000}$")


@dataclass(frozen=True)
class ConfigRollbackTarget:
    """The key to restore, the value the last good snapshot holds, and the two markers."""

    key: str
    value: str
    marker_id: int
    from_marker_id: int
    reasoning: str


def _valid(marker) -> bool:
    return (
        isinstance(marker, dict)
        and isinstance(marker.get("id"), int)
        and not isinstance(marker.get("id"), bool)
        and marker.get("state") in ("unverified", "good", "bad")
        and isinstance(marker.get("config"), dict)
    )


def _listed(service_name: str, key) -> bool:
    if not isinstance(key, str) or not key:
        return False
    try:
        return key in observer_config.active().config_keys(service_name)
    except (UnknownServiceError, observer_config.NotConfiguredError):
        return False


def resolve_config_rollback_target(
    service_name: str,
    key: str,
    running_value: str | None = None,
    limit: int = HISTORY_LIMIT,
) -> ConfigRollbackTarget | RollbackRefusal:
    """The value to restore for `key`, or the reason nothing is safe. Never raises.

    `running_value` is what the service reports for the key now; it comes from the caller.
    Passing None means it could not be read, which never counts as already healed.
    """
    if not _listed(service_name, key):
        return RollbackRefusal(
            "key_not_listed",
            f"{key!r} is not a config key phoenix.yaml lists for {service_name!r}, so it is never rolled back",
        )

    try:
        markers = marker_store.recent_markers(service_name, limit=limit)
    except marker_store.MarkerStoreError as exc:
        return RollbackRefusal("history_unreadable", f"the deployment history could not be read: {exc}")
    except Exception as exc:  # noqa: BLE001 - anything unexpected is an unknown history
        return RollbackRefusal("history_unreadable", f"the deployment history could not be read: {type(exc).__name__}")

    if not markers:
        return RollbackRefusal("no_markers", f"{service_name} has no recorded deployments, so there is no snapshot to restore")
    if not all(_valid(marker) for marker in markers):
        return RollbackRefusal("history_unreadable", "the deployment history holds a row that could not be read")

    newest = markers[0]
    if newest.get("rolled_back_from") is not None:
        return RollbackRefusal(
            "already_rolled_back",
            f"the newest marker ({newest['id']}) is Phoenix's own rollback of marker {newest['rolled_back_from']}, "
            f"so rolling back again was refused",
        )

    undone = {marker["rolled_back_from"] for marker in markers if marker.get("rolled_back_from") is not None}
    target = next((m for m in markers[1:] if m["state"] == "good" and m["id"] not in undone), None)
    if target is None:
        return RollbackRefusal(
            "no_target",
            f"no good marker older than marker {newest['id']} exists for {service_name}, so there is no good snapshot to restore",
        )

    if key not in target["config"]:
        return RollbackRefusal(
            "snapshot_missing_key",
            f"the newest good marker ({target['id']}) has no value for {key} in its snapshot, so nothing is restored",
        )
    value = target["config"][key]
    # The Actuator refuses blank text too, so a blank value is refused here, before anything runs.
    if not isinstance(value, str) or not value.strip() or not _VALUE.match(value):
        return RollbackRefusal(
            "snapshot_value_unusable",
            f"marker {target['id']}'s snapshot holds a {key} that is not plain text, so it is not restored",
        )
    if running_value is not None and running_value == value:
        return RollbackRefusal(
            "already_at_target",
            f"{service_name} already reports the value marker {target['id']}'s snapshot holds for {key}, "
            f"so a rollback would change nothing",
        )

    return ConfigRollbackTarget(
        key=key,
        value=value,
        marker_id=target["id"],
        from_marker_id=newest["id"],
        reasoning=(
            f"restore {key} from marker {target['id']}'s snapshot, the newest good marker older than marker {newest['id']}"
        ),
    )
