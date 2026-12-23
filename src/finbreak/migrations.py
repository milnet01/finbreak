"""Forward-only schema migrations, run on vault open/create (FIBR-0005 INV-4).

The runner **owns its transaction**: with the vault's ``isolation_level=""`` the
DBAPI driver does not implicitly ``BEGIN`` around DDL, so an un-wrapped
``DROP``/``RENAME`` would autocommit and a mid-migration failure could not roll
back. Each step therefore wraps itself in an explicit ``BEGIN … COMMIT`` with a
``ROLLBACK`` on any exception — the explicit ``BEGIN`` as the step's first
statement (verified against sqlcipher3-wheels 0.5.7, SQLCipher 4.12.0). Forward-only: no
downgrade; a vault newer than this build is refused, not silently downgraded.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from sqlcipher3 import dbapi2

from finbreak.db import owned_transaction
from finbreak.errors import SchemaVersionError

log = logging.getLogger(__name__)

LATEST_SCHEMA_VERSION = 19

# Seed data written by the v1->v2 migration (D8) — NOT a UI string, so never
# run through tr(); the user renames it in the Accounts manager.
DEFAULT_ACCOUNT_NAME = "Default"
DEFAULT_ACCOUNT_TYPE = "current"

# Seed data written by the v2->v3 migration (FIBR-0006 D8) — the two Type roots
# and their default categories. Names are DATA, not UI strings: written to the
# DB, never run through tr(); the user renames them in the category manager.
# The root NAME is keyed by its stored CategoryKind token; the token identifies
# the root structurally (rename-/locale-safe), the name is a plain seed value.
CATEGORY_ROOT_NAMES = {"income": "Income", "expenditure": "Expenditure"}
DEFAULT_CATEGORIES = {
    "income": ["Salary", "Sales", "Interest", "Gifts", "Lottery", "Other income"],
    "expenditure": [
        "Groceries",
        "Fast food",
        "Bills & utilities",
        "Rent / Mortgage",
        "Transport",
        "Medical",
        "Entertainment",
        "Clothing",
        "Insurance",
        "Other expenditure",
    ],
}


def run_migrations(conn: dbapi2.Connection) -> None:
    """Bring ``conn`` up to ``LATEST_SCHEMA_VERSION``; a no-op when current."""
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    # An EMPTY table returns no row, and `None[0]` would be the TypeError the
    # guard below exists to prevent (audit 2026-09-27 row 23).
    current = None if row is None else row[0]
    # The recorded version is untrusted on the restore path — it arrives inside a
    # `.fbk` a stranger may have crafted, and is read pre-login. A value that is
    # not a real version reaches `_MIGRATIONS[...]` as a `KeyError`, or the
    # comparison below as a `TypeError`, and no caller catches either. Refusing
    # here turns both into the `SchemaVersionError` callers already map.
    if not isinstance(current, int) or current < 1:
        raise SchemaVersionError(
            f"vault schema version record is not a usable version ({current!r}); "
            "the vault is damaged"
        )
    if current > LATEST_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"vault schema version {current} is newer than this build supports "
            f"({LATEST_SCHEMA_VERSION}); upgrade finbreak"
        )
    for target in range(current + 1, LATEST_SCHEMA_VERSION + 1):
        # ``False`` is a step that found its work already done; it is not logged as
        # run.
        if _MIGRATIONS[target](conn) is not False:
            log.info("migrated schema to version %d", target)


def _migrate_to_v2(conn: dbapi2.Connection) -> None:
    """v1->v2: add ``accounts``, seed one Default, and rebuild ``transactions``
    with a required ``account_id`` foreign key, backfilling every existing row
    to the Default account. One atomic unit (FIBR-0005 INV-4)."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE TABLE accounts("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "type TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        default_id = conn.execute(
            "INSERT INTO accounts(name, type, created_at) VALUES (?, ?, ?)",
            (DEFAULT_ACCOUNT_NAME, DEFAULT_ACCOUNT_TYPE, datetime.now(UTC).isoformat()),
        ).lastrowid
        # NOT NULL + REFERENCES can't be added by ALTER … ADD COLUMN, so rebuild
        # (SQLite docs "Making Other Kinds Of Table Schema Changes"), stamping
        # every prior row with the Default account's id.
        conn.execute(
            "CREATE TABLE transactions_new("
            "id INTEGER PRIMARY KEY, "
            "account_id INTEGER NOT NULL REFERENCES accounts(id), "
            "occurred_on TEXT NOT NULL, amount_minor INTEGER NOT NULL, "
            "description TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO transactions_new"
            "(id, account_id, occurred_on, amount_minor, description, created_at) "
            "SELECT id, ?, occurred_on, amount_minor, description, created_at "
            "FROM transactions",
            (default_id,),
        )
        conn.execute("DROP TABLE transactions")
        conn.execute("ALTER TABLE transactions_new RENAME TO transactions")
        conn.execute("UPDATE schema_version SET version = 2")


