"""phoenix.yaml: the one file that names everything specific to a user's system.

The API and the watcher read it once at startup. A missing or invalid required part
stops the process with a message that names the field (ConfigError). Nothing here
falls back to a looser setting: an unknown key, a value of the wrong type, a bad
number or a duplicate is refused, never ignored or defaulted, because a typo in a
safety setting must not quietly turn into a weaker one.

Secrets are never in the file. A secret is referenced by the NAME of an environment
variable (token_env, secret_env, api_key_env), and a variable that is not set is an
error that names both the field and the variable. The secret's value is read into the
settings and is never put into an error message.

This module needs only PyYAML and the standard library, so the API image can carry it
without the graph's dependencies.
"""

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

import yaml

ENV_CONFIG_PATH = "PHOENIX_CONFIG"
DEFAULT_CONFIG_FILE = "phoenix.yaml"

# Kept in step with phoenix.graph.safety_policy.EXECUTION_POLICIES by a test; this module
# does not import the graph so that the API image does not need it.
EXECUTION_POLICIES: tuple[str, ...] = ("guarded", "autonomous_lab")
DEFAULT_EXECUTION_POLICY = "guarded"
DEFAULT_APPROVAL_TTL_SECONDS = 900
DEFAULT_SOAK_WINDOW_SECONDS = 600

DEFAULT_ALERT_NAMES = frozenset({"HighErrorRate", "HighLatency", "ServiceDown"})
DEFAULT_SERVICE_LABEL = "service"
DRIVERS = ("builtin", "webhook")

SERVICE_PLACEHOLDER = "{service}"
DEFAULT_QUERIES = {
    "error_rate": (
        '(sum(rate(http_requests_total{job="{service}",status=~"5.."}[5m])) or vector(0))'
        ' / sum(rate(http_requests_total{job="{service}"}[5m]))'
    ),
    "p95_latency": (
        'histogram_quantile(0.95, sum by (le) '
        '(rate(http_request_duration_seconds_bucket{job="{service}"}[5m])))'
    ),
    "request_rate": 'sum(rate(http_requests_total{job="{service}"}[5m]))',
    "up": 'up{job="{service}"}',
    "memory": 'process_resident_memory_bytes{job="{service}"}',
}
DEFAULT_SELECTORS = {"logs": '{container="{service}"}'}

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_CONFIG_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    """The configuration is missing or invalid. The process must not start on it."""

    def __init__(self, field: str, message: str, source: Path | None = None):
        self.field = field
        self.message = message
        self.source = source
        where = f"{source}: " if source else ""
        super().__init__(f"{where}{field}: {message}" if field else f"{where}{message}")


@dataclass(frozen=True)
class Backends:
    prometheus: str
    loki: str
    compose_project: str | None
    compose_file: str | None


@dataclass(frozen=True)
class RepoSettings:
    path: str
    source_dir: str
    base_branch: str
    install_command: str
    test_command: str
    lint_command: str | None
    language: str = "python"  # the only language Tier 3 supports in v1.0


@dataclass(frozen=True)
class ServiceSettings:
    name: str
    container: str
    compose_service: str
    prometheus_job: str
    alert_label_value: str
    restart: bool
    config_keys: tuple[str, ...]
    repo: RepoSettings | None
    queries: Mapping[str, str]  # overrides only
    selector: str | None  # override of the log selector template
    health_url: str | None = None  # the service's own health endpoint; no default
    business_url: str | None = None  # an endpoint that proves it serves traffic; no default


@dataclass(frozen=True)
class AlertSettings:
    service_label: str
    allowlist: frozenset[str]


@dataclass(frozen=True)
class ActuatorSettings:
    driver: str
    url: str
    secret: str


@dataclass(frozen=True)
class PolicySettings:
    execution_policy: str
    approvers: frozenset[str]
    approval_ttl_seconds: int


@dataclass(frozen=True)
class ModelSettings:
    base_url: str
    model: str
    api_key: str


