"""A query that returns no data is no evidence: it is not a usable read.

An empty Prometheus vector or an empty set of Loki streams says nothing about the
service (the job or selector may match nothing at all), so it must neither support a
hypothesis nor count as "we looked and found nothing", which is what lets the contradiction
penalty fire and what would make a silent service read as a healthy one.
"""

from phoenix.graph import scoring
from phoenix.graph.schemas import Hypothesis

EMPTY_PROM = {"status": "success", "data": {"resultType": "vector", "result": []}}
EMPTY_LOKI = {"status": "success", "data": {"resultType": "streams", "result": []}}


def _ev(source, raw):
    return {"iteration": 1, "source": source, "collected_at": "2026-01-01T00:00:00+00:00",
            "summary": f"{source}({{}})", "raw_data": raw}


def test_an_empty_prometheus_result_is_no_data():
    assert scoring._is_no_data(EMPTY_PROM) is True


def test_an_empty_loki_result_is_no_data():
    assert scoring._is_no_data(EMPTY_LOKI) is True


def test_a_result_with_samples_is_data():
    assert scoring._is_no_data({"status": "success", "data": {"result": [{"metric": {}, "value": [1, "1"]}]}}) is False


def test_a_failed_read_is_a_failure_not_no_data():
    assert scoring._is_no_data({"status": "error", "error": "boom"}) is False


def test_an_empty_read_carrying_a_measured_block_is_not_no_data():
    raw = {**EMPTY_PROM, "latency_measure": {"verdict": "within_threshold", "sustained_slow": False}}

    assert scoring._is_no_data(raw) is False


def test_two_empty_reads_do_not_make_the_service_look_thoroughly_checked():
    evidence = [_ev("query_prometheus", EMPTY_PROM), _ev("query_loki", EMPTY_LOKI)]

    score, breakdown = scoring.score_hypothesis(evidence, Hypothesis(description="crash", category="crash"))

    assert breakdown["contradiction_penalty"] == 0.0
    assert breakdown["sources_supporting"] == 0
    assert score == 0.0