def _migrate_to_v3(conn: dbapi2.Connection) -> None:
    """v2->v3: add the self-referential ``categories`` table and seed the two
    Type roots (Income/Expenditure) + their default categories. A ``CREATE`` +
    seed ``INSERT``s only — no table rebuild — but still one atomic unit
    (FIBR-0005 INV-4): with the vault's ``isolation_level=""`` the driver does not
    implicitly ``BEGIN`` around the ``CREATE`` (DDL), so a failure mid-seed
    could otherwise leave an empty ``categories`` table (a half-migrated
    v2.5). The explicit ``BEGIN`` — the step's first statement, discrete
    ``execute`` calls throughout so the runner owns the transaction (D2) —
    makes it all-or-nothing: either v3 with the tree fully seeded, or still v2
    with no ``categories`` table."""
    now = datetime.now(UTC).isoformat()
    with owned_transaction(conn):
        conn.execute(
            "CREATE TABLE categories("
            "id INTEGER PRIMARY KEY, "
            "parent_id INTEGER REFERENCES categories(id), "
            "name TEXT NOT NULL, kind TEXT, created_at TEXT NOT NULL)"
        )
        for kind, root_name in CATEGORY_ROOT_NAMES.items():
            root_id = conn.execute(
                "INSERT INTO categories(parent_id, name, kind, created_at) "
                "VALUES (NULL, ?, ?, ?)",
                (root_name, kind, now),
            ).lastrowid
            for child_name in DEFAULT_CATEGORIES[kind]:
                conn.execute(
                    "INSERT INTO categories(parent_id, name, kind, created_at) "
                    "VALUES (?, ?, NULL, ?)",
                    (root_id, child_name, now),
                )
        conn.execute("UPDATE schema_version SET version = 3")


