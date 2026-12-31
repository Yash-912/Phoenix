"""Replay maps the job a stored query read back to the service that owns it.

latency_fn takes a service. The job in a query is the service's Prometheus job, which is
only the same text when nobody overrode it, so the job is looked up, never passed on.
"""

from datetime import datetime, timedelta, timezone

import pytest

from phoenix.graph import replay
from phoenix.tools.observer_fakes import observe

ONSET = datetime(2026, 10, 5, 19, 9, 25, tzinfo=timezone.utc)
SLOW = {"verdict": "elevated_ongoing", "sustained_slow": True}
HYPOTHESES = [{"description": "slow", "score": 0.75, "created_at": ONSET + timedelta(minutes=2),
               "score_breakdown": {"category": "slow_query"}}]


@pytest.fixture(autouse=True)
def _observed(monkeypatch, tmp_path):
    observe(monkeypatch, tmp_path, [{"name": "billing", "prometheus_job": "billing-prod"}])


def _read(job, **extra):
    promql = 'http_request_duration_seconds_bucket{job="%s"}' % job
    return {"source": "query_prometheus", "summary": "query_prometheus({'promql': '%s'})" % promql,
            "raw_data": {"status": "success", "data": {"result": []}, **extra}, "iteration": 1,
            "collected_at": ONSET + timedelta(minutes=1)}


def _rescore(evidence, asked):
    incident = {"id": 1, "service_name": "billing", "alertname": "HighLatency", "first_seen_at": ONSET}
    return replay.rescore_incident(
        incident, evidence, HYPOTHESES, [],
        latency_fn=lambda *args: asked.append(args) or SLOW,
        symptom_fn=lambda category, service, at: {"state": "unknown"},
    )


def test_the_latency_of_a_job_is_measured_for_the_service_that_owns_it():
    asked = []

    _rescore([_read("billing-prod")], asked)

    assert [service for service, _, _ in asked] == ["billing"]


def test_a_job_no_configured_service_owns_is_not_measured_and_its_stored_measure_is_dropped():
    asked = []

    result = _rescore([_read("stranger", latency_measure=SLOW)], asked)

    assert asked == []
    assert result["hypotheses"][0]["breakdown"]["has_prometheus_signal"] == 0
