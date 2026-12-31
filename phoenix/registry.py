"""Service registry: one service name resolves to every identifier Phoenix needs for it.

Built from the loaded phoenix.yaml settings. The defaults (each identifier equals the
service name) and the overrides are already applied by phoenix.config; this module only
answers "what are the names for this service". A service that is not configured is
invisible: asking for it raises UnknownServiceError and never falls back to a guess.

Nothing uses the registry yet. The old lab constants stay where they are until the
callers are migrated onto it.
"""

from dataclasses import dataclass

from phoenix.config import DEFAULT_SELECTORS, SERVICE_PLACEHOLDER, Settings


class UnknownServiceError(LookupError):
    """The service is not listed in phoenix.yaml."""

    def __init__(self, name, known: tuple[str, ...]):
        self.name = name
        self.known = known
        listed = ", ".join(known) if known else "none"
        super().__init__(f"unknown service {name!r}; configured services: {listed}")


@dataclass(frozen=True)
class ResolvedService:
    name: str
    container: str
    compose_service: str
    prometheus_job: str
    alert_label_value: str
    log_selector: str  # the Loki selector with the service name filled in
    health_url: str | None = None  # None when phoenix.yaml names none: nothing is guessed
    business_url: str | None = None


class ServiceRegistry:
    def __init__(self, services: tuple[ResolvedService, ...]):
        self._by_name = {s.name: s for s in services}
        self._names = tuple(s.name for s in services)

    @classmethod
    def from_settings(cls, settings: Settings) -> "ServiceRegistry":
        template = settings.selectors["logs"]

        def log_selector(s) -> str:
            # The built-in default selects by container name, so it is filled with the
            # container. A template the user wrote (per service or global) is filled
            # with the service name, which is what {service} means everywhere in config.
            if s.selector is None and template == DEFAULT_SELECTORS["logs"]:
                return template.replace(SERVICE_PLACEHOLDER, s.container)
            return (s.selector or template).replace(SERVICE_PLACEHOLDER, s.name)

        return cls(tuple(
            ResolvedService(
                name=s.name,
                container=s.container,
                compose_service=s.compose_service,
                prometheus_job=s.prometheus_job,
                alert_label_value=s.alert_label_value,
                log_selector=log_selector(s),
                health_url=s.health_url,
                business_url=s.business_url,
            )
            for s in settings.services
        ))

    def names(self) -> tuple[str, ...]:
        return self._names

    def resolve(self, name: str) -> ResolvedService:
        try:
            return self._by_name[name]
        except (KeyError, TypeError):
            raise UnknownServiceError(name, self._names) from None