def _migrate_to_v4(conn: dbapi2.Connection) -> None:
    """v3->v4: add the two import tables — ``import_profiles`` (saved bank
    layouts) and ``statement_periods`` (per-import coverage records) — for
    FIBR-0007 CSV import. Two ``CREATE TABLE``s, **no seed** (starter profiles
    deferred, D11), but still one atomic unit: with the vault's
    ``isolation_level=""`` the driver does not implicitly ``BEGIN`` around DDL,
    so a failure between the two ``CREATE``s could leave a half-built v3.5. The
    explicit ``BEGIN`` — the step's first statement, discrete ``execute`` calls
    so the runner owns the transaction — makes it all-or-nothing (FIBR-0007 INV-8)."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE TABLE import_profiles("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "signature TEXT NOT NULL UNIQUE, "
            "date_column TEXT NOT NULL, description_column TEXT NOT NULL, "
            "amount_column TEXT, debit_column TEXT, credit_column TEXT, "
            "date_format TEXT NOT NULL, "
            "invert_amount INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE statement_periods("
            "id INTEGER PRIMARY KEY, "
            "account_id INTEGER NOT NULL REFERENCES accounts(id), "
            "period_start TEXT NOT NULL, period_end TEXT NOT NULL, "
            "source_filename TEXT, imported_at TEXT NOT NULL)"
        )
        conn.execute("UPDATE schema_version SET version = 4")


def _migrate_to_v5(conn: dbapi2.Connection) -> None:
    """v4->v5: add the **nullable** ``accounts.statement_pdf_password`` column for
    FIBR-0009's opt-in remembered PDF password. A nullable ``ADD COLUMN`` is an
    **in-place** change (SQLite backfills every existing row with ``NULL``) — no
    table rebuild, unlike the v1->v2 NOT-NULL+FK case. Still one atomic unit
    (FIBR-0009 INV-8): with the vault's ``isolation_level=""`` the driver does not
    implicitly ``BEGIN`` around the DDL, so the explicit ``BEGIN`` — the step's
    first statement, the ``UPDATE schema_version`` its last before ``COMMIT`` —
    makes it all-or-nothing. ``NULL`` = "no remembered password" (the default for
    every existing and new account)."""
    with owned_transaction(conn):
        conn.execute("ALTER TABLE accounts ADD COLUMN statement_pdf_password TEXT")
        conn.execute("UPDATE schema_version SET version = 5")


def _migrate_to_v6(conn: dbapi2.Connection) -> None:
    """v5->v6: add the **nullable** ``transactions.statement_period_id`` FK (the
    statement-provenance stamp, FIBR-0052 D8) and backfill pre-v6 rows the app
    can attribute unambiguously (D9). A nullable ``ADD COLUMN`` with a plain
    (non-cascade) ``REFERENCES`` is an in-place change — SQLite requires the
    added FK column's default to be ``NULL`` (which it is), so no table rebuild.
    Still one atomic unit: the ``BEGIN`` is the step's first statement
    and the column-add **and** the backfill share it, so a failure mid-backfill
    leaves a re-openable v5 vault.

    **The backfill** (D9): for each recorded ``statement_periods`` row, stamp
    every un-attributed transaction of that account whose date falls in the span
    — **but only if** no *other* period of the same account also covers that date
    (the ``NOT EXISTS`` overlap guard, in the query, not a follow-up rule). So a
    transaction under exactly one period is linked; one under zero or >=2 periods
    stays ``NULL``, and an overlap never mis-attributes. The loop is
    order-independent — the ``IS NULL`` guard stops a claimed row being re-touched
    and a shared date is skipped by *every* period's ``NOT EXISTS``."""
    with owned_transaction(conn):
        conn.execute(
            "ALTER TABLE transactions "
            "ADD COLUMN statement_period_id INTEGER REFERENCES statement_periods(id)"
        )
        for p_id, p_account, p_start, p_end in conn.execute(
            "SELECT id, account_id, period_start, period_end FROM statement_periods"
        ).fetchall():
            conn.execute(
                "UPDATE transactions SET statement_period_id = :p_id "
                "WHERE account_id = :p_account "
                "AND occurred_on BETWEEN :p_start AND :p_end "
                "AND statement_period_id IS NULL "
                # skip a date also covered by another period of this account
                "AND NOT EXISTS (SELECT 1 FROM statement_periods q "
                "WHERE q.account_id = transactions.account_id AND q.id <> :p_id "
                "AND transactions.occurred_on BETWEEN q.period_start AND q.period_end)",
                {
                    "p_id": p_id,
                    "p_account": p_account,
                    "p_start": p_start,
                    "p_end": p_end,
                },
            )
        conn.execute("UPDATE schema_version SET version = 6")