@dataclass(frozen=True)
class Settings:
    backends: Backends
    services: tuple[ServiceSettings, ...]
    alerts: AlertSettings
    queries: Mapping[str, str]
    selectors: Mapping[str, str]
    actuator: ActuatorSettings
    soak_window_seconds: int
    policy: PolicySettings
    model: ModelSettings | None


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a key written twice, where PyYAML keeps the last silently."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, (str, int, float, bool)) or key is None:
                if key in seen:
                    raise ConfigError(str(key), "is written more than once")
                seen.add(key)
        return super().construct_mapping(node, deep)


def config_path(env: Mapping[str, str] = os.environ) -> Path:
    raw = env.get(ENV_CONFIG_PATH, "").strip()
    return Path(raw) if raw else Path(DEFAULT_CONFIG_FILE)


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _mapping(node, path, required=(), optional=()):
    if not isinstance(node, dict):
        raise ConfigError(path, "must be a mapping")
    for key in node:
        if not isinstance(key, str):
            raise ConfigError(path, f"has a key that is not text: {key!r}")
        if key not in required and key not in optional:
            raise ConfigError(_join(path, key), "is not a known setting")
    for key in required:
        if key not in node or node[key] is None:
            raise ConfigError(_join(path, key), "is required")
    return node


def _text(value, path):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(path, "must be non-empty text")
    return value.strip()


def _url(value, path):
    text = _text(value, path)
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(path, f"must be an http or https URL, not {text!r}")
    return text


def webhook_url_problem(value) -> str | None:
    """Why this cannot be a webhook URL, or None when it can.

    http or https only, a real host, no credentials in the URL (the shared secret is
    the credential), no fragment, no whitespace or control characters, a valid port.
    """
    if not isinstance(value, str) or not value.strip():
        return "must be non-empty text"
    if value != value.strip() or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "must not contain whitespace or control characters"
    try:
        parsed = urlparse(value)
        parsed.port  # noqa: B018 - raises ValueError for a port that is not a number
    except ValueError:
        return "is not a valid URL"
    if parsed.scheme not in ("http", "https"):
        return "must be an http or https URL"
    if not parsed.hostname:
        return "must name a host"
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return "must not carry credentials"
    if parsed.fragment:
        return "must not carry a fragment"
    return None


def _webhook_url(value, path):
    text = _text(value, path)
    problem = webhook_url_problem(text)
    if problem:
        raise ConfigError(path, f"webhook url {problem}")
    return text


def _bool(value, path):
    if not isinstance(value, bool):
        raise ConfigError(path, "must be true or false")
    return value


def _positive_int(value, path):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(path, "must be a whole number")
    if value <= 0:
        raise ConfigError(path, f"must be positive, not {value}")
    return value


def _text_list(value, path, pattern=None, unique=True):
    if not isinstance(value, list):
        raise ConfigError(path, "must be a list")
    out = []
    for i, item in enumerate(value):
        item_path = f"{path}[{i}]"
        text = _text(item, item_path)
        if pattern is not None and not pattern.match(text):
            raise ConfigError(item_path, f"{text!r} is not a valid value")
        if unique and text in out:
            raise ConfigError(path, f"lists {text!r} more than once")
        out.append(text)
    return out


def _template(value, path):
    text = _text(value, path)
    if SERVICE_PLACEHOLDER not in text:
        raise ConfigError(path, f"must contain {SERVICE_PLACEHOLDER}")
    return text


def _templates(node, path, allowed):
    node = _mapping(node, path, optional=allowed)
    return {key: _template(value, _join(path, key)) for key, value in node.items()}


def _secret(env, name, path):
    name = _text(name, path)
    if not _ENV_NAME.match(name):
        raise ConfigError(path, f"{name!r} is not an environment variable name")
    value = env.get(name, "")
    if not value.strip():
        raise ConfigError(path, f"environment variable {name} is not set")
    return value


_BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
SUPPORTED_LANGUAGE = "python"


def is_safe_branch_name(name) -> bool:
    """A plain branch name: no leading dash, no shell or ref syntax, nothing read as a range."""
    return (
        isinstance(name, str)
        and bool(_BRANCH_NAME.fullmatch(name))
        and ".." not in name
        and "//" not in name
        and not name.endswith(("/", ".", ".lock"))
    )


