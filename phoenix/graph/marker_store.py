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
SELECT id, service, image, git_ref, config, state, recorded_at, replaces_id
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
        }
        for marker_id, row_service, image, git_ref, config, state, recorded_at, replaces_id in rows
    ]