def _migrate_to_v7(conn: dbapi2.Connection) -> None:
    """v6->v7: add the transaction->category link for FIBR-0010 auto-categorisation
    — two **nullable** ``ADD COLUMN``s on ``transactions`` (``category_id``, a plain
    non-cascade ``REFERENCES categories(id)`` whose default ``NULL`` keeps it an
    in-place add; ``category_source`` TEXT: ``'rule'`` / ``'manual'`` / ``NULL``) —
    and the new ``categorization_rules`` table. **No ``ON DELETE`` clause**: the
    delete-category cascade is service-owned (FIBR-0010 INV-7), clearing references
    explicitly so it can also reset the source + re-apply. **No backfill** — pre-v7
    rows are all auto/uncategorised (``NULL``/``NULL``), exactly correct; the first
    rule run categorises them. One atomic unit (FIBR-0010 INV-15): with the
    vault's ``isolation_level=""`` the driver does not implicitly ``BEGIN`` around
    the DDL, so the explicit ``BEGIN`` — the step's first statement, ``UPDATE
    schema_version`` its last — makes it all-or-nothing (a mid-step failure leaves a
    re-openable v6)."""
    with owned_transaction(conn):
        conn.execute(
            "ALTER TABLE transactions "
            "ADD COLUMN category_id INTEGER REFERENCES categories(id)"
        )
        conn.execute("ALTER TABLE transactions ADD COLUMN category_source TEXT")
        conn.execute(
            "CREATE TABLE categorization_rules("
            "id INTEGER PRIMARY KEY, pattern TEXT NOT NULL, "
            "category_id INTEGER NOT NULL REFERENCES categories(id), "
            "priority INTEGER NOT NULL, created_at TEXT NOT NULL)"
        )
        conn.execute("UPDATE schema_version SET version = 7")


def _migrate_to_v8(conn: dbapi2.Connection) -> None:
    """v7->v8: add the ``transfer_pairs`` table for FIBR-0011 transfer detection —
    one ``CREATE TABLE`` recording each user decision (confirm/reject) about a
    candidate transfer pair. Both FKs are ``ON DELETE CASCADE`` (unlike FIBR-0010's
    service-owned category cascade): removing the row is the *entire* cleanup when a
    referenced transaction is deleted (no source-reset, no re-apply), so the FK does
    it automatically and ``delete_for_statement`` needs no change (FIBR-0011
    INV-8). Canonical ordering (``txn_a_id`` < ``txn_b_id``, D4) +
    ``UNIQUE(txn_a_id, txn_b_id)`` give each pair one representation across both
    statuses. **No backfill** — a fresh table. One atomic unit (FIBR-0011 INV-9):
    with the vault's ``isolation_level=""`` the driver does not implicitly
    ``BEGIN`` around the DDL, so the explicit ``BEGIN`` — the step's first
    statement, ``UPDATE schema_version`` its last — makes it all-or-nothing (a
    mid-step failure leaves a re-openable v7)."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE TABLE transfer_pairs("
            "id INTEGER PRIMARY KEY, "
            "txn_a_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE, "
            "txn_b_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE, "
            "status TEXT NOT NULL, "  # 'confirmed' | 'rejected'
            "created_at TEXT NOT NULL, "
            "UNIQUE(txn_a_id, txn_b_id))"
        )
        conn.execute("UPDATE schema_version SET version = 8")


def _migrate_to_v9(conn: dbapi2.Connection) -> None:
    """v8->v9: add the ``recurring_decisions`` table for FIBR-0142 recurring-money
    detection — one ``CREATE TABLE`` recording each user confirm/dismiss decision
    about a detected recurring group. **Keyed on ``(direction, merchant_key)``, not
    on transaction ids** (unlike ``transfer_pairs``): a recurring decision is about a
    *payee stream*, so it must outlive the specific transactions that formed it — new
    imports add fresh charges under the same key, and a dismissed/confirmed stream
    stays dismissed/confirmed (FIBR-0142 INV-8). Hence **no FK to transactions and no
    cascade** — nothing to clean up when a transaction is deleted. ``UNIQUE(direction,
    merchant_key)`` gives each stream one row across both statuses (upsert target).
    **No backfill** — a fresh table. One atomic unit (FIBR-0142 INV-10): with the
    vault's ``isolation_level=""`` the driver does not implicitly ``BEGIN`` around
    the DDL, so the explicit ``BEGIN`` — the step's first statement, ``UPDATE
    schema_version`` its last — makes it all-or-nothing (a mid-step failure leaves a
    re-openable v8)."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE TABLE recurring_decisions("
            "id INTEGER PRIMARY KEY, "
            "direction TEXT NOT NULL, "  # 'in' | 'out'
            "merchant_key TEXT NOT NULL, "
            "status TEXT NOT NULL, "  # 'confirmed' | 'dismissed'
            "created_at TEXT NOT NULL, "
            "UNIQUE(direction, merchant_key))"
        )
        conn.execute("UPDATE schema_version SET version = 9")


