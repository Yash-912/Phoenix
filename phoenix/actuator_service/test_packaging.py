"""How the actuator is packaged: no shell, no published port, an internal network, read-only.

Read as text and YAML only; nothing is built or started. The image is the one place a
shell would widen what a bug can do, so the last stage must be a shell-less base with no
RUN step and an exec-form entrypoint.
"""

import re
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DOCKERFILE = HERE / "Dockerfile"
SNIPPET = HERE / "compose.snippet.yml"
REQUIREMENTS = HERE / "requirements.txt"


def _stages() -> list[list[str]]:
    stages: list[list[str]] = []
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.upper().startswith("FROM "):
            stages.append([])
        stages[-1].append(line)
    return stages


def _service() -> dict:
    return yaml.safe_load(SNIPPET.read_text(encoding="utf-8"))["services"]["actuator"]


def test_the_final_image_is_a_shell_less_base_with_no_run_step():
    final = _stages()[-1]

    assert final[0].split()[1].startswith("gcr.io/distroless/")
    assert not [line for line in final if line.upper().startswith("RUN ")]


def test_the_entrypoint_is_exec_form_so_nothing_starts_a_shell():
    final = _stages()[-1]
    entry = [line for line in final if line.upper().startswith(("ENTRYPOINT", "CMD"))]

    assert entry and all(line.split(None, 1)[1].lstrip().startswith("[") for line in entry)
    assert not any("sh" == part.strip('",') for line in entry for part in line.split())


def test_the_image_runs_as_a_non_root_user_and_exposes_no_published_port():
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert "nonroot" in _stages()[-1][0] or re.search(r"^USER (?!root|0)\S+", text, re.MULTILINE)
    assert not re.search(r"^USER (root|0)\b", text, re.MULTILINE)


def test_the_image_carries_the_docker_cli_and_compose_plugin_from_the_official_image():
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert re.search(r"^FROM docker:\S+ AS ", text, re.MULTILINE)
    assert "docker-compose" in text and "cli-plugins" in text


def test_the_dockerfile_copies_only_the_service_and_the_package_marker():
    copies = [line for line in DOCKERFILE.read_text(encoding="utf-8").splitlines() if line.startswith("COPY ")
              and "--from" not in line]

    assert all("phoenix/actuator_service" in c or "phoenix/__init__.py" in c for c in copies)
    assert not any("phoenix/graph" in c or "phoenix/tools" in c or ".env" in c for c in copies)


def test_the_service_has_no_published_port_and_sits_only_on_an_internal_network():
    service = _service()
    document = yaml.safe_load(SNIPPET.read_text(encoding="utf-8"))

    assert "ports" not in service
    assert service["networks"] == ["actuator-internal"]
    assert document["networks"]["actuator-internal"]["internal"] is True
    assert service.get("network_mode") is None


def test_the_service_is_read_only_unprivileged_and_mounts_the_users_files_read_only():
    service = _service()
    volumes = service["volumes"]

    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert "privileged" not in service and service.get("user") not in ("root", "0", "0:0")
    assert any(v.endswith(":/etc/phoenix/phoenix.yaml:ro") for v in volumes)
    assert any(v.endswith(":/compose:ro") for v in volumes)
    assert any(v.startswith("actuator-overrides:") and not v.endswith(":ro") for v in volumes)


def test_the_secret_comes_from_the_environment_and_is_not_written_in_the_file():
    text = SNIPPET.read_text(encoding="utf-8")
    env = _service()["environment"]

    assert env["PHOENIX_ACTUATOR_TOKEN"] == "${PHOENIX_ACTUATOR_TOKEN:-}"
    assert re.search(r"PHOENIX_ACTUATOR_TOKEN: \$\{PHOENIX_ACTUATOR_TOKEN:-\}", text)


def test_the_entry_point_is_the_factory_in_the_service_package():
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert "phoenix.actuator_service.app:create_app_from_env" in text and "--factory" in text


def test_the_requirements_reuse_the_pins_the_api_already_has():
    def pins(path):
        return {line.split("==")[0].split("[")[0]: line.split("==")[1]
                for line in path.read_text(encoding="utf-8").split("\n") if "==" in line}

    mine, api = pins(REQUIREMENTS), pins(ROOT / "phoenix" / "api" / "requirements.txt")

    assert {"fastapi", "uvicorn", "pydantic", "PyYAML"} <= set(mine)
    assert all(api[name] == version for name, version in mine.items())
    assert "uvicorn[standard]" not in REQUIREMENTS.read_text(encoding="utf-8")

