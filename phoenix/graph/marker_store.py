"""The observer's read of deployment markers, from Postgres.

The API records markers (POST /deployments); the observer only reads them, through
the graph's own pool (persist._get_pool), the same as its other reads.

A database that cannot be read raises MarkerStoreError. It never returns an empty
list: an empty history reads as "this service was never deployed", and the diagnosis
and the rollback target would act on that. The caller reports the error instead.

Each marker is returned in the shape the correlation and rollback code already read
(timestamp, image_tag, git_commit, config), plus its id, its state and the id of the
marker it replaced.
"""

from phoenix.graph import persist

RECENT_MARKERS = """
SELECT id, service, image, git_ref, config, state, recorded_at, replaces_id, rolled_back_from_id
FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT %(limit)s
"""


class MarkerStoreError(RuntimeError):
    """The markers could not be read, so nothing may be concluded about the history."""


def recent_markers(service: str, limit: int = 10) -> list[dict]:
    """The service's markers, newest first, at most `limit`."""
    pool = persist._get_pool()
    if pool is None:
        raise MarkerStoreError("the database is not available, so the deployment history cannot be read")
    try:
        with pool.connection() as conn:
            rows = conn.execute(RECENT_MARKERS, {"service": service, "limit": limit}).fetchall()
    except Exception as exc:  # noqa: BLE001 - any failure to read is an unknown history, not an empty one
        raise MarkerStoreError(f"could not read the deployment history: {type(exc).__name__}") from exc
    return [
        {
            "id": marker_id,
            "service": row_service,
            "timestamp": recorded_at.isoformat(),
            "image_tag": image,
            "git_commit": git_ref or "unknown",
            "config": config or {},
            "state": state,
            "previous_marker": replaces_id,
            "rolled_back_from": rolled_back_from,
        }
        for marker_id, row_service, image, git_ref, config, state, recorded_at, replaces_id, rolled_back_from in rows
    ]


# --- the soak rule ---------------------------------------------------------------------
#
# These are the only writes of a marker's state in the observer. The soak rule is the one
# caller of soak_mark_good; the API records markers and never updates one. Each write is
# conditional on the marker still being unverified, so a marker that went bad (a rollback
# away from it) or is already good is never touched, and a repeat is a no-op.

SOAK_UNVERIFIED_RESULTS = ("alert_firing", "prometheus_unreachable", "prometheus_unreadable")

MARKERS_TO_SOAK = """
SELECT id, service, recorded_at FROM markers
WHERE state = 'unverified'
  AND (soak_result IS NULL OR soak_result IN ('prometheus_unreachable', 'prometheus_unreadable'))
ORDER BY recorded_at, id
"""

MARK_GOOD = """
UPDATE markers SET state = 'good', soak_result = 'quiet'
WHERE id = %(id)s AND state = 'unverified'
"""

RECORD_UNVERIFIED = """
UPDATE markers SET soak_result = %(result)s
WHERE id = %(id)s AND state = 'unverified'
"""


def _pool_or_raise(consequence: str):
    pool = persist._get_pool()
    if pool is None:
        raise MarkerStoreError(f"the database is not available, so {consequence}")
    return pool


def markers_to_soak() -> list[dict]:
    """Unverified markers whose soak check has not found an alert yet, oldest first.

    A marker whose window saw a firing alert is final and is not listed again.
    """
    pool = _pool_or_raise("the markers to check cannot be read")
    try:
        with pool.connection() as conn:
            rows = conn.execute(MARKERS_TO_SOAK).fetchall()
    except Exception as exc:  # noqa: BLE001
        raise MarkerStoreError(f"could not read the markers to check: {type(exc).__name__}") from exc
    return [{"id": marker_id, "service": service, "recorded_at": recorded_at} for marker_id, service, recorded_at in rows]


def _conditional_update(sql: str, params: dict, what: str) -> bool:
    pool = _pool_or_raise(f"{what} was not recorded")
    try:
        with pool.connection() as conn:
            changed = conn.execute(sql, params).rowcount
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        raise MarkerStoreError(f"{what} was not recorded: {type(exc).__name__}") from exc
    return changed == 1