def _repo(node, path):
    node = _mapping(
        node, path,
        required=("path", "source_dir", "install_command", "test_command"),
        optional=("base_branch", "lint_command", "language"),
    )
    language = _text(node.get("language", SUPPORTED_LANGUAGE), _join(path, "language")).lower()
    if language != SUPPORTED_LANGUAGE:
        raise ConfigError(
            _join(path, "language"),
            f"{language!r} is not supported: Phoenix v1.0 patches and tests Python repositories only",
        )
    base_branch = _text(node.get("base_branch", "main"), _join(path, "base_branch"))
    if not is_safe_branch_name(base_branch):
        raise ConfigError(_join(path, "base_branch"), f"{base_branch!r} is not a plain branch name")
    lint = node.get("lint_command")
    return RepoSettings(
        path=_text(node["path"], _join(path, "path")),
        source_dir=_text(node["source_dir"], _join(path, "source_dir")),
        base_branch=base_branch,
        install_command=_text(node["install_command"], _join(path, "install_command")),
        test_command=_text(node["test_command"], _join(path, "test_command")),
        lint_command=None if lint is None else _text(lint, _join(path, "lint_command")),
        language=language,
    )


def _service(node, path):
    node = _mapping(
        node, path,
        required=("name",),
        optional=("container", "compose_service", "prometheus_job", "alert_label_value",
                  "restart", "config_keys", "repo", "queries", "selector", "health_url", "business_url"),
    )
    name = _text(node["name"], _join(path, "name"))
    if not _NAME.match(name):
        raise ConfigError(_join(path, "name"), f"{name!r} may use only letters, digits, '.', '_' and '-'")

    def derived(key):
        return _text(node[key], _join(path, key)) if key in node else name

    return ServiceSettings(
        name=name,
        container=derived("container"),
        compose_service=derived("compose_service"),
        prometheus_job=derived("prometheus_job"),
        alert_label_value=derived("alert_label_value"),
        restart=_bool(node["restart"], _join(path, "restart")) if "restart" in node else False,
        config_keys=tuple(_text_list(node.get("config_keys", []), _join(path, "config_keys"), _CONFIG_KEY)),
        repo=_repo(node["repo"], _join(path, "repo")) if node.get("repo") is not None else None,
        queries=_templates(node.get("queries", {}), _join(path, "queries"), DEFAULT_QUERIES),
        selector=_template(node["selector"], _join(path, "selector")) if "selector" in node else None,
        # No default on purpose: a URL guessed from the name would probe whatever happens to
        # answer there, so a service without one has no health or business probe.
        health_url=_url(node["health_url"], _join(path, "health_url")) if "health_url" in node else None,
        business_url=_url(node["business_url"], _join(path, "business_url")) if "business_url" in node else None,
    )


def _services(node, path):
    if not isinstance(node, list) or not node:
        raise ConfigError(path, "must list at least one service")
    services = []
    seen = set()
    for i, item in enumerate(node):
        service = _service(item, f"{path}[{i}]")
        if service.name in seen:
            raise ConfigError(f"{path}[{i}].name", f"service {service.name!r} is listed more than once")
        seen.add(service.name)
        services.append(service)
    return tuple(services)


def _backends(node, path, driver):
    node = _mapping(node, path, required=("prometheus", "loki"), optional=("compose",))
    project = compose_file = None
    if node.get("compose") is not None:
        compose = _mapping(node["compose"], _join(path, "compose"), required=("project", "file"))
        project = _text(compose["project"], _join(path, "compose.project"))
        compose_file = _text(compose["file"], _join(path, "compose.file"))
    elif driver == "builtin":
        raise ConfigError(_join(path, "compose"), "is required by the builtin actuator driver")
    return Backends(
        prometheus=_url(node["prometheus"], _join(path, "prometheus")),
        loki=_url(node["loki"], _join(path, "loki")),
        compose_project=project,
        compose_file=compose_file,
    )


def _alerts(node, path):
    node = _mapping(node, path, optional=("service_label", "extra_names"))
    label = _text(node["service_label"], _join(path, "service_label")) if "service_label" in node else DEFAULT_SERVICE_LABEL
    extra = _text_list(node.get("extra_names", []), _join(path, "extra_names"))
    return AlertSettings(service_label=label, allowlist=DEFAULT_ALERT_NAMES | frozenset(extra))


