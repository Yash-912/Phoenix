"""The observer tools' one seam to phoenix.yaml.

Every read-only tool asks this module which job, container, log selector and query
to use for a service, and which Prometheus and Loki to ask. Nothing else in the tools
reads the configuration, so a name can only come from the registry or from a query
template, never from a constant in a tool.

The process entry points (the watcher) call configure() once with the loaded settings.
Until then nothing is observed: active() raises NotConfiguredError, and each tool turns
that into the same answer it gives for a read that failed (unknown, unavailable or the
error envelope), never into a guess at a name.

In a metric query template, {service} stands for the service's Prometheus job, the
label the default queries select on. In the log selector it is filled by the registry.
"""

from phoenix.config import SERVICE_PLACEHOLDER, Settings
from phoenix.registry import ResolvedService, ServiceRegistry


class NotConfiguredError(RuntimeError):
    """The observer was asked for a service before phoenix.yaml was loaded."""

    def __init__(self):
        super().__init__("observer is not configured: phoenix.yaml has not been loaded")


class ObserverConfig:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.registry = ServiceRegistry.from_settings(settings)
        self._services = {s.name: s for s in settings.services}

    @property
    def prometheus_url(self) -> str:
        return self.settings.backends.prometheus

    @property
    def loki_url(self) -> str:
        return self.settings.backends.loki

    def service(self, name: str) -> ResolvedService:
        """The service's identifiers. Raises UnknownServiceError for one not configured."""
        return self.registry.resolve(name)

    def query(self, kind: str, service_name: str) -> str:
        """The PromQL for `kind` (error_rate, p95_latency, request_rate, up, memory) for one service.

        The service's own override wins, then the global template, then the built-in
        default (the loader has already merged the defaults into the global ones).
        """
        service = self.registry.resolve(service_name)
        template = self._services[service_name].queries.get(kind) or self.settings.queries[kind]
        return template.replace(SERVICE_PLACEHOLDER, service.prometheus_job)

    def config_key(self, service_name: str) -> str | None:
        """The one config key phoenix.yaml lists for the service, or None.

        None when the service lists no key or more than one: a config check or rollback
        has to know which key it is about, and with several it does not, so it refuses
        rather than picks. Raises UnknownServiceError for a service not configured.
        """
        self.registry.resolve(service_name)
        keys = self._services[service_name].config_keys
        return keys[0] if len(keys) == 1 else None

    def config_keys(self, service_name: str) -> tuple[str, ...]:
        """Every config key phoenix.yaml lists for the service. Raises UnknownServiceError for one not configured."""
        self.registry.resolve(service_name)
        return tuple(self._services[service_name].config_keys)

    def log_selector(self, service_name: str) -> str:
        return self.registry.resolve(service_name).log_selector

    def service_for_job(self, job: str) -> str | None:
        """The service whose Prometheus job is `job`, or None when no configured service has it."""
        return next((s.name for s in self._services.values() if s.prometheus_job == job), None)

    def service_for_container(self, container: str) -> str | None:
        return next((s.name for s in self._services.values() if s.container == container), None)


_active: ObserverConfig | None = None


def configure(settings: Settings) -> ObserverConfig:
    global _active
    _active = ObserverConfig(settings)
    return _active


def active() -> ObserverConfig:
    if _active is None:
        raise NotConfiguredError()
    return _active
