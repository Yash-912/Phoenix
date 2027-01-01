"""Remediation via docker-socket-proxy with tool-level allowlist.

Restart is no longer here: it goes through the Actuator (phoenix/actuator.py), the
one write path, with audited started and finished rows. What remains of the proxy
path is pause and unpause (unrouted), and this module re-checks them: only actions
in ALLOWED_DOCKER_ACTIONS can ever execute.
No raw exec, no image build, no network/volume management.

**Neither Tier 2 rollback is here.** A deployment rollback and a config rollback recreate a
container, which needs DELETE and NETWORKS, both denied by the proxy, so both go through the
Actuator, from markers (phoenix/graph/deployment_rollback.py and config_rollback.py). What
remains here acts on a running container through the proxy.
"""

from __future__ import annotations

import os

import requests

DOCKER_PROXY_URL = os.environ.get("DOCKER_PROXY_URL", "http://localhost:2375")

ALLOWED_DOCKER_ACTIONS = {
    "pause_worker": {"method": "POST", "path": "/containers/{name}/pause"},
    "resume_worker": {"method": "POST", "path": "/containers/{name}/unpause"},
}

# The container names a Tier 1 action may target. postgres, phoenix-api and the
# observability containers are deliberately absent. Checked in _call_proxy so
# every path to the proxy goes through it, not only the caller's choice.
# Transitional: this was health_tool's lab port table, moved here unchanged when
# health_tool stopped keeping one (ticket 07). The actuator work (ticket 13) replaces
# it with the configured services, and ticket 22 removes the constants.
ALLOWED_CONTAINER_NAMES = frozenset({
    "checkout-service", "auth-service", "payment-service", "worker-service", "api-gateway",
})

def _call_proxy(action: str, container_name: str) -> dict:
    spec = ALLOWED_DOCKER_ACTIONS.get(action)
    if spec is None:
        return {"status": "error", "error": f"action '{action}' not in allowlist"}
    if not isinstance(container_name, str) or container_name not in ALLOWED_CONTAINER_NAMES:
        return {
            "status": "error",
            "action": action,
            "error": f"container '{container_name}' not in the service allowlist",
            "allowed": sorted(ALLOWED_CONTAINER_NAMES),
        }
    url = f"{DOCKER_PROXY_URL}{spec['path'].format(name=container_name)}"
    try:
        response = requests.post(url, timeout=10)
        response.raise_for_status()
        return {"status": "ok", "action": action, "container": container_name}
    except requests.RequestException as exc:
        return {"status": "error", "error": str(exc)}


def pause_worker(container_name: str) -> dict:
    """Pause a worker container. Tier 1, low risk."""
    return _call_proxy("pause_worker", container_name)


def resume_worker(container_name: str) -> dict:
    """Resume a paused worker container. Tier 1, low risk."""
    return _call_proxy("resume_worker", container_name)


def clear_approved_cache(cache_key: str) -> dict:
    """Clear a Redis key. Tier 1, low risk. Only single-key DEL, no FLUSHALL.

    The RESP length prefix is computed from the encoded bytes, not len(cache_key):
    a key with any non-ASCII character has more UTF-8 bytes than Python
    characters, and a prefix built from the character count would frame the
    command wrong, corrupting the protocol for every byte after it.

    DEL's reply is read and checked rather than discarded. Redis answers with
    an integer reply (":0" or ":1", both legitimate -- 0 means the key was
    already gone) or an error reply ("-ERR ..."). Returning "ok" without
    reading the reply would report success on a command Redis rejected.
    """
    if not cache_key or not isinstance(cache_key, str):
        return {"status": "error", "error": "cache_key must be a non-empty string"}
    if "*" in cache_key or cache_key.upper() in ("*", "FLUSHALL", "FLUSHDB"):
        return {"status": "error", "error": "wildcard/flush not allowed"}
    try:
        import socket

        redis_host = os.environ.get("REDIS_HOST", "localhost")
        key_bytes = cache_key.encode("utf-8")
        cmd = (
            b"*2\r\n$3\r\nDEL\r\n$" + str(len(key_bytes)).encode("ascii") + b"\r\n"
            + key_bytes + b"\r\n"
        )
        s = socket.create_connection((redis_host, 6379), timeout=5)
        try:
            s.sendall(cmd)
            reply = s.recv(1024)
        finally:
            s.close()
    except OSError as exc:
        return {"status": "error", "error": str(exc)}

    if reply.startswith(b":"):
        return {
            "status": "ok",
            "action": "clear_approved_cache",
            "key": cache_key,
            "deleted": reply.strip(b"\r\n") == b":1",
        }
    if reply.startswith(b"-"):
        return {
            "status": "error",
            "error": reply.strip(b"\r\n").decode("utf-8", "replace").lstrip("-"),
        }
    return {
        "status": "error",
        "error": f"unexpected reply from redis: {reply!r}",
    }
