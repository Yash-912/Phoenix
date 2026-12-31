"""Unit tests for repo_tool's safety boundary: everything stays under
REPO_ROOT, nothing escapes via traversal or an absolute path."""

import phoenix.tools.repo_tool as repo_tool
import pytest


@pytest.fixture
def scope(sample_repo):
    """The sample clone with the payment service as the source folder."""
    return repo_tool.RepoScope(sample_repo, "services/payment-service")


def test_read_file_rejects_path_traversal_out_of_the_repo(scope):
    result = repo_tool.read_file(scope, "../../../../etc/passwd")

    assert result["status"] == "error"
    assert "outside" in result["error"]


def test_read_file_rejects_an_absolute_path(scope):
    result = repo_tool.read_file(scope, "/etc/passwd")

    assert result["status"] == "error"


def test_read_file_rejects_a_nonexistent_file(scope):
    result = repo_tool.read_file(scope, "services/payment-service/this_file_does_not_exist.py")

    assert result["status"] == "error"
    assert "does not exist" in result["error"]


def test_read_file_reads_a_real_file_in_the_repo(scope):
    result = repo_tool.read_file(scope, "services/payment-service/app.py")

    assert result["status"] == "ok"
    assert "def _find_charge_slow" in result["content"]
    assert result["path"] == "services/payment-service/app.py"


def test_read_file_honors_a_line_range(scope):
    result = repo_tool.read_file(scope, "services/payment-service/app.py", start_line=1, end_line=3)

    assert result["status"] == "ok"
    assert result["start_line"] == 1
    assert result["end_line"] == 3
    assert len(result["content"].splitlines()) == 3


def test_search_repository_rejects_a_path_outside_the_repo(scope):
    result = repo_tool.search_repository(scope, "def", path="../outside")

    assert result["status"] == "error"
    assert "outside" in result["error"]


def test_search_repository_rejects_an_empty_query(scope):
    result = repo_tool.search_repository(scope, "   ")

    assert result["status"] == "error"


def test_search_repository_finds_a_real_known_string(scope):
    result = repo_tool.search_repository(scope, "_find_charge_slow", path="services/payment-service")

    assert result["status"] == "ok"
    files = {m["file"] for m in result["matches"]}
    assert "services/payment-service/app.py" in files


def test_search_repository_never_returns_a_match_outside_the_scoped_path(scope):
    result = repo_tool.search_repository(scope, "import", path="services/worker-service")

    assert result["status"] == "ok"
    assert all(m["file"].startswith("services/worker-service/") for m in result["matches"])


# --- where a service's code lives ---------------------------------------------------------


def test_a_source_folder_that_exists_makes_a_scope(sample_repo):
    scope = repo_tool.RepoScope(sample_repo, "services/payment-service")

    assert scope.root == sample_repo
    assert scope.source_dir == "services/payment-service"


def test_a_source_folder_that_does_not_exist_is_not_a_scope(sample_repo):
    with pytest.raises(ValueError):
        repo_tool.RepoScope(sample_repo, "services/no-such-service")


