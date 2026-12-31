"""Every process that imports phoenix.config must have PyYAML in its requirements file."""

import re
from pathlib import Path

import pytest

PHOENIX = Path(__file__).resolve().parent


@pytest.mark.parametrize("package", ["api", "graph"])
def test_a_process_that_loads_phoenix_yaml_lists_pyyaml(package):
    lines = (PHOENIX / package / "requirements.txt").read_text().splitlines()
    assert any(re.match(r"(?i)pyyaml\b", line.strip()) for line in lines)
