"""Tier 3 patch, test and pull request on the service's own clone, start to finish.

The repository is a throwaway clone that is not Phoenix's (the sample_repo fixture), the patch is
applied in a real worktree with real git, and everything that would leave the machine or run the
user's commands is a fake: the virtual-environment and test runner, the push, and `gh`. Phoenix's
own checkout is never named.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from langgraph.graph import END

os.environ.setdefault("LLM_BASE_URL", "http://localhost:1/v1")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("LLM_MODEL", "test-model")

import phoenix.check_config as check_config
import phoenix.graph.tier3_nodes as tier3_nodes
import phoenix.tools.github_tool as github_tool
import phoenix.tools.repo_tool as repo_tool
import phoenix.tools.test_runner_tool as test_runner_tool
import phoenix.tools.worktree_tool as worktree_tool
from phoenix.graph.llm_client import PatchDecision
from phoenix.graph.schemas import Hypothesis, PatchProposal
from phoenix.graph.state import AgentState

pytestmark = pytest.mark.usefixtures("sample_repo")

SERVICE = "payment-service"
APP = "services/payment-service/app.py"
REAL_RUN = subprocess.run


def _git(repo, *args):
    return REAL_RUN(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout


def _state(**overrides) -> AgentState:
    fields = {
        "incident_id": 3,
        "service_name": SERVICE,
        "hypotheses": [{"hypothesis": Hypothesis(description="charge is slow", category="slow_query"), "score": 0.8, "score_breakdown": {}}],
        "tier3_defect": {"defect_found": True, "file_path": APP, "function_name": "_find_charge_slow",
                         "description": "full scan", "fix_approach": "use the indexed lookup"},
    }
    fields.update(overrides)
    return AgentState(**fields)


class World:
    """Every fake the chain needs, and a record of what each was asked to do."""

    def __init__(self, monkeypatch, sample_repo, tests_exit=0, install_exit=0):
        self.repo = sample_repo
        self.runner_calls, self.pushes, self.gh_calls, self.audit = [], [], [], []
        self.tests_exit, self.install_exit = tests_exit, install_exit
        real_git = worktree_tool._run_git

        def fake_runner(argv, *, cwd, env, timeout):
            self.runner_calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env)})
            name = Path(argv[0]).stem.lower()
            code = self.install_exit if name == "pip" else self.tests_exit if name == "pytest" else 0
            return subprocess.CompletedProcess(argv, code, stdout="", stderr="")

        def guarded_git(args, cwd):
            if args[:1] == ["push"]:
                self.pushes.append((list(args), Path(cwd)))
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return real_git(args, cwd)

        def fake_gh(scope, argv):
            self.gh_calls.append((scope.root, list(argv)))
            out = "[]" if argv[:3] == ["gh", "pr", "list"] else "https://github.com/alice/notes-app/pull/11\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        monkeypatch.setattr(test_runner_tool, "_run", fake_runner)
        monkeypatch.setattr(worktree_tool, "_run_git", guarded_git)
        monkeypatch.setattr(github_tool, "_gh", fake_gh)
        monkeypatch.setattr(tier3_nodes, "record_audit", lambda incident, node, event, detail, text: self.audit.append((event, detail)))

    def created(self):
        return [argv for _root, argv in self.gh_calls if argv[:3] == ["gh", "pr", "create"]]


def _fixed_source(sample_repo):
    current = (sample_repo / APP).read_text(encoding="utf-8")
    fixed = current.replace(
        'cur.execute("SELECT order_id, amount, status FROM charges")',
        'cur.execute("SELECT amount, status FROM charges WHERE order_id = %s", (order_id,))',
    )
    assert fixed != current
    return fixed


def _patch(monkeypatch, sample_repo):
    fixed = _fixed_source(sample_repo)
    monkeypatch.setattr(
        tier3_nodes, "decide_patch",
        lambda *a: PatchDecision(PatchProposal(new_content=fixed, rationale="use the index", target_function="_find_charge_slow"), 1),
    )
    command = tier3_nodes.patch_generator_node(_state())
    assert command.goto == "patch_validator", command.update
    return command.update


def _validate(update):
    return tier3_nodes.patch_validator_node(_state(**{k: v for k, v in update.items() if k in ("patch_candidate", "tokens_spent")}))


def _leftovers(repo):
    worktrees = [line for line in _git(repo, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]
    branches = _git(repo, "branch", "--list", "phoenix/*").split()
    parent = worktree_tool.WORKTREE_PARENT
    return worktrees, branches, (list(parent.iterdir()) if parent.exists() else [])


# ---- the whole chain, with everything outside the machine faked ------------------------------


def test_a_patch_is_tested_in_a_worktree_and_opened_as_a_pull_request_against_the_clone(monkeypatch, sample_repo):
    monkeypatch.setenv("GH_TOKEN", "users-own-token")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db/x")
    monkeypatch.setenv("PHOENIX_ACTUATOR_TOKEN", "actuator-secret")
    world = World(monkeypatch, sample_repo)
    before = {"status": _git(sample_repo, "status", "--porcelain"), "head": _git(sample_repo, "rev-parse", "HEAD"),
              "app": (sample_repo / APP).read_bytes()}

    generated = _patch(monkeypatch, sample_repo)
    validated = _validate(generated)
    assert validated.goto == "pr_opener", validated.update
    update = validated.update
    branch = update["worktree_branch"]
    assert branch.startswith("phoenix/tier3-incident-3-payment-service-")

    # the patch was written only in a worktree outside the clone, and pushed from there to origin
    assert Path(update["worktree_path"]).parent == worktree_tool.WORKTREE_PARENT
    assert world.pushes == [(["push", "-u", "origin", f"HEAD:refs/heads/{branch}"], Path(update["worktree_path"]).resolve())]
    assert (Path(update["worktree_path"]) / APP).read_text(encoding="utf-8") == _fixed_source(sample_repo)
    assert (sample_repo / APP).read_bytes() == before["app"]

    # the user's commands ran in the worktree, in a new environment, with nothing secret
    venv, install, test, lint = world.runner_calls
    assert venv["argv"][1:3] == ["-m", "venv"]
    assert lint["argv"][1:3] == ["-m", "pyflakes"]  # no lint command of its own: the static check
    assert [c["cwd"] for c in (install, test, lint)] == [Path(update["worktree_path"]).resolve()] * 3
    for call in world.runner_calls:
        assert not {"GH_TOKEN", "DATABASE_URL", "PHOENIX_ACTUATOR_TOKEN", "LLM_API_KEY"} & set(call["env"])

    opened = tier3_nodes.pr_opener_node(_state(**{k: update[k] for k in ("patch_validation", "worktree_path", "worktree_branch")},
                                               patch_candidate=generated["patch_candidate"]))
    assert opened.update["status"] == "pr_opened"
    (create,) = world.created()
    assert create[create.index("--head") + 1] == branch
    assert create[create.index("--base") + 1] == "main"
    assert {root for root, _ in world.gh_calls} == {sample_repo}

    # nothing of the run is left behind, and the clone is exactly as the user left it
    assert _git(sample_repo, "status", "--porcelain") == before["status"]
    assert _git(sample_repo, "rev-parse", "HEAD") == before["head"]
    worktrees, branches, folders = _leftovers(sample_repo)
    assert len(worktrees) == 1 and branches == [] and folders == []


def test_failing_tests_mean_no_push_and_no_pull_request(monkeypatch, sample_repo):
    world = World(monkeypatch, sample_repo, tests_exit=1)

    command = _validate(_patch(monkeypatch, sample_repo))

    assert command.goto == END
    assert command.update["tier3_status"] == "validation_failed"
    assert command.update["patch_validation"]["tests_passed"] is False
    assert world.pushes == []
    assert world.gh_calls == []
    assert _leftovers(sample_repo)[1:] == ([], [])


def test_a_failing_install_means_no_push_and_no_pull_request(monkeypatch, sample_repo):
    world = World(monkeypatch, sample_repo, install_exit=1)

    command = _validate(_patch(monkeypatch, sample_repo))

    assert command.goto == END
    assert command.update["tier3_status"] == "validation_failed"
    assert world.pushes == [] and world.gh_calls == []
    assert not any(Path(c["argv"][0]).stem.lower() == "pytest" for c in world.runner_calls)  # the tests never ran


def test_the_pr_step_refuses_a_run_whose_tests_did_not_pass_even_if_asked_directly(monkeypatch, sample_repo):
    world = World(monkeypatch, sample_repo, tests_exit=1)
    failed = _validate(_patch(monkeypatch, sample_repo)).update

    command = tier3_nodes.pr_opener_node(_state(patch_validation=failed["patch_validation"], worktree_branch="phoenix/tier3-x",
                                                worktree_path="/nowhere"))

    assert command.update["tier3_status"] == "pr_failed"
    assert world.created() == []


def test_a_patch_is_checked_against_the_base_branch_not_the_branch_the_user_is_on(monkeypatch, sample_repo):
    world = World(monkeypatch, sample_repo)
    on_main = (sample_repo / APP).read_text(encoding="utf-8")
    _git(sample_repo, "checkout", "-q", "-b", "wip")
    (sample_repo / APP).write_text(on_main.replace("SLOW_QUERY = False", "SLOW_QUERY = False  # wip"), encoding="utf-8", newline="\n")
    _git(sample_repo, "commit", "-q", "-am", "wip")

    fixed_on_main = on_main.replace(
        'cur.execute("SELECT order_id, amount, status FROM charges")',
        'cur.execute("SELECT amount, status FROM charges WHERE order_id = %s", (order_id,))',
    )
    monkeypatch.setattr(
        tier3_nodes, "decide_patch",
        lambda *a: PatchDecision(PatchProposal(new_content=fixed_on_main, rationale="r", target_function="_find_charge_slow"), 1),
    )
    generated = tier3_nodes.patch_generator_node(_state())

    assert generated.goto == "patch_validator"
    assert "wip" not in generated.update["patch_candidate"]["diff"]
    validated = _validate(generated.update)
    assert validated.goto == "pr_opener"
    assert "wip" not in validated.update["patch_validation"]["final_diff"]
    assert world.pushes


# ---- a service with no usable repo block has nothing to patch ------------------------------


def test_a_service_without_a_repo_block_is_stopped_at_every_write_step(monkeypatch, sample_repo, write_phoenix_config):
    write_phoenix_config({SERVICE: None})
    world = World(monkeypatch, sample_repo)
    monkeypatch.setattr(worktree_tool, "create_worktree", lambda *a: (_ for _ in ()).throw(AssertionError("made a worktree")))
    monkeypatch.setattr(tier3_nodes, "decide_patch", lambda *a: (_ for _ in ()).throw(AssertionError("asked the model")))

    generator = tier3_nodes.patch_generator_node(_state())
    validator = tier3_nodes.patch_validator_node(_state(patch_candidate={"file_path": APP, "new_content": "x = 1\n", "target_function": "f"}))
    opener = tier3_nodes.pr_opener_node(_state(
        patch_validation={"scope_ok": True, "applied": True, "tests_passed": True, "lint_passed": True, "diff_valid": True},
        worktree_branch="phoenix/tier3-x", worktree_path="/nowhere",
    ))

    for command in (generator, validator, opener):
        assert command.goto == END
        assert command.update["tier3_status"] == "no_repository"
    assert world.runner_calls == [] and world.pushes == [] and world.gh_calls == []


# ---- a language other than Python is refused at startup ------------------------------------


@pytest.mark.parametrize("language", ["node", "go", "java"])
def test_a_repo_block_in_another_language_stops_the_startup_check(tmp_path, capsys, language):
    doc = {
        "backends": {"prometheus": "http://prometheus:9090", "loki": "http://loki:3100",
                     "compose": {"project": "shop", "file": "/compose/docker-compose.yml"}},
        "services": [{"name": "web", "repo": {"path": str(tmp_path), "source_dir": ".", "language": language,
                                              "install_command": "npm ci", "test_command": "npm test"}}],
        "actuator": {"driver": "builtin", "url": "http://actuator:8080", "token_env": "PHOENIX_ACTUATOR_TOKEN"},
    }
    path = tmp_path / "phoenix.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")

    code = check_config.main(["--config", str(path)], {"PHOENIX_ACTUATOR_TOKEN": "t"})

    assert code == 2
    assert "services[0].repo.language" in capsys.readouterr().err