def _actuator(node, path, env):
    if not isinstance(node, dict):
        raise ConfigError(path, "must be a mapping")
    driver = node.get("driver")
    if driver not in DRIVERS:
        raise ConfigError(_join(path, "driver"), f"must be one of {', '.join(DRIVERS)}, not {driver!r}"
                          if driver is not None else "is required")
    secret_key = "token_env" if driver == "builtin" else "secret_env"
    node = _mapping(node, path, required=("driver", "url", secret_key))
    return ActuatorSettings(
        driver=driver,
        url=(_webhook_url if driver == "webhook" else _url)(node["url"], _join(path, "url")),
        secret=_secret(env, node[secret_key], _join(path, secret_key)),
    )


def _policy(node, path):
    node = _mapping(node, path, optional=("execution_policy", "approvers", "approval_ttl_seconds"))
    policy = node.get("execution_policy", DEFAULT_EXECUTION_POLICY)
    if policy not in EXECUTION_POLICIES:
        raise ConfigError(_join(path, "execution_policy"),
                          f"must be one of {', '.join(EXECUTION_POLICIES)}, not {policy!r}")
    ttl = node.get("approval_ttl_seconds", DEFAULT_APPROVAL_TTL_SECONDS)
    return PolicySettings(
        execution_policy=policy,
        approvers=frozenset(_text_list(node.get("approvers", []), _join(path, "approvers"))),
        approval_ttl_seconds=_positive_int(ttl, _join(path, "approval_ttl_seconds")),
    )


def _model(node, path, env):
    node = _mapping(node, path, required=("base_url", "model", "api_key_env"))
    return ModelSettings(
        base_url=_url(node["base_url"], _join(path, "base_url")),
        model=_text(node["model"], _join(path, "model")),
        api_key=_secret(env, node["api_key_env"], _join(path, "api_key_env")),
    )


def _parse(path: Path, env: Mapping[str, str]) -> Settings:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError("", f"cannot read the configuration file ({exc.strerror or type(exc).__name__})") from exc
    try:
        doc = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise ConfigError("", f"is not valid YAML ({str(exc).splitlines()[0]})") from exc
    if not isinstance(doc, dict):
        raise ConfigError("", "must be a mapping of sections at the top level")

    doc = _mapping(
        doc, "",
        required=("backends", "services", "actuator"),
        optional=("alerts", "queries", "selectors", "soak_window_seconds", "policy", "model"),
    )
    actuator = _actuator(doc["actuator"], "actuator", env)
    return Settings(
        backends=_backends(doc["backends"], "backends", actuator.driver),
        services=_services(doc["services"], "services"),
        alerts=_alerts(doc.get("alerts", {}), "alerts"),
        queries={**DEFAULT_QUERIES, **_templates(doc.get("queries", {}), "queries", DEFAULT_QUERIES)},
        selectors={**DEFAULT_SELECTORS, **_templates(doc.get("selectors", {}), "selectors", DEFAULT_SELECTORS)},
        actuator=actuator,
        soak_window_seconds=_positive_int(
            doc.get("soak_window_seconds", DEFAULT_SOAK_WINDOW_SECONDS), "soak_window_seconds"),
        policy=_policy(doc.get("policy", {}), "policy"),
        model=_model(doc["model"], "model", env) if doc.get("model") is not None else None,
    )


def load_settings(path: Path | str, env: Mapping[str, str] = os.environ) -> Settings:
    """Read and check the file, or raise ConfigError naming the field."""
    path = Path(path)
    try:
        return _parse(path, env)
    except ConfigError as exc:
        if exc.source is None:
            raise ConfigError(exc.field, exc.message, path) from exc
        raise


def load_or_exit(env: Mapping[str, str] = os.environ) -> Settings:
    """Load the file named by PHOENIX_CONFIG for a process start, or exit non-zero with the reason."""
    try:
        return load_settings(config_path(env), env)
    except ConfigError as exc:
        print(f"phoenix cannot start: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