# --- the deployment rollback's writes ---------------------------------------------------
#
# A rollback writes two things. The marker it rolled back from becomes bad (never good: the
# only state written here), and Phoenix records its own marker: a copy of the target's image,
# git reference and config snapshot, naming the marker it undid. The rollback marker starts
# unverified, as the table default; only the soak rule can make it good.

MARK_BAD = "UPDATE markers SET state = 'bad' WHERE id = %(id)s"

LOCK_SERVICE_MARKERS = "SELECT pg_advisory_xact_lock(hashtext(%(lock_key)s))"

INSERT_ROLLBACK_MARKER = """
INSERT INTO markers (service, image, git_ref, config, replaces_id, rolled_back_from_id)
SELECT service, image, git_ref, config,
    (SELECT id FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT 1),
    %(from_id)s
FROM markers WHERE id = %(target)s AND service = %(service)s
RETURNING id
"""


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def mark_bad(marker_id: int) -> bool:
    """Make a marker bad, whatever state it was in. False when no such marker exists.

    Bad is permanent: nothing in the observer writes a marker's state back.
    """
    if not _is_id(marker_id):
        raise ValueError(f"not a marker id: {marker_id!r}")
    return _conditional_update(MARK_BAD, {"id": marker_id}, f"marker {marker_id} becoming bad")


def record_rollback_marker(service: str, target_id: int, from_id: int) -> int:
    """Insert Phoenix's own marker for a rollback to `target_id` from `from_id`; return its id.

    Under the same advisory lock the API takes when it records a marker, so the marker it
    replaces is the service's newest one. Raises MarkerStoreError when nothing was inserted.
    """
    if not _is_id(target_id) or not _is_id(from_id):
        raise ValueError("a rollback marker needs two marker ids")
    pool = _pool_or_raise("the rollback marker was not recorded")
    try:
        with pool.connection() as conn:
            conn.execute(LOCK_SERVICE_MARKERS, {"lock_key": f"markers:{service}"})
            rows = conn.execute(
                INSERT_ROLLBACK_MARKER, {"service": service, "target": target_id, "from_id": from_id}
            ).fetchall()
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        raise MarkerStoreError(f"the rollback marker was not recorded: {type(exc).__name__}") from exc
    if len(rows) != 1:
        raise MarkerStoreError(f"the rollback marker was not recorded: marker {target_id} was not found for {service}")
    return rows[0][0]


# A config rollback records the state it leaves: the marker it rolled back from (image and git
# reference unchanged, because a config rollback redeploys nothing) with the one restored key
# put back from the target's snapshot. The value is taken by the database from the target's
# own row, so it never passes through Python and no caller can supply one.
INSERT_CONFIG_ROLLBACK_MARKER = """
INSERT INTO markers (service, image, git_ref, config, replaces_id, rolled_back_from_id)
SELECT f.service, f.image, f.git_ref,
    COALESCE(f.config, '{}'::jsonb) || jsonb_build_object(%(key)s::text, t.config -> %(key)s),
    (SELECT id FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT 1),
    %(from_id)s
FROM markers f, markers t
WHERE f.id = %(from_id)s AND f.service = %(service)s
  AND t.id = %(target)s AND t.service = %(service)s AND t.config ? %(key)s
RETURNING id
"""


