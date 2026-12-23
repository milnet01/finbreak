"""CategorizationService — the rules engine, manual override, and learning
(FIBR-0010).

Module-level functions carry the pure/commit-free core so both the service's owned
transaction and the import / delete-cascade transactions can reuse them:

- ``categorize(description, rules)`` — the pure first-match matcher (no DB).
- ``recategorize_auto_rows(conn)`` — recompute every **auto** row from the current
  rules, writing only rows that change, returning the changed count. Commit-free;
  the caller owns the transaction.

The golden rule (INV-1): recompute every auto row, never touch a manual row. A
manual row is frozen — the ``auto_rows`` predicate excludes it, so it is never in
the read set.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Literal, cast

from sqlcipher3 import dbapi2

from finbreak import category_library
from finbreak.collation import name_sort_key
from finbreak.db import owned_transaction
from finbreak.errors import QT_TRANSLATE_NOOP, UserMessage
from finbreak.migrations import DEFAULT_CATEGORIES
from finbreak.models import CategorizationRule, Category, CategoryKind, CategorySource
from finbreak.repositories.categories import CategoryRepository
from finbreak.repositories.categorization_rules import CategorizationRuleRepository
from finbreak.repositories.settings import SettingsRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.text import normalise_text
from finbreak.vault import Vault

log = logging.getLogger(__name__)

# Which Type root each SHIPPED DEFAULT category name belongs under. The built-in
# library names its categories by bare name, and sibling-uniqueness is per parent,
# so the same name can legitimately live under both roots — this is the tie-break
# (FIBR-0139 D5; category_library test contract INV-6a). Derived from the seed
# rather than restated, so the two cannot drift.
_DEFAULT_ROOT_KIND: dict[str, str] = {
    name: kind for kind, names in DEFAULT_CATEGORIES.items() for name in names
}

# The vault setting that gates the built-in category library (FIBR-0139 D6). Default
# ON: absent, or any value but the string ``"false"``, reads as enabled.
LIBRARY_ENABLED_KEY = "auto_category_library"


def fold_rules(rules: Sequence[CategorizationRule]) -> list[tuple[str, int]]:
    """``rules`` as ``(normalised pattern, category_id)`` pairs, folded ONCE.

    The matcher folds both sides before substring-matching, and the pattern side is
    the same for every row it is asked about — so folding it per row made a recompute
    O(rows x patterns) ``normalise_text`` calls (NFC + split/join + casefold each).
    Measured 0.397s -> 0.120s over 20k rows x 113 patterns (FIBR-0213)."""
    return [(normalise_text(rule.pattern), rule.category_id) for rule in rules]


def categorize(description: str, rules: Sequence[CategorizationRule]) -> int | None:
    """The first matching rule's ``category_id`` (rules in ascending priority, then
    id — the order ``list_all`` returns), or ``None`` when none matches or the rule
    set is empty. Both sides are ``normalise_text``-folded, then substring-matched.

    The one-shot form: folds the rules on every call. The recompute paths fold once
    via ``_match_inputs`` and go straight to ``categorize_folded``; both end in the
    same loop, so the two can never diverge."""
    return categorize_folded(normalise_text(description), fold_rules(rules))


def categorize_folded(normalised: str, folded: Sequence[tuple[str, int]]) -> int | None:
    """The matcher proper: the first folded pattern that is a substring of an
    already-folded ``description``. The single place the rule layer matches."""
    for pattern, category_id in folded:
        if pattern in normalised:
            return category_id
    return None


def library_values(enabled: bool) -> dict[str, str]:
    """The stored form of the library toggle, for ``set_library_enabled`` and the
    Settings dialog's Save (``AuthService.save_settings``)."""
    return {LIBRARY_ENABLED_KEY: "true" if enabled else "false"}