def test_a_source_folder_that_could_escape_the_clone_is_never_a_scope(sample_repo, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    for folder in ("", "..", "../elsewhere", "services/payment-service/../../..", "/etc", str(outside), "a b/../.."):
        with pytest.raises(ValueError):
            repo_tool.RepoScope(sample_repo, folder)


def test_a_clone_that_does_not_exist_is_not_a_scope(tmp_path):
    with pytest.raises(ValueError):
        repo_tool.RepoScope(tmp_path / "missing", ".")


def test_the_context_names_the_service_directory_and_lists_its_source_files(scope):
    ctx = repo_tool.repo_context(scope)

    assert ctx["service_dir"] == "services/payment-service"
    assert "services/payment-service/app.py" in ctx["service_files"]
    assert not any("__pycache__" in f for f in ctx["service_files"])


def test_the_context_lists_only_the_source_folders_files(scope):
    ctx = repo_tool.repo_context(scope)

    assert all(f.startswith("services/payment-service/") for f in ctx["service_files"])


def test_the_context_shows_the_top_level_layout_without_excluded_or_hidden_entries(scope):
    top = repo_tool.repo_context(scope)["top_level"]

    assert "services/" in top and "phoenix/" in top
    assert "agentic/" not in top and ".git/" not in top and "__pycache__/" not in top


def test_a_long_file_list_is_capped_and_says_so(scope, monkeypatch):
    monkeypatch.setattr(repo_tool, "MAX_LAYOUT_FILES", 1)

    ctx = repo_tool.repo_context(scope)

    assert len(ctx["service_files"]) == 1
    assert ctx["service_files_truncated"] is True


# --- a wrong path says what the right one probably is -------------------------------------


def test_a_path_with_underscores_for_hyphens_is_pointed_at_the_real_directory(scope):
    result = repo_tool.search_repository(scope, "slow", path="payment_service")

    assert result["status"] == "error"
    assert "does not exist" in result["error"]
    assert "services/payment-service" in result["error"]


def test_a_shortened_service_name_is_pointed_at_the_real_directory(scope):
    result = repo_tool.search_repository(scope, "leak", path="worker")

    assert result["status"] == "error"
    assert "services/worker-service" in result["error"]


def test_a_misspelled_directory_inside_a_real_one_keeps_the_rest_of_the_path(scope):
    result = repo_tool.read_file(scope, "services/payment_service/app.py")

    assert result["status"] == "error"
    assert "services/payment-service/app.py" in result["error"]


def test_a_path_with_no_plausible_match_gets_no_suggestion(scope):
    result = repo_tool.read_file(scope, "zzzzqqqq/nothing.py")

    assert result["status"] == "error"
    assert "does not exist" in result["error"]
    assert "did you mean" not in result["error"].lower()


def test_a_suggestion_is_always_a_path_that_exists(scope):
    for guess in ("payment_service", "worker", "payment", "services/payment_service/app.py"):
        for suggested in repo_tool.suggest_paths(scope, guess):
            assert (scope.root / suggested).exists(), (guess, suggested)


# ---- secrets are not readable or searchable --------------------------------------------

import pytest

SECRET_PATHS = [
    ".env",
    ".env.local",
    ".env.production",
    ".git/config",
    ".git/HEAD",
    "keys/server.pem",
    "keys/server.key",
    "id_rsa",
    "home/.ssh/id_rsa.pub",
    "id_rsa_backup",
    "ID_RSA",
    ".ENV",
]


@pytest.fixture
def fake_repo(tmp_path):
    for rel in SECRET_PATHS:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("SUPERSECRET_TOKEN=abc123\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("# SUPERSECRET_TOKEN is read from the environment\n", encoding="utf-8")
    return repo_tool.RepoScope(tmp_path.resolve(), ".")


@pytest.mark.parametrize("rel", SECRET_PATHS)
def test_read_file_refuses_secret_files(fake_repo, rel):
    result = repo_tool.read_file(fake_repo, rel)

    assert result["status"] == "error"
    assert "SUPERSECRET" not in str(result)


def test_read_file_refuses_a_secret_reached_through_dot_segments(fake_repo):
    result = repo_tool.read_file(fake_repo, "app/../.env")

    assert result["status"] == "error"
    assert "SUPERSECRET" not in str(result)


def test_read_file_still_reads_ordinary_files(fake_repo):
    result = repo_tool.read_file(fake_repo, "app.py")

    assert result["status"] == "ok"
    assert "SUPERSECRET_TOKEN" in result["content"]


def test_search_never_returns_a_match_from_a_secret_file(fake_repo):
    result = repo_tool.search_repository(fake_repo, "SUPERSECRET_TOKEN")

    assert result["status"] == "ok"
    assert [m["file"] for m in result["matches"]] == ["app.py"]


@pytest.mark.parametrize("rel", [".env", ".git/config", "keys/server.pem"])
def test_search_pointed_straight_at_a_secret_file_returns_nothing(fake_repo, rel):
    result = repo_tool.search_repository(fake_repo, "SUPERSECRET_TOKEN", path=rel)

    assert "SUPERSECRET" not in str(result.get("matches", ""))
    assert not result.get("matches")


def test_a_symlink_to_a_secret_is_not_a_way_around_the_rule(fake_repo):
    link = fake_repo.root / "innocent.txt"
    try:
        link.symlink_to(fake_repo.root / ".env")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    assert repo_tool.read_file(fake_repo, "innocent.txt")["status"] == "error"
    assert [m["file"] for m in repo_tool.search_repository(fake_repo, "SUPERSECRET_TOKEN")["matches"]] == ["app.py"]
