"""phoenix baseline: record what a service is running now as its first good marker.

Onboarding step. Without a baseline the first rollback has no target. The command reads
the service's container through the read-only docker-socket-proxy view, shows the image
it found, and only after an explicit confirmation records one marker already marked
good. The image written is the one read from the container; there is no option to
type one.

Fails closed, recording nothing when:
- the service is not in the configuration (a container name is not a service);
- the running image cannot be read (proxy unreachable, container missing or stopped,
  no image reference in the inspect);
- the answer is anything but `yes`/`y`, or the input ends;
- stdin is not a terminal and --yes was not given (nothing is ever assumed).

Writing the good marker: the markers table (012) lets phoenix_app INSERT, and an
INSERT may name any column, so this path's INSERT names state = 'good' itself. The
deployments endpoint's INSERT never names it, so a deploy report can only ever be
unverified; only this explicit, confirmed command writes a good marker directly. No
migration or extra grant is needed.

Exit codes: 0 recorded, 1 declined, unreadable image or the store failed, 2 usage,
unknown service or unreadable configuration.
"""

import os
import sys
from typing import Callable, Mapping, Sequence

from phoenix.cli import command
from phoenix.config import ConfigError, config_path, load_settings
from phoenix.tools import docker_tool, observer_config

USAGE = "usage: python -m phoenix baseline SERVICE [--config PATH] [--yes]"

LOCK_SERVICE_MARKERS = "SELECT pg_advisory_xact_lock(hashtext(%(lock_key)s));"

# Same shape as the API's INSERT (db.INSERT_MARKER, replaces_id from the newest marker),
# but state is named. The image is always a bound parameter.
INSERT_GOOD_MARKER = """
INSERT INTO markers (service, image, git_ref, config, state, replaces_id)
VALUES (
    %(service)s, %(image)s, NULL, %(config)s, 'good',
    (SELECT id FROM markers WHERE service = %(service)s ORDER BY recorded_at DESC, id DESC LIMIT 1)
)
RETURNING id, service, state, recorded_at, replaces_id;
"""


class UnreadableImage(Exception):
    pass


def running_image(inspect) -> str:
    """The image reference of a running container, or UnreadableImage saying why not."""
    if not isinstance(inspect, dict):
        raise UnreadableImage("unexpected response from the docker view")
    if inspect.get("status") == "error":
        raise UnreadableImage(str(inspect.get("error") or "the docker view returned an error"))
    state = inspect.get("State")
    if not isinstance(state, dict) or state.get("Running") is not True:
        raise UnreadableImage("the container is not running")
    config = inspect.get("Config")
    image = config.get("Image") if isinstance(config, dict) else None
    if not isinstance(image, str) or not image.strip():
        raise UnreadableImage("the container reports no image")
    return image.strip()


def record_good_marker(service: str, image: str, config: dict) -> dict:
    """INSERT the good marker through DATABASE_URL (the phoenix_app role)."""
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    with psycopg.connect(url, row_factory=dict_row) as conn:
        conn.execute(LOCK_SERVICE_MARKERS, {"lock_key": f"markers:{service}"})
        row = conn.execute(INSERT_GOOD_MARKER, {
            "service": service, "image": image, "config": Jsonb(config),
        }).fetchone()
    return dict(row)


def _parse(argv: Sequence[str]):
    service, path, yes = None, None, False
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--yes":
            yes = True
        elif arg == "--config" and args and path is None:
            path = args.pop(0)
        elif not arg.startswith("-") and service is None:
            service = arg
        else:
            return None
    return (service, path, yes) if service else None


def run(argv: Sequence[str], env: Mapping[str, str], *, input_fn: Callable[[str], str] = input,
        reader: Callable[[str], dict] = docker_tool.get_container_state,
        recorder: Callable[[str, str, dict], dict] = record_good_marker,
        interactive: bool | None = None) -> int:
    parsed = _parse(argv)
    if parsed is None:
        print(USAGE, file=sys.stderr)
        return 2
    service, path, yes = parsed
    if interactive is None:
        interactive = sys.stdin.isatty()
    try:
        settings = load_settings(path or config_path(env), env)
    except ConfigError as exc:
        print(f"baseline: invalid configuration: {exc}", file=sys.stderr)
        return 2
    config = observer_config.configure(settings)
    if service not in config.registry.names():
        print(f"baseline: {service!r} is not a configured service "
              f"(known: {', '.join(config.registry.names())})", file=sys.stderr)
        return 2
    if not interactive and not yes:
        print("baseline: input is not a terminal; pass --yes to confirm without a prompt. "
              "Nothing was recorded.", file=sys.stderr)
        return 2

    try:
        image = running_image(reader(service))
    except UnreadableImage as exc:
        print(f"baseline: cannot read what {service} is running: {exc}. Nothing was recorded.",
              file=sys.stderr)
        return 1
    print(f"{service} is running image: {image}")

    if not yes:
        try:
            answer = input_fn(f"Record this as the good baseline for {service}? [yes/no] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("baseline: declined. Nothing was recorded.")
            return 1
    try:
        marker = recorder(service, image, {})
    except Exception as exc:  # noqa: BLE001 - any store failure means nothing is known to be recorded
        print(f"baseline: could not record the marker: {exc}", file=sys.stderr)
        return 1
    print(f"baseline: recorded good marker {marker.get('id')} for {service} ({image})")
    return 0


@command("baseline")
def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    return run(argv, env)
