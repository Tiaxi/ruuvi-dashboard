"""Keep the Dependabot groups in sync with the collector's dev dependencies.

Dependabot's uv support doesn't document ``dependency-type`` in groups, so
.github/dependabot.yml lists the dev packages by name (issue #71).
"""

import re
import tomllib
from pathlib import Path

import yaml

COLLECTOR_DIR = Path(__file__).resolve().parents[1]
DEPENDABOT_FILE = COLLECTOR_DIR.parent / ".github" / "dependabot.yml"


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _dev_dependencies() -> set[str]:
    pyproject = tomllib.loads((COLLECTOR_DIR / "pyproject.toml").read_text())
    specs = pyproject["dependency-groups"]["dev"]
    return {_normalize(re.match(r"[A-Za-z0-9._-]+", spec)[0]) for spec in specs}


def _uv_groups() -> dict:
    config = yaml.safe_load(DEPENDABOT_FILE.read_text())
    (uv,) = [
        update
        for update in config["updates"]
        if update["package-ecosystem"] == "uv" and update["directory"] == "/collector"
    ]
    return uv["groups"]


def test_dev_tools_group_lists_every_dev_dependency():
    patterns = _uv_groups()["collector-dev-tools"]["patterns"]
    assert {_normalize(p) for p in patterns} == _dev_dependencies()


def test_runtime_group_excludes_every_dev_dependency():
    excluded = _uv_groups()["collector-minor-and-patch"]["exclude-patterns"]
    assert {_normalize(p) for p in excluded} == _dev_dependencies()
