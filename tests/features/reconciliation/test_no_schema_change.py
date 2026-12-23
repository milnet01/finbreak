"""FIBR-0177 — reconciliation adds no schema change of its own (INV-8).

Reconciliation is read-only analytics over FIBR-0171's ``closing_balance_minor``
column and the ``sum_after`` primitive. The latest schema version itself is pinned
once, in the vault suite.
"""

import ast
from pathlib import Path

import pytest

import finbreak
from finbreak.migrations import _MIGRATIONS

pytestmark = pytest.mark.features


def _imported(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_INV8_reconciliation_registers_no_migration() -> None:
    modules = list(Path(finbreak.__file__).parent.rglob("reconcil*.py"))
    assert modules, "precondition: there is a reconciliation module to read"
    for module in modules:
        reached = [n for n in _imported(module) if "migrations" in n]
        assert reached == [], f"{module.name} reaches the migrations: {reached}"
    # Nor was a step slipped into the registry from outside it.
    owners = {step.__module__ for step in _MIGRATIONS.values()}
    assert owners == {"finbreak.migrations"}
