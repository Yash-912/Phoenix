"""Tier 3 starts only for a service that has a repo block, and investigates that service's clone.

A service with no repo block (or one that is not listed, or whose clone is unusable) has nothing
for Tier 3 to read, so the run escalates with a named reason instead of looking anywhere else.
The investigation here runs against a temporary repository that is not Phoenix's.
"""

import os

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

import subprocess

import pytest
from langgraph.graph import END

import phoenix.graph.tier3_nodes as tier3_nodes
from phoenix.graph.llm_client import DefectDecision, ToolCallDecision
from phoenix.graph.schemas import CodeDefect, Hypothesis
from phoenix.graph.state import AgentState


def _state(service="notes", **overrides) -> AgentState:
    fields = {
        "incident_id": 7,
        "service_name": service,
        "hypotheses": [
            {"hypothesis": Hypothesis(description="notes are slow", category="slow_query"), "score": 0.8, "score_breakdown": {}}
        ],
    }
    fields.update(overrides)
    return AgentState(**fields)


@pytest.fixture
def clone(tmp_path):
    repo = (tmp_path / "notes-clone").resolve()
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "main.py").write_text("def save_note(text):\n    return needle_store(text)\n", encoding="utf-8")
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "start the notes app"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
             "-C", str(repo), *args],
            check=True, capture_output=True,
        )
    return repo


@pytest.fixture
def audit(monkeypatch):
    rows = []
    monkeypatch.setattr(tier3_nodes, "record_audit", lambda incident, node, event, detail, text: rows.append((event, detail, text)))
    return rows


def _no_llm(monkeypatch):
    def fail(*a, **k):
        raise AssertionError("the model must not be asked about a service Tier 3 cannot read")

    monkeypatch.setattr(tier3_nodes, "decide_code_investigation_calls", fail)
    monkeypatch.setattr(tier3_nodes, "decide_defect", fail)


def test_a_service_with_no_repo_block_escalates_without_asking_the_model(clone, write_phoenix_config, monkeypatch, audit):
    write_phoenix_config({"notes": {"path": str(clone), "source_dir": "app"}, "billing": None})
    _no_llm(monkeypatch)

    command = tier3_nodes.code_investigator_node(_state("billing"))

    assert command.goto == END
    assert command.update["status"] == "escalated"
    assert command.update["tier3_status"] == "no_repository"
    assert "billing" in command.update["escalation_reason"]
    assert "repo" in command.update["escalation_reason"]
    assert [row[0] for row in audit] == ["tier3_not_eligible"]


def test_a_service_that_is_not_listed_escalates(clone, write_phoenix_config, monkeypatch, audit):
    write_phoenix_config({"notes": {"path": str(clone), "source_dir": "app"}})
    _no_llm(monkeypatch)

    command = tier3_nodes.code_investigator_node(_state("unlisted"))

    assert command.goto == END
    assert command.update["status"] == "escalated"


def test_a_service_whose_clone_is_missing_escalates(tmp_path, write_phoenix_config, monkeypatch, audit):
    write_phoenix_config({"notes": {"path": str(tmp_path / "gone"), "source_dir": "app"}})
    _no_llm(monkeypatch)

    command = tier3_nodes.code_investigator_node(_state("notes"))

    assert command.goto == END
    assert command.update["status"] == "escalated"


def test_the_investigation_reads_the_services_own_clone(clone, write_phoenix_config, monkeypatch, audit):
    write_phoenix_config({"notes": {"path": str(clone), "source_dir": "app"}})
    seen_contexts = []
    calls = iter([
        ToolCallDecision([
            {"name": "search_repository", "arguments": {"query": "needle"}},
            {"name": "read_file", "arguments": {"path": "app/main.py"}},
            {"name": "get_git_commits", "arguments": {}},
            {"name": "read_file", "arguments": {"path": "phoenix/tools/repo_tool.py"}},
        ], 1),
        ToolCallDecision([], 1),
    ])

    def decide(service, hypothesis, evidence, context):
        seen_contexts.append(context)
        return next(calls)

    monkeypatch.setattr(tier3_nodes, "decide_code_investigation_calls", decide)
    monkeypatch.setattr(tier3_nodes, "decide_defect", lambda *a: DefectDecision(
        CodeDefect(defect_found=False, description="n/a", fix_approach="n/a", confidence_rationale="n/a"), 0))

    command = tier3_nodes.code_investigator_node(_state("notes"))

    evidence = [item["raw_data"] for item in command.update["tier3_evidence"]]
    assert [m["file"] for m in evidence[0]["matches"]] == ["app/main.py"]
    assert "def save_note" in evidence[1]["content"]
    assert [c["subject"] for c in evidence[2]["commits"]] == ["start the notes app"]
    assert evidence[3]["status"] == "error"
    assert seen_contexts[0]["service_dir"] == "app"
    assert seen_contexts[0]["service_files"] == ["app/main.py"]
