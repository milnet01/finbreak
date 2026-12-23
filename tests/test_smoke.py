"""Smoke test: the package imports, and its version is the packaged one."""

import tomllib
from pathlib import Path

import finbreak

_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_package_imports():
    project = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert finbreak.__version__ == project["version"]
