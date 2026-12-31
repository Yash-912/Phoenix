"""Decide what an incoming alert is: an incident to open, or an alert to ignore.

An alert opens an incident only when its service label names a service listed in
phoenix.yaml and its alert name is on the allowlist. Anything else, including an alert
with no service label, is ignored with a reason. The default is ignore: a case this
function does not recognise can only end up ignored, never opened.
"""

from dataclasses import dataclass

from phoenix.config import Settings

MAX_SHOWN = 80  # label values come from the network; cap how much of one goes into a reason


@dataclass(frozen=True)
class Decision:
    accept: bool
    service_name: str | None  # the listed service's name when accepted, else the label as received
    alertname: str | None
    reason: str = ""


def _shown(value: str) -> str:
    return value if len(value) <= MAX_SHOWN else value[:MAX_SHOWN] + "..."


def classify(labels: dict[str, str], settings: Settings) -> Decision:
    label_key = settings.alerts.service_label
    service_label = labels.get(label_key)
    alertname = labels.get("alertname")

    if not isinstance(service_label, str) or not service_label.strip():
        return Decision(False, None, alertname, f"no '{_shown(label_key)}' label on the alert")
    if not isinstance(alertname, str) or not alertname.strip():
        return Decision(False, service_label, None, "no 'alertname' label on the alert")

    service = next((s for s in settings.services if s.alert_label_value == service_label), None)
    if service is None:
        return Decision(False, service_label, alertname,
                        f"service '{_shown(service_label)}' is not listed in phoenix.yaml")
    if alertname not in settings.alerts.allowlist:
        return Decision(False, service_label, alertname,
                        f"alert name '{_shown(alertname)}' is not on the allowlist")
    return Decision(True, service.name, alertname)
