"""What remediation_tool no longer holds: both Tier 2 rollbacks moved onto the Actuator.

The deployment rollback (graph/deployment_rollback.py) and the config rollback
(graph/config_rollback.py) are driven by markers and carried out by the Actuator, so
nothing here shells out to compose and nothing here names a config key, a value or a
service to roll back.
"""

from __future__ import annotations

from phoenix.tools import remediation_tool


# --- the deployment rollback is not here any more ---------------------------


def test_the_deployment_rollback_and_its_hardcoded_versions_are_gone_from_this_module():
    """It moved onto the Actuator (graph/deployment_rollback.py), driven by markers."""
    assert not hasattr(remediation_tool, "rollback_deployment")
    assert not hasattr(remediation_tool, "ALLOWED_ROLLBACK_SERVICES")
    assert not hasattr(remediation_tool, "ALLOWED_ROLLBACK_VERSIONS")


def test_no_deployment_rollback_is_in_the_tier_1_proxy_allowlist():
    """A rollback needs DELETE and NETWORKS on the socket, which the proxy denies."""
    assert "rollback_deployment" not in remediation_tool.ALLOWED_DOCKER_ACTIONS
    assert set(remediation_tool.ALLOWED_DOCKER_ACTIONS) == {
        "pause_worker",
        "resume_worker",
    }


# --- the config rollback is not here any more -------------------------------


def test_the_config_rollback_and_its_lab_allowlists_are_gone_from_this_module():
    """It moved onto the Actuator (graph/config_rollback.py), driven by markers and phoenix.yaml."""
    assert not hasattr(remediation_tool, "rollback_config")
    assert not hasattr(remediation_tool, "ALLOWED_CONFIG_SERVICES")
    assert not hasattr(remediation_tool, "ALLOWED_CONFIG_KEYS")
    assert not hasattr(remediation_tool, "ALLOWED_CONFIG_VALUES")


def test_rollback_config_is_not_in_the_tier_1_proxy_allowlist():
    assert "rollback_config" not in remediation_tool.ALLOWED_DOCKER_ACTIONS


def test_the_module_no_longer_reaches_the_lab_deployer():
    import inspect

    assert "chaos" not in inspect.getsource(remediation_tool)