def library_enabled(conn: dbapi2.Connection) -> bool:
    """Whether the built-in category library is consulted (FIBR-0139 INV-7). Default
    **ON**: an absent key, or any value but the string ``"false"``, reads as enabled.
    The settings table stores the boolean as ``"true"``/``"false"`` (the
    ``amount_prefs`` idiom); ``!= "false"`` is the simplest default-ON form. A module
    helper so the
    ``conn``-only ``recategorize_auto_rows`` can read it directly (D6)."""
    return SettingsRepository(conn).get(LIBRARY_ENABLED_KEY) != "false"


def ancestor_chain(category: Category, by_id: Mapping[int, Category]) -> list[Category]:
    """``category`` and its ancestors, nearest first, ending at its Type root.

    On corrupt data the chain ends early instead: before a missing parent, or before
    a category it already holds, so a cycle cannot hang the caller. Its last entry
    then still has a ``parent_id``, and each caller decides what that means."""
    chain = [category]
    seen = {category.id}
    while (parent_id := chain[-1].parent_id) is not None and parent_id not in seen:
        parent = by_id.get(parent_id)
        if parent is None:
            break
        chain.append(parent)
        seen.add(parent_id)
    return chain


def _leaf_name_to_id(conn: dbapi2.Connection) -> dict[str, int]:
    """A ``{leaf category name: id}`` map over the assignable (non-root, ``parent_id
    is not None``) categories, keyed by the **exact stored name, case-sensitive** —
    only merchant *patterns* are folded, not category names (FIBR-0139 D5).

    **Names the shipped library uses resolve under the root the DEFAULT SEED puts
    them under (FIBR-0139 D5; category_library test contract INV-6a).**
    Sibling-uniqueness is scoped per *parent*, so the same name legitimately exists
    under both Type roots — ``Income > Groceries`` (refunds) alongside
    ``Expenditure > Groceries`` is a reasonable thing for a user to create. A plain
    first-wins over ``list_all``'s ``ORDER BY parent_id, …`` then hands the name
    to whichever root has the lower id, and the seed inserts Income first — so *every*
    Income-side duplicate captured the library's patterns for that name and silently
    filed spending under an Income leaf on the next import. The tie cannot be broken
    by preferring one root: the shipped file names income categories (``Salary``,
    ``Interest``) as well as expenditure ones. ``DEFAULT_CATEGORIES`` already
    records which root each of those names belongs to, so that is the tie-breaker.

    Names the seed does not know (user-created categories) keep the previous
    deterministic first-wins — the library never looks them up, so the order is
    immaterial there, and INV-6's rule is preserved for them.
    """
    categories = CategoryRepository(conn).list_all()
    by_id = {c.id: c for c in categories}

    def root_kind(category: Category) -> str | None:
        """The ``kind`` of the ancestor root, or ``None`` if the chain is broken:
        a corrupt tree must not stop the import."""
        root = ancestor_chain(category, by_id)[-1]
        return root.kind if root.parent_id is None else None

    leaves = [c for c in categories if c.parent_id is not None]
    name_to_id: dict[str, int] = {}
    # Pass 1 — leaves sitting under the root the seed expects for that name.
    for category in leaves:
        expected = _DEFAULT_ROOT_KIND.get(category.name)
        if expected is not None and root_kind(category) == expected:
            name_to_id.setdefault(category.name, category.id)
    # Pass 2 — everything else, first-wins by list_all order as before (INV-6).
    for category in leaves:
        name_to_id.setdefault(category.name, category.id)
    return name_to_id


def categorize_with_library(
    description: str,
    folded_rules: Sequence[tuple[str, int]],
    folded_entries: Sequence[tuple[str, str]],
    name_to_id: dict[str, int],
) -> tuple[int | None, str | None]:
    """The ``(category_id, category_source)`` for ``description``: a matching **user
    rule** wins (INV-2), else a **library** guess, else ``(None, None)``. The single
    place the two layers compose, called by both the apply path and
    ``would_categorize`` (D2).

    Takes **pre-folded** patterns from ``_match_inputs`` (FIBR-0213) and calls the
    same ``*_folded`` matchers the one-shot ``categorize`` / ``match_library`` end
    in, so folding once cannot make this path match differently from those."""
    normalised = normalise_text(description)
    rule_match = categorize_folded(normalised, folded_rules)
    if rule_match is not None:
        return rule_match, CategorySource.RULE.value
    library_match = category_library.match_library_folded(
        normalised, folded_entries, name_to_id
    )
    if library_match is not None:
        return library_match, CategorySource.LIBRARY.value
    return None, None