def _migrate_to_v10(conn: dbapi2.Connection) -> None:
    """v9->v10: add the hot-path indexes (FIBR-0098/0071/0026). The schema shipped
    **no** indexes through v9, so every import-dedup probe, category/account count,
    and statement delete was a full table scan — fine at personal scale (design.md
    accepts it), but a multi-year vault degrades. Five indexes flatten the named
    hot queries:

    * ``transactions(account_id, occurred_on, amount_minor)`` — the import-dedup
      ``existing_for`` probe (one lookup per distinct (date, amount) bucket per
      import). Its leftmost ``account_id`` prefix ALSO serves ``count_for_account``,
      so a standalone ``account_id`` index would be redundant (omitted, D-simplicity).
    * ``transactions(occurred_on)`` — the ``list_all`` ``ORDER BY occurred_on`` and
      date-range filters (NOT covered by the composite: ``occurred_on`` is not its
      leftmost column).
    * ``transactions(category_id)`` — ``count_for_category`` + the
      ``clear_category_for`` reset in the category-delete blast radius.
    * ``transactions(statement_period_id)`` — ``delete_for_statement`` /
      ``reassign_account``.
    * ``categorization_rules(category_id)`` — the rules half of the category-delete
      count + delete.

    A pure-DDL step: indexes touch no row data, so there is no backfill. Still one
    atomic unit (tests/features/db_performance/spec.md INV-1): with the vault's
    ``isolation_level=""`` the driver does not implicitly ``BEGIN`` around the DDL,
    so the explicit ``BEGIN`` — the step's first statement, ``UPDATE
    schema_version`` its last — makes it all-or-nothing (a mid-build failure leaves
    a re-openable v9 with no partial indexes)."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE INDEX idx_transactions_account_date_amount "
            "ON transactions(account_id, occurred_on, amount_minor)"
        )
        conn.execute(
            "CREATE INDEX idx_transactions_occurred_on ON transactions(occurred_on)"
        )
        conn.execute(
            "CREATE INDEX idx_transactions_category_id ON transactions(category_id)"
        )
        conn.execute(
            "CREATE INDEX idx_transactions_statement_period_id "
            "ON transactions(statement_period_id)"
        )
        conn.execute(
            "CREATE INDEX idx_categorization_rules_category_id "
            "ON categorization_rules(category_id)"
        )
        conn.execute("UPDATE schema_version SET version = 10")


def _migrate_to_v11(conn: dbapi2.Connection) -> None:
    """v10->v11: add the **nullable** ``statement_periods.closing_balance_minor``
    column for FIBR-0171's cash-flow forecast anchor. Every bank statement prints a
    closing balance; the importers already parse it (Standard Bank computes it for
    its completeness checksum, then discarded it) — this column persists it so the
    forecast can anchor to a real, current balance. A nullable ``ADD COLUMN`` is an
    **in-place** change (SQLite backfills every existing row with ``NULL``) — no
    table rebuild. **No backfill** is possible: historical statements' balances were
    discarded at import and are gone; only statements imported *after* this ships (or
    re-imported) populate the column, so old rows stay ``NULL`` and contribute
    nothing to the anchor. Idempotency comes from **version-gating** —
    ``run_migrations`` calls this only for a vault at exactly v10 (``range(current+1,
    LATEST+1)``), so the bare ``ALTER`` runs once and is never replayed (it is not
    replay-safe on its own).
    One atomic unit (FIBR-0171 INV-9): with the vault's ``isolation_level=""`` the
    driver does not implicitly ``BEGIN`` around the DDL, so the explicit ``BEGIN`` —
    the step's first statement, ``UPDATE schema_version`` its last — makes it
    all-or-nothing (a mid-step failure leaves a re-openable v10)."""
    with owned_transaction(conn):
        conn.execute(
            "ALTER TABLE statement_periods ADD COLUMN closing_balance_minor INTEGER"
        )
        conn.execute("UPDATE schema_version SET version = 11")


def _migrate_to_v12(conn: dbapi2.Connection) -> None:
    """v11->v12: add the ``alert_dismissals`` table for FIBR-0172 spending alerts —
    one ``CREATE TABLE`` recording each dismissed alert's opaque stable identity.
    **Keyed on ``alert_key`` alone** (unlike ``recurring_decisions``'s ``(direction,
    merchant_key)``): each kind's key already encodes the right dismissal scope
    (new-recurring per stream, spike per-month, missed-debit per-occurrence — D5), so
    the single ``UNIQUE(alert_key)`` gives each dismissal one row and is the upsert
    conflict target. Hence **no FK to transactions and no cascade** — a dismissal
    follows the *thing*, not a specific txn, and nothing needs cleanup when a
    transaction is deleted. **No backfill** — a fresh table. One atomic unit: with the
    vault's ``isolation_level=""`` the driver does not implicitly ``BEGIN`` around the
    DDL, so the explicit ``BEGIN`` — the step's first statement, ``UPDATE
    schema_version`` its last — makes it all-or-nothing (a mid-step failure leaves a
    re-openable v11)."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE TABLE alert_dismissals("
            "id INTEGER PRIMARY KEY, "
            "alert_key TEXT NOT NULL UNIQUE, "
            "created_at TEXT NOT NULL)"
        )
        conn.execute("UPDATE schema_version SET version = 12")


