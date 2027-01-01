"""Choosing which marker a deployment rolls back to.

The target is a decision with consequences, so it is made here, by code, from the
deployment markers in Postgres. The model can say "this looks like a bad deploy"; it
cannot name the marker or the image to restore, and nothing in the graph lets a version
or marker id arrive from model output.

**The rule.** The suspect marker is the service's newest marker. The target is the newest
marker older than it whose state is good. Unverified and bad markers are skipped, and so
is any marker that a Phoenix rollback marker names as the one it rolled back from, even if
its state still reads good (a belt for the braces of the state write).

**Why it refuses rather than guesses.** Every path that cannot be established returns a
RollbackRefusal with a code and a reason, and the caller escalates:

- the history cannot be read, or is empty;
- the running image cannot be read;
- the running image is not the newest marker's (the history is stale, so "newest" says
  nothing about what is running);
- the newest marker is Phoenix's own rollback marker (stale evidence of the bad release
  still scores after a rollback, and rolling back a healed service again is how a loop
  starts);
- no good marker is older than the suspect one;
- the target would run the same image as the suspect, which changes nothing.

An image matches a marker when it is the marker's image reference or the retained tag the
actuator gives the marker's image (`phoenix-keep/<service>:<marker id>`).
"""

from __future__ import annotations

from dataclasses import dataclass

from phoenix.graph import marker_store

HISTORY_LIMIT = 50


@dataclass(frozen=True)
class RollbackTarget:
    """The marker to restore, and the marker being rolled back from."""

    marker_id: int
    image: str
    from_marker_id: int
    from_image: str
    reasoning: str


@dataclass(frozen=True)
class RollbackRefusal:
    """Why no rollback is safe. `code` names the case; `reason` is what the trail shows."""

    code: str
    reason: str


def retained_tag(service: str, marker_id: int) -> str:
    """The tag the actuator keeps a marker's image under."""
    return f"phoenix-keep/{service}:{marker_id}"


def image_matches_marker(service: str, running_image, marker: dict) -> bool:
    """True when the running image is this marker's image or its retained tag."""
    if not isinstance(running_image, str) or not running_image.strip():
        return False
    running = running_image.strip()
    image = marker.get("image_tag")
    if isinstance(image, str) and image.strip() and running == image.strip():
        return True
    return running == retained_tag(service, marker["id"])


def running_image_of(container_state) -> str | None:
    """The image reference a container inspect reports, or None when it cannot be read.

    This is `Config.Image`, the reference the container was created from. The error
    envelope the Docker read returns, and anything malformed, is None.
    """
    if not isinstance(container_state, dict) or container_state.get("status") == "error":
        return None
    config = container_state.get("Config")
    image = config.get("Image") if isinstance(config, dict) else None
    return image.strip() if isinstance(image, str) and image.strip() else None


def _valid(marker) -> bool:
    return (
        isinstance(marker, dict)
        and isinstance(marker.get("id"), int)
        and not isinstance(marker.get("id"), bool)
        and isinstance(marker.get("image_tag"), str)
        and bool(marker["image_tag"].strip())
        and marker.get("state") in ("unverified", "good", "bad")
    )


def resolve_rollback_target(
    service_name: str,
    running_image: str | None,
    limit: int = HISTORY_LIMIT,
) -> RollbackTarget | RollbackRefusal:
    """The marker to restore, or the reason nothing is safe. Never raises.

    `running_image` is what the read-only view reports for the live container. It comes
    from the caller; the target does not.
    """
    try:
        markers = marker_store.recent_markers(service_name, limit=limit)
    except marker_store.MarkerStoreError as exc:
        return RollbackRefusal("history_unreadable", f"the deployment history could not be read: {exc}")
    except Exception as exc:  # noqa: BLE001 - anything unexpected is an unknown history
        return RollbackRefusal("history_unreadable", f"the deployment history could not be read: {type(exc).__name__}")

    if not markers:
        return RollbackRefusal("no_markers", f"{service_name} has no recorded deployments, so there is nothing to roll back to")
    if not all(_valid(marker) for marker in markers):
        return RollbackRefusal("history_unreadable", "the deployment history holds a row that could not be read")

    newest = markers[0]
    if not isinstance(running_image, str) or not running_image.strip():
        return RollbackRefusal(
            "running_image_unreadable",
            f"the image running for {service_name} could not be read, so it cannot be compared with the newest marker",
        )
    if not image_matches_marker(service_name, running_image, newest):
        return RollbackRefusal(
            "running_image_differs_from_newest",
            f"{service_name} is running {running_image.strip()!r}, but the newest marker ({newest['id']}) records "
            f"{newest['image_tag']!r}; the history is stale, so no rollback was made",
        )
    if newest.get("rolled_back_from") is not None:
        return RollbackRefusal(
            "already_rolled_back",
            f"the newest marker ({newest['id']}) is Phoenix's own rollback of marker {newest['rolled_back_from']}, "
            f"so rolling back again was refused",
        )

    undone = {marker["rolled_back_from"] for marker in markers if marker.get("rolled_back_from") is not None}
    for marker in markers[1:]:
        if marker["state"] != "good" or marker["id"] in undone:
            continue
        if marker["image_tag"].strip() == newest["image_tag"].strip():
            return RollbackRefusal(
                "target_is_the_running_image",
                f"the newest good marker ({marker['id']}) records the image already running, so a rollback would change nothing",
            )
        return RollbackTarget(
            marker_id=marker["id"],
            image=marker["image_tag"].strip(),
            from_marker_id=newest["id"],
            from_image=newest["image_tag"].strip(),
            reasoning=(
                f"marker {marker['id']} ({marker['image_tag'].strip()}) is the newest good marker older than "
                f"marker {newest['id']} ({newest['image_tag'].strip()})"
            ),
        )

    return RollbackRefusal(
        "no_target",
        f"no good marker older than marker {newest['id']} exists for {service_name}, so there is nothing safe to restore",
    )