def _match_inputs(
    conn: dbapi2.Connection,
) -> tuple[list[tuple[str, int]], list[tuple[str, str]], dict[str, int]]:
    """The **single** toggle-gated input source for both recompute paths (D2): always
    the rules (slot 1); the library pair (``entries``, ``name_to_id``) **iff** the
    toggle is on, else ``([], {})``. Routing both ``recategorize_auto_rows`` and
    ``would_categorize`` through this helper means the *gating* (off → empty library)
    can't drift between them — ``categorize_with_library`` guarantees match consistency,
    ``_match_inputs`` guarantees toggle consistency.

    Both pattern lists come back **folded** (FIBR-0213). This is the one place that
    knows the whole pattern set up front, and the matcher needed it folded for every
    row it was asked about."""
    rules = fold_rules(CategorizationRuleRepository(conn).list_all())
    if library_enabled(conn):
        entries = category_library.fold_entries(category_library.load_library())
        return rules, entries, _leaf_name_to_id(conn)
    return rules, [], {}


def recategorize_auto_rows(conn: dbapi2.Connection, *, min_txn_id: int = 0) -> int:
    """Recompute the **auto** rows above ``min_txn_id`` from the current rules **and**
    the toggle-gated built-in library; write only the rows that change; return that
    changed count (INV-1/INV-4/INV-10/INV-13). Commit-free — the caller
    (``apply_rules`` / ``commit_import`` / the delete cascade) owns the transaction.
    When the library is off, ``entries`` is empty, so a ``'library'`` row in that
    range is re-filed by the rules alone, else reverted to Uncategorised (INV-7).

    ``min_txn_id`` defaults to 0, i.e. the whole vault — what "Apply now" and the
    delete cascade both mean. ``commit_import`` passes the largest id that existed
    before its inserts, so an import touches only the rows it just added, which is
    what FIBR-0010 D9 always said it did (FIBR-0213)."""
    folded_rules, folded_entries, name_to_id = _match_inputs(conn)
    tx_repo = TransactionRepository(conn)
    changed = 0
    for txn_id, description in tx_repo.auto_rows(min_txn_id=min_txn_id):
        category_id, source = categorize_with_library(
            description, folded_rules, folded_entries, name_to_id
        )
        changed += tx_repo.set_category(txn_id, category_id, source)
    return changed