def _migrate_to_v13(conn: dbapi2.Connection) -> None:
    """v12->v13: add the **nullable** ``accounts.account_number`` and
    ``accounts.note`` columns for FIBR-0193 — two optional reference fields the
    Accounts screen renders and edits from FIBR-0113 on. Both are plain nullable
    ``ADD COLUMN``s, so the change is **in-place** (SQLite backfills every
    existing row with ``NULL``) — no table rebuild, no FK churn. **No backfill**
    is possible or wanted: the data has never been collected, so ``NULL`` = "the
    user has not filled this in", which is exactly right for every existing and
    new account. Neither column is length-capped: nothing downstream parses,
    indexes, matches or aggregates either field (§ 4.1). Idempotency comes from
    **version-gating** — ``run_migrations`` calls this only for a vault at
    exactly v12 (``range(current+1, LATEST+1)``), so the bare ``ALTER``s run once
    and are never replayed (they are not replay-safe on their own).
    One atomic unit: with the vault's ``isolation_level=""`` the driver does not
    implicitly ``BEGIN`` around the DDL, so the explicit ``BEGIN`` — the step's
    first statement, ``UPDATE schema_version`` its last — makes it all-or-nothing
    (a failure between the two ``ALTER``s leaves a re-openable v12 with
    **neither** column added)."""
    with owned_transaction(conn):
        conn.execute("ALTER TABLE accounts ADD COLUMN account_number TEXT")
        conn.execute("ALTER TABLE accounts ADD COLUMN note TEXT")
        conn.execute("UPDATE schema_version SET version = 13")