def record_config_rollback_marker(service: str, key: str, target_id: int, from_id: int) -> int:
    """Insert Phoenix's own marker for a config rollback of `key` to `target_id` from `from_id`; return its id.

    Raises MarkerStoreError when nothing was inserted (including a target snapshot that does not hold `key`).
    """
    if not _is_id(target_id) or not _is_id(from_id):
        raise ValueError("a rollback marker needs two marker ids")
    if not isinstance(key, str) or not key:
        raise ValueError("a config rollback marker needs the key that was restored")
    pool = _pool_or_raise("the rollback marker was not recorded")
    try:
        with pool.connection() as conn:
            conn.execute(LOCK_SERVICE_MARKERS, {"lock_key": f"markers:{service}"})
            rows = conn.execute(
                INSERT_CONFIG_ROLLBACK_MARKER,
                {"service": service, "key": key, "target": target_id, "from_id": from_id},
            ).fetchall()
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        raise MarkerStoreError(f"the rollback marker was not recorded: {type(exc).__name__}") from exc
    if len(rows) != 1:
        raise MarkerStoreError(
            f"the rollback marker was not recorded: marker {target_id} holds no {key} for {service}"
        )
    return rows[0][0]


def soak_mark_good(marker_id: int) -> bool:
    """Make an unverified marker good. False when it was no longer unverified (nothing changed)."""
    return _conditional_update(MARK_GOOD, {"id": marker_id}, f"marker {marker_id} becoming good")


def soak_record_unverified(marker_id: int, result: str) -> bool:
    """Record why a marker stays unverified. Never changes its state."""
    if result not in SOAK_UNVERIFIED_RESULTS:
        raise ValueError(f"not a soak result that leaves a marker unverified: {result!r}")
    return _conditional_update(RECORD_UNVERIFIED, {"id": marker_id, "result": result}, f"the soak result of marker {marker_id}")


# --- the baseline ------------------------------------------------------------------
#
# The one INSERT that names a state. `phoenix baseline` calls it after the user has
# confirmed the image the container is running; nothing else records a marker as good
# by insertion (the API's INSERT leaves the state to the table default).

LOCK_SERVICE_MARKERS = "SELECT pg_advisory_xact_lock(hashtext(%(lock_key)s));"

INSERT_BASELINE_MARKER = """
INSERT INTO markers (service, image, git_ref, config, state, replaces_id)
VALUES (
    %(service)s, %(image)s, NULL, %(config)s, 'good',
    (SELECT id FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT 1)
)
RETURNING id, service, state, recorded_at, replaces_id
"""


def record_baseline_marker(service: str, image: str, config: dict | None = None) -> dict:
    """Insert one marker already marked good, for a baseline the user confirmed.

    Raises MarkerStoreError when there is no database or the write fails, so nothing is
    ever reported as recorded that was not.
    """
    from psycopg.types.json import Jsonb

    pool = _pool_or_raise("the baseline was not recorded")
    try:
        with pool.connection() as conn:
            conn.execute(LOCK_SERVICE_MARKERS, {"lock_key": f"markers:{service}"})
            row = conn.execute(INSERT_BASELINE_MARKER, {
                "service": service, "image": image, "config": Jsonb(config or {}),
            }).fetchone()
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        raise MarkerStoreError(f"the baseline was not recorded: {type(exc).__name__}") from exc
    marker_id, row_service, state, recorded_at, replaces_id = row
    return {"id": marker_id, "service": row_service, "state": state,
            "recorded_at": recorded_at, "replaces_id": replaces_id}


GET_MARKER = """
SELECT id, service, image, state FROM markers WHERE id = %(id)s AND service = %(service)s
"""


def get_marker(service: str, marker_id) -> dict | None:
    """One marker's id, service, image and state, or None when that service has no such marker.

    The lookup is scoped to the service, so another service's marker is never returned. An
    id that is not a plain number cannot match and is not queried. Raises MarkerStoreError
    when the database cannot be read: a failed read is never reported as 'no such marker'.
    """
    text = str(marker_id) if marker_id is not None else ""
    if not text.isascii() or not text.isdigit():
        return None
    pool = _pool_or_raise("the marker cannot be read")
    try:
        with pool.connection() as conn:
            row = conn.execute(GET_MARKER, {"id": int(text), "service": service}).fetchone()
    except Exception as exc:  # noqa: BLE001
        raise MarkerStoreError(f"could not read the marker: {type(exc).__name__}") from exc
    if row is None:
        return None
    found_id, found_service, image, state = row
    return {"id": found_id, "service": found_service, "image": image, "state": state}