class CategorizationService:
    def __init__(self, vault: Vault):
        self._vault = vault

    @property
    def _conn(self) -> dbapi2.Connection:
        return self._vault.connection

    def _rules(self) -> CategorizationRuleRepository:
        return CategorizationRuleRepository(self._conn)

    # -- reads ----------------------------------------------------------------
    def list_rules(self) -> list[CategorizationRule]:
        return self._rules().list_all()

    def leaf_categories(self) -> list[Category]:
        """The assignable (non-root) categories — the leaves a rule / manual pick
        may target (INV-9). The two Type roots (``parent_id IS NULL``) are excluded."""
        return [
            c
            for c in CategoryRepository(self._conn).list_all()
            if c.parent_id is not None
        ]

    def leaf_categories_grouped(self) -> list[tuple[str, list[Category]]]:
        """The assignable categories grouped by Type — income section then
        expenditure, each name-sorted (casefold), an empty section omitted
        (FIBR-0123 INV-1/INV-2). Each category's Type is the ``kind`` of the root
        reached by ascending ``parent_id`` (D3, depth-safe — never a one-hop
        lookup that would drop a deeper node). The tuple's first element is the
        untranslated ``CategoryKind`` token (``"income"`` / ``"expenditure"``),
        never a display label — labelling belongs to the UI layer (INV-4)."""
        all_categories = CategoryRepository(self._conn).list_all()
        by_id = {c.id: c for c in all_categories}
        buckets: dict[str, list[Category]] = {
            CategoryKind.INCOME.value: [],
            CategoryKind.EXPENDITURE.value: [],
        }
        for category in all_categories:
            if category.parent_id is None:
                continue  # a Type root is not itself assignable
            root = ancestor_chain(category, by_id)[-1]
            if root.parent_id in by_id:
                # The chain stopped below a parent that exists: a cycle, only
                # reachable by a direct reparent, not via the UI. Fail loud.
                raise ValueError(
                    "category parent chain contains a cycle; cannot resolve Type"
                )
            if root.parent_id is not None:
                # A missing parent: no Type to file it under. Left out, as
                # sub_category_parent_names does.
                continue
            # The only two roots (FIBR-0006 INV-5) both carry a kind — so
            # root.kind is a real token here (D3). cast narrows str|None -> str
            # without a runtime guard, matching the codebase's known-non-None
            # idiom (no assert in src).
            buckets[cast(str, root.kind)].append(category)
        sort_key = name_sort_key()
        return [
            (token, sorted(cats, key=lambda c: sort_key(c.name)))
            for token, cats in buckets.items()
            if cats
        ]

    def sub_category_parent_names(self) -> dict[int, str]:
        """A ``{category id: immediate-parent name}`` map for every category whose
        parent is itself **non-root** — a Level-3 (grandchild) or deeper node
        (FIBR-0154 INV-4). A Level-2 Category (parent is a Type root) is **absent**:
        the FIBR-0123 ``Name (Type)`` tag already disambiguates those, and the deeper
        breadcrumb is only needed one hop below. Computed from one ``list_all()`` +
        a ``by_id`` dict — the same pattern ``leaf_categories_grouped`` uses."""
        all_categories = CategoryRepository(self._conn).list_all()
        by_id = {c.id: c for c in all_categories}
        names: dict[int, str] = {}
        for category in all_categories:
            if category.parent_id is None:
                continue  # a Type root has no parent to breadcrumb
            parent = by_id.get(category.parent_id)
            if parent is not None and parent.parent_id is not None:
                names[category.id] = parent.name
        return names

    def would_categorize(self, description: str) -> int | None:
        """The category the current **rules or built-in library** would assign to
        ``description`` (the learning "differs" check, D11) — computed against the
        rules **and** the toggle-gated library as they stand (FIBR-0139 D4). This
        supersedes FIBR-0010 INV-5's rules-only phrasing: confirming a library guess
        (``chosen == would``) raises **no** learning nag; overriding one still offers
        the rule, which then outranks the library next apply (INV-2)."""
        rules, entries, name_to_id = _match_inputs(self._conn)
        return categorize_with_library(description, rules, entries, name_to_id)[0]

    def library_enabled(self) -> bool:
        """Whether the built-in category library is consulted (FIBR-0139 INV-7,
        default ON) — delegates to the module helper."""
        return library_enabled(self._conn)

    def set_library_enabled(self, enabled: bool) -> None:
        """Persist the library toggle (FIBR-0139 INV-7) via ``SettingsRepository``,
        which owns its commit. Stored as the string ``"true"``/``"false"``. Toggling
        re-files nothing: an import uses the new value for its own rows, and only
        Apply or a category delete revisits the existing ones (FIBR-0213)."""
        SettingsRepository(self._conn).set_many(library_values(enabled))

    # -- rule management (each write is one owned transaction) ----------------
    def add_rule(self, pattern: str, category_id: int) -> CategorizationRule:
        """Validate + insert a rule at the **top** (highest priority, INV-6). Does
        NOT auto-apply (INV-4) — the manager's Apply / the learning re-apply own
        that. Raises ``ValueError`` on an empty pattern or a non-leaf target."""
        pattern = self._validate(pattern, category_id)
        repo = self._rules()
        priority = (repo.min_priority() or 0) - 1  # a genuine 0 min is fine: -1 < 0
        rule_id = repo.add(pattern, category_id, priority)
        log.info("categorization rule created")
        return cast(CategorizationRule, repo.get(rule_id))

    def update_rule(self, rule_id: int, pattern: str, category_id: int) -> None:
        """Edit a rule's pattern + target with the **same** validation as add;
        leaves priority unchanged and does NOT auto-apply (INV-4/INV-9)."""
        pattern = self._validate(pattern, category_id)
        self._rules().update(rule_id, pattern, category_id)
        log.info("categorization rule updated")

    def delete_rule(self, rule_id: int) -> None:
        self._rules().delete(rule_id)
        log.info("categorization rule deleted")

    def move_rule(self, rule_id: int, direction: Literal["up", "down"]) -> None:
        """Swap this rule's priority with its neighbour in the current order (a
        no-op at the ends, D7). "up" = towards the top (smaller priority)."""
        ordered = self._rules().list_all()
        index = next((i for i, r in enumerate(ordered) if r.id == rule_id), None)
        if index is None:
            return
        neighbour = index - 1 if direction == "up" else index + 1
        if neighbour < 0 or neighbour >= len(ordered):
            return  # already at the end
        this, other = ordered[index], ordered[neighbour]
        # One owned transaction so the two-row swap is atomic — a mid-swap
        # failure can't leave two rules sharing a priority (indie-review M-C1).
        conn = self._conn
        repo = CategorizationRuleRepository(conn)
        with owned_transaction(conn):
            repo.set_priority(this.id, other.priority)
            repo.set_priority(other.id, this.priority)

    def apply_rules(self) -> int:
        """Re-file every auto row from the current rules, in one owned transaction,
        and return the changed-row count (INV-4/INV-13)."""
        conn = self._conn
        with owned_transaction(conn):
            changed = recategorize_auto_rows(conn)
        log.info("rules applied")
        return changed

    def set_manual_category(self, txn_id: int, category_id: int | None) -> None:
        """Freeze a transaction's category by hand (INV-1): set ``category_id`` +
        ``'manual'`` in one owned transaction. ``None`` is a deliberate clear
        (``NULL``/``'manual'``), which no rule run re-fills (INV-3)."""
        # INV-9: a manual pick, like a rule target, must be a leaf — never a Type
        # root. The picker UI only offers leaves, but enforce it at the service
        # boundary too so no other caller can pin a root (a root's id is a valid
        # FK, so SQLite won't catch it). None is a deliberate clear. (M-core1)
        if category_id is not None:
            self._require_leaf(category_id)
        conn = self._conn
        tx_repo = TransactionRepository(conn)
        with owned_transaction(conn):
            tx_repo.set_category(txn_id, category_id, CategorySource.MANUAL.value)
        log.info("transaction category set manually")

    # -- helpers --------------------------------------------------------------
    def _validate(self, pattern: str, category_id: int) -> str:
        """The trimmed pattern, or ``ValueError``: non-empty pattern + an existing
        **leaf** (non-root) target (INV-9)."""
        pattern = pattern.strip()
        if not pattern:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP("Refusal", "a rule pattern must not be empty")
                )
            )
        self._require_leaf(category_id)
        return pattern

    def _require_leaf(self, category_id: int) -> None:
        """The shared INV-9 guard for a rule target AND a manual pick: the category
        exists and is a leaf (``parent_id is not None``), never a Type root. Mirrors
        ``CategoryService``'s root check."""
        category = CategoryRepository(self._conn).get(category_id)
        if category is None or category.parent_id is None:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal", "a category must be a leaf, not a Type"
                    )
                )
            )