def _migrate_to_v14(conn: dbapi2.Connection) -> None:
    """v13 -> v14: index ``transactions(amount_minor, occurred_on)`` for the
    transfer-candidate self-join.

    That join matches equal-magnitude opposite-sign rows across accounts within a
    day window, and no existing index serves it: the v10 composite leads with
    ``account_id``, so an equality on ``amount_minor`` alone cannot seek it.
    Measured with ``EXPLAIN QUERY PLAN`` -- SQLite fell back to building an
    AUTOMATIC PARTIAL COVERING INDEX, i.e. a transient index over the whole table
    on every call, on a tab the user opens routinely (FIBR-0327).

    ``occurred_on`` second, so the seek on the amount continues straight into the
    window range once ``candidate_pairs`` stopped hiding that column inside
    ``julianday()``.

    A pure-DDL step like ``_migrate_to_v10``: indexes touch no row data, so there
    is no backfill. Still one atomic unit -- with the vault's
    ``isolation_level=""`` the driver opens no implicit transaction around DDL,
    so the explicit ``BEGIN`` is the step's first statement and
    ``UPDATE schema_version`` its last."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE INDEX idx_transactions_amount_date "
            "ON transactions(amount_minor, occurred_on)"
        )
        conn.execute("UPDATE schema_version SET version = 14")


def _migrate_to_v15(conn: dbapi2.Connection) -> None:
    """v14 -> v15: index ``transfer_pairs(txn_b_id)``.

    Both columns reference ``transactions(id)`` with ``ON DELETE CASCADE``, and
    SQLite does not index a foreign key. ``txn_a_id`` leads the
    ``UNIQUE(txn_a_id, txn_b_id)`` index, so only ``txn_b_id`` lacked one. So
    every "already in a confirmed pair?" check scanned the table: twice per
    candidate row in ``candidate_pairs``, once in ``is_confirmed``, and once
    per deleted row in a statement delete's cascade (FIBR-0147).

    Pure DDL, like ``_migrate_to_v14``: no backfill, one atomic unit."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE INDEX idx_transfer_pairs_txn_b_id ON transfer_pairs(txn_b_id)"
        )
        conn.execute("UPDATE schema_version SET version = 15")


# The rows a Standard Bank Home Loan (Family B) import left behind. The vault
# records no parser per row, so this selects by what only that import leaves: a
# `home_loan` account (the type the create-account dialog presets for Family B),
# a PDF statement (not CSV or OFX), and a stored closing (which the generic PDF
# path never records). FIBR-0467 § 4.3 gives each condition's reason.
_FAMILY_B_ROWS_SQL = (
    "SELECT t.id FROM transactions t "
    "JOIN accounts a ON a.id = t.account_id "
    "JOIN statement_periods p ON p.id = t.statement_period_id "
    "WHERE a.type = 'home_loan' "
    "  AND lower(p.source_filename) LIKE '%.pdf' "
    "  AND p.closing_balance_minor IS NOT NULL"
)


def _migrate_to_v16(conn: dbapi2.Connection) -> bool:
    """v15 -> v16: store Home Loan rows as money in / money out (FIBR-0467).

    Before 1.1.0 the Family B parser stored each row as the change in the amount
    OWED, so a repayment was negative and a fee positive. This negates those
    rows once. It then deletes each confirmed transfer pair the negation left
    same-signed: transfer detection picks a pair's "From" leg by sign, so such a
    pair would display wrongly. Both its rows return to the totals and to the
    suggestions. A rejected pair stays; it only hides one suggestion.

    Data-only, one atomic unit like every sibling step. Returns whether it ran.

    **The only step that re-reads the version under the write lock.** Every
    other step's DDL fails loudly if a second connection already ran it, but
    negating twice succeeds and silently undoes the fix. ``run_migrations``
    reads the version outside any lock, so two unlocks racing past a failed
    single-instance guard could both start here."""
    # The f-strings splice in only the module constant above; no input reaches them.
    rows = _FAMILY_B_ROWS_SQL
    with owned_transaction(conn, immediate=True):
        (version,) = conn.execute("SELECT version FROM schema_version").fetchone()
        if version >= 16:
            return False
        conn.execute(
            f"UPDATE transactions SET amount_minor = -amount_minor WHERE id IN ({rows})"  # nosec B608
        )
        conn.execute(
            "DELETE FROM transfer_pairs WHERE status = 'confirmed' AND id IN ("
            "  SELECT tp.id FROM transfer_pairs tp "
            "  JOIN transactions a ON a.id = tp.txn_a_id "
            "  JOIN transactions b ON b.id = tp.txn_b_id "
            "  WHERE a.amount_minor <> -b.amount_minor "
            f"   AND (a.id IN ({rows}) OR b.id IN ({rows})))"  # nosec B608
        )
        conn.execute("UPDATE schema_version SET version = 16")
    return True


