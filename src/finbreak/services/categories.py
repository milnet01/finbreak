"""CategoryService — validation + the root / children guards around
CategoryRepository.

Owns name validation + sibling-uniqueness (FIBR-0006 INV-3), the root-count
guards (INV-5: ``add``/``update`` reject a ``None`` parent; ``update`` refuses
editing a root), and the delete guard (INV-6: a root or a category with children
is blocked). The two Type roots are seeded only by the migration; the service
only ever creates / edits **children** (``kind = NULL``).
"""

from __future__ import annotations

import logging
from typing import cast

from finbreak.collation import name_sort_key
from finbreak.db import owned_transaction
from finbreak.errors import (
    QT_TRANSLATE_NOOP,
    CategoryHasChildrenError,
    ProtectedCategoryError,
    UserMessage,
)
from finbreak.models import Category
from finbreak.repositories.categories import CategoryRepository
from finbreak.repositories.categorization_rules import CategorizationRuleRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.categorization import recategorize_auto_rows
from finbreak.text import fold_name
from finbreak.vault import Vault

log = logging.getLogger(__name__)


def _alphabetical(categories: list[Category]) -> list[Category]:
    sort_key = name_sort_key()
    return sorted(categories, key=lambda c: sort_key(c.name))


class CategoryService:
    def __init__(self, vault: Vault):
        self._vault = vault

    def _categories(self) -> CategoryRepository:
        return CategoryRepository(self._vault.connection)

    def list_all(self) -> list[Category]:
        """Every category, in the locale's alphabetical order (FIBR-0489)."""
        return _alphabetical(self._categories().list_all())

    def children_of(self, parent_id: int | None) -> list[Category]:
        return _alphabetical(self._categories().children_of(parent_id))

    def add_category(self, parent_id: int | None, name: str) -> Category:
        repo = self._categories()
        parent = self._require_parent(parent_id, repo)
        name = self._validate(name, parent.id, repo)
        category_id = repo.add(parent.id, name)
        log.info("category created")
        # get() is Optional; the row was just inserted, so it is present.
        return cast(Category, repo.get(category_id))

    def update_category(
        self, category_id: int, name: str, parent_id: int | None
    ) -> None:
        repo = self._categories()
        target = repo.get(category_id)
        # A root subject can't be renamed or re-parented — checked first, so
        # editing a root raises even when the destination parent is also bad.
        if target is not None and target.parent_id is None:
            raise ProtectedCategoryError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal", "a Type (Income / Expenditure) cannot be edited"
                    )
                )
            )
        parent = self._require_parent(parent_id, repo)
        self._reject_cycle(category_id, parent, repo)
        name = self._validate(name, parent.id, repo, exclude_id=category_id)
        repo.update(category_id, name, parent.id)
        log.info("category updated")

    def delete_category(self, category_id: int) -> None:
        """Delete a leaf category and cleanly unwind everything that pointed at it,
        in **one** owned transaction (FIBR-0010 INV-7): (1) clear + reset its
        transactions to auto, (2) delete its rules, (3) delete the category, (4)
        re-apply so the freed auto rows are re-filed (or blanked). ``ROLLBACK`` on
        any failure leaves a re-openable vault. Order matters — the references are
        cleared before the category row is deleted, so ``foreign_keys = ON`` permits
        it."""
        self.require_deletable(category_id)
        conn = self._vault.connection
        # The whole cascade is one owned unit; any failure rolls back to a
        # re-openable vault (INV-7).
        with owned_transaction(conn):
            TransactionRepository(conn).clear_category_for(category_id)
            CategorizationRuleRepository(conn).delete_for_category(category_id)
            # repo.delete() commits, which would end this transaction early; issue
            # the delete in-line (commit-free) so all four steps are one atomic unit.
            conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
            recategorize_auto_rows(conn)
        log.info("category deleted")

    def require_deletable(self, category_id: int) -> None:
        """Raise unless ``delete_category`` would accept this category: a Type
        and a category with sub-categories are refused. The screen asks before it
        shows a confirmation."""
        repo = self._categories()
        target = repo.get(category_id)
        if target is not None and target.parent_id is None:
            raise ProtectedCategoryError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal", "a Type (Income / Expenditure) cannot be deleted"
                    )
                )
            )
        if repo.children_of(category_id):
            raise CategoryHasChildrenError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "this category still has sub-categories — remove them first",
                    )
                )
            )

    def delete_blast_radius(self, category_id: int) -> tuple[int, int]:
        """The ``(transaction_count, rule_count)`` a delete would touch (INV-8) —
        read pre-delete via the two repos so the confirmation can name both counts.
        The UI calls this, never a repository (the codebase's layering)."""
        conn = self._vault.connection
        txn_count = TransactionRepository(conn).count_for_category(category_id)
        rule_count = CategorizationRuleRepository(conn).count_for_category(category_id)
        return (txn_count, rule_count)

    def _require_parent(
        self, parent_id: int | None, repo: CategoryRepository
    ) -> Category:
        """A category hangs under an existing parent; a ``None`` parent would
        mint a third root (roots are migration-only, INV-5)."""
        if parent_id is None:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP("Refusal", "a category must have a parent Type")
                )
            )
        parent = repo.get(parent_id)
        if parent is None:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP("Refusal", "that category no longer exists")
                )
            )
        return parent

    def _reject_cycle(
        self, category_id: int, parent: Category, repo: CategoryRepository
    ) -> None:
        """Re-parenting a category under itself or one of its own descendants
        would make the tree cyclic (FIBR-0141; INV-5 keeps it acyclic). Ascend
        from the prospective parent toward the root — if the subject appears in
        that chain it is an ancestor of the new parent, so the move loops the
        tree back on itself. A ``seen`` set keeps the walk total against a
        pre-existing corrupt cycle that doesn't involve the subject (mirrors the
        depth-safe ascent in ``categorization.leaf_categories_grouped``)."""
        node: Category | None = parent
        seen: set[int] = set()
        while node is not None:
            if node.id == category_id:
                raise ValueError(
                    UserMessage(
                        QT_TRANSLATE_NOOP(
                            "Refusal",
                            "a category cannot be moved under itself or one of its "
                            "sub-categories",
                        )
                    )
                )
            if node.id in seen:
                break  # unrelated pre-existing cycle — stay total, don't loop
            seen.add(node.id)
            node = repo.get(node.parent_id) if node.parent_id is not None else None

    def _validate(
        self,
        name: str,
        parent_id: int,
        repo: CategoryRepository,
        exclude_id: int | None = None,
    ) -> str:
        """Return the trimmed name, or raise ``ValueError`` (INV-3): non-empty +
        unique among siblings (same parent, case-insensitive)."""
        name = name.strip()
        if not name:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP("Refusal", "category name must not be empty")
                )
            )
        lowered = fold_name(name)
        for sibling in repo.children_of(parent_id):
            if sibling.id == exclude_id:
                continue
            if fold_name(sibling.name) == lowered:
                raise ValueError(
                    UserMessage(
                        QT_TRANSLATE_NOOP(
                            "Refusal", "a category named {name!r} already exists here"
                        ),
                        name=name,
                    )
                )
        return name
