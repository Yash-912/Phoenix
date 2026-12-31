"""Service registry: one service name resolves to every identifier Phoenix needs for it.

Built from the loaded phoenix.yaml settings. The defaults (each identifier equals the
service name) and the overrides are already applied by phoenix.config; this module only
answers "what are the names for this service". A service that is not configured is
invisible: asking for it raises UnknownServiceError and never falls back to a guess.

Nothing uses the registry yet. The old lab constants stay where they are until the
callers are migrated onto it.
"""

from dataclasses import dataclass

from phoenix.config import SERVICE_PLACEHOLDER, Settings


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


class ServiceRegistry:
    def __init__(self, services: tuple[ResolvedService, ...]):
        self._by_name = {s.name: s for s in services}
        self._names = tuple(s.name for s in services)

    @classmethod
    def from_settings(cls, settings: Settings) -> "ServiceRegistry":
        template = settings.selectors["logs"]
        return cls(tuple(
            ResolvedService(
                name=s.name,
                container=s.container,
                compose_service=s.compose_service,
                prometheus_job=s.prometheus_job,
                alert_label_value=s.alert_label_value,
                log_selector=(s.selector or template).replace(SERVICE_PLACEHOLDER, s.name),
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