def _migrate_to_v17(conn: dbapi2.Connection) -> None:
    """v16 -> v17: ``imported_files``, one row per file imported into a
    statement (FIBR-0088).

    ``file_sha256`` is the SHA-256 of the file's bytes as read from disk, so the
    import wizard can recognise a file picked again before it parses it. A table
    rather than a column on ``statement_periods``: ``commit_import`` reuses an
    existing span's row, so one period can carry several files. The rows cascade
    with their period, so deleting a statement forgets its files.

    Pure DDL with no backfill -- an older import's file was never kept, so its
    fingerprint cannot be computed. One atomic unit like every sibling step."""
    with owned_transaction(conn):
        conn.execute(
            "CREATE TABLE imported_files("
            "id INTEGER PRIMARY KEY, "
            "statement_period_id INTEGER NOT NULL "
            "REFERENCES statement_periods(id) ON DELETE CASCADE, "
            "file_sha256 TEXT NOT NULL, "
            "imported_at TEXT NOT NULL, "
            "UNIQUE(statement_period_id, file_sha256))"
        )
        conn.execute(
            "CREATE INDEX idx_imported_files_sha256 ON imported_files(file_sha256)"
        )
        conn.execute("UPDATE schema_version SET version = 17")


def _migrate_to_v18(conn: dbapi2.Connection) -> None:
    """v17 -> v18: the nullable ``accounts.bank`` column (FIBR-0283).

    No default and no backfill: a bank guessed from an account number is the
    signal FIBR-0283 removes, so every existing account reads NULL ("not
    recorded"). One atomic unit like every sibling step."""
    with owned_transaction(conn):
        conn.execute("ALTER TABLE accounts ADD COLUMN bank TEXT")
        conn.execute("UPDATE schema_version SET version = 18")


def _migrate_to_v19(conn: dbapi2.Connection) -> None:
    """v18 -> v19: the ``accounts.currency`` column (FIBR-0087).

    Nullable because ``ADD COLUMN`` cannot add ``NOT NULL`` without a constant
    default, and the base currency is not a constant. Every existing row is
    backfilled from ``settings.base_currency``, so a stored value never depends
    on the base currency staying fixed. ``Vault.create`` writes that setting
    before migrating, so a new vault's Default account is backfilled too."""
    with owned_transaction(conn):
        conn.execute("ALTER TABLE accounts ADD COLUMN currency TEXT")
        conn.execute(
            "UPDATE accounts SET currency = "
            "(SELECT value FROM settings WHERE key = 'base_currency')"
        )
        conn.execute("UPDATE schema_version SET version = 19")


_MIGRATIONS: dict[int, Callable[[dbapi2.Connection], bool | None]] = {
    2: _migrate_to_v2,
    3: _migrate_to_v3,
    4: _migrate_to_v4,
    5: _migrate_to_v5,
    6: _migrate_to_v6,
    7: _migrate_to_v7,
    8: _migrate_to_v8,
    9: _migrate_to_v9,
    10: _migrate_to_v10,
    11: _migrate_to_v11,
    12: _migrate_to_v12,
    13: _migrate_to_v13,
    14: _migrate_to_v14,
    15: _migrate_to_v15,
    16: _migrate_to_v16,
    17: _migrate_to_v17,
    18: _migrate_to_v18,
    19: _migrate_to_v19,
}
