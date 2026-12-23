"""Alphabetical order by the user's locale (FIBR-0489)."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QCollator, QCollatorSortKey


def name_sort_key() -> Callable[[str], QCollatorSortKey]:
    """A ``sorted`` key for names people read. Code-point order puts "Émile"
    after "Zebra". Casefolded first, so the plain C locale ignores case too. Built
    per sort, so a changed locale is honoured."""
    collator = QCollator()
    return lambda name: collator.sortKey(name.casefold())
