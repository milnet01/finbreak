"""Plain record types (coding.md § 5.1 — dataclasses for records).

``KdfParams`` mirrors the plaintext KDF sidecar field-for-field, except its
``salt`` (bytes) serialises as the hex string ``salt_hex`` (JSON has no bytes
type). ``Transaction`` is one row of the ``transactions`` table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum

# Sidecar schema version. Bumped only when the on-disk KDF record layout changes.
FORMAT_VERSION = 1

# The VAULT SIDECAR's own version, under its own `sidecar_version` field
# (FIBR-0019 § 4.4). Deliberately SEPARATE from FORMAT_VERSION above, which is
# the shared *params record* version `to_sidecar_dict()` stamps and
# `BackupService` writes into a `.fbk`'s params.json: bumping that one to 2
# would stamp `format_version: 2` on a FLAT record and break every `.fbk`
# restore. The two names also stop `validate_params`' first check —
# `format_version != FORMAT_VERSION` — from refusing every v2 vault.
SIDECAR_VERSION = 2


class AccountType(StrEnum):
    """The closed set of account types (FIBR-0005 INV-2). The ``.value`` is the
    stored, non-translated token; display labels are a separate UI concern."""

    CURRENT = "current"
    SAVINGS = "savings"
    CREDIT_CARD = "credit_card"
    PERSONAL_LOAN = "personal_loan"
    HOME_LOAN = "home_loan"
    INVESTMENT = "investment"
    OTHER = "other"


# The KDF cost fields a sidecar records, by their name both in it and on
# ``KdfParams`` and ``VaultSidecar``. ``keywrap.slot_aad`` names its own four:
# that text is authenticated into every wrapped key, so it must never follow a
# change here.
KDF_COST_FIELDS = ("memory_kib", "time_cost", "parallelism", "key_len", "salt_len")


@dataclass
class KdfParams:
    format_version: int
    memory_kib: int
    time_cost: int
    parallelism: int
    key_len: int
    salt_len: int
    salt: bytes

    def to_sidecar_dict(self) -> dict[str, int | str]:
        """The flat JSON object written to the sidecar — ``salt`` → ``salt_hex``."""
        return {
            "format_version": self.format_version,
            **{name: getattr(self, name) for name in KDF_COST_FIELDS},
            "salt_hex": self.salt.hex(),
        }


@dataclass
class Account:
    """One row of the ``accounts`` table. ``account_number`` / ``note``
    (appended after ``created_at`` at v13, FIBR-0193) and ``bank`` (v18,
    FIBR-0283) and ``currency`` (v19, FIBR-0087) are optional fields; both read
    paths name all eight columns in
    this order so ``Account(*row)`` stays aligned. The defaults keep the
    four-argument positional literals outside the repository working (the
    precedent is ``ParseResult.closing_balance_minor``, FIBR-0171 D4) — they also
    absorb an un-widened SELECT, which is why INV-3 asserts round-tripped
    *values* rather than merely that construction succeeds."""

    id: int
    name: str
    type: str
    created_at: str
    account_number: str | None = None
    note: str | None = None
    # v18 (FIBR-0283): the bank holding the account, free text; NULL when
    # not recorded. Appended last for the same positional reason as above.
    bank: str | None = None
    # v19 (FIBR-0087): the account's ISO currency code. Read it through
    # ``services.currency.account_currency``, which maps NULL or blank to the
    # vault's base currency. Appended last for the same positional reason.
    currency: str | None = None


class CategorySource(StrEnum):
    """How a transaction's category was set (FIBR-0010/0139). ``MANUAL`` is frozen —
    the rule engine never touches it; ``RULE`` was set by a user rule and ``LIBRARY``
    by the built-in category library (FIBR-0139), both recomputed on every apply
    (rule beats library, INV-2). A ``None`` source is a never-touched auto row. The
    ``.value`` is the stored, non-translated token; ``category_source`` is free-text
    ``TEXT`` (v7, no ``CHECK``), so ``'library'`` needs no migration."""

    RULE = "rule"
    MANUAL = "manual"
    LIBRARY = "library"


class NegativeStyle(StrEnum):
    """How the Amount column renders a negative (FIBR-0105). The ``.value`` is the
    stored, non-translated token in the vault ``settings`` table.

    A StrEnum because every other closed token set in this codebase is one
    (FIBR-0216) — this was the tenth, and the only one compared as a bare
    ``== "brackets"`` string literal, so a typo at any call site silently fell
    through to the minus branch instead of failing.  Being a ``StrEnum`` keeps it
    byte-compatible with the values already in every existing vault."""

    MINUS = "minus"
    BRACKETS = "brackets"


@dataclass
class Transaction:
    """One row of the ``transactions`` table. ``category_id`` / ``category_source``
    (appended after ``created_at`` at v7, FIBR-0010) are the category link. Every
    ``TransactionRepository`` read that builds ``Transaction(*row)`` (``list_all``,
    ``list_between``, ``by_ids``) must select all eight columns in this order.
    ``category_source`` is a ``CategorySource`` token or ``None``."""

    id: int
    account_id: int
    occurred_on: str
    amount_minor: int
    description: str
    created_at: str
    category_id: int | None
    category_source: str | None


@dataclass
class CategorizationRule:
    """One auto-categorisation rule (FIBR-0010): ``pattern`` (a text substring,
    normalised via ``normalise_text``) → ``category_id`` (a leaf), ordered by
    ascending ``priority`` (then ``id``) for first-match. The repository SELECT
    shares this field order so ``CategorizationRule(*row)`` stays aligned."""

    id: int
    pattern: str
    category_id: int
    priority: int
    created_at: str


class CategoryKind(StrEnum):
    """The two Type roots of the category tree (FIBR-0006 INV-2). The ``.value``
    is the stored, non-translated token carried on the root rows only; display
    labels ("Income" / "Expenditure") are a separate UI concern."""

    INCOME = "income"
    EXPENDITURE = "expenditure"


@dataclass
class ColumnMapping:
    """The mapping recipe that turns a bank's CSV columns into transaction fields
    (FIBR-0007). ``save_profile`` / ``CsvImporter.parse`` take one of these — the
    seven mapping fields only, so an unsaved wizard mapping parses identically to
    a persisted profile. Exactly one amount style is populated: ``amount_column``
    set (single signed column) **or** ``debit_column`` + ``credit_column`` set
    (the pair); the unused style's columns are ``None`` (checks test ``is not
    None``). ``invert_amount`` negates a single amount column (some banks print
    money-out as a positive figure); it is ignored for the debit/credit style."""

    date_column: str
    description_column: str
    amount_column: str | None
    debit_column: str | None
    credit_column: str | None
    date_format: str
    invert_amount: bool


@dataclass
class TransactionDraft:
    """One normalised, not-yet-saved import row (the glossary "Draft"). The
    date/debit/credit direction is carried **in** the signed ``amount_minor``,
    not a separate field; ``row_number`` (1-based over the data rows) lets the
    preview interleave drafts and errors back into file order, and is dropped
    when the draft is deduped and written as a ``Transaction``."""

    row_number: int
    occurred_on: str
    amount_minor: int
    description: str


@dataclass
class OfxAccountInfo:
    """The per-statement summary an OFX file surfaces (FIBR-0008 D8). Both fields
    come straight from the ofxparse ``Account``; ``account_type`` is ``""`` for a
    credit-card statement (``<CCSTMTRS>``), so the wizard's chooser falls back to
    the id alone. Not persisted — it only labels the statement chooser."""

    account_id: str
    account_type: str


@dataclass
class ImportProfile:
    """One saved bank layout (FIBR-0007). ``signature`` is the exact header
    fingerprint (the match key, ``UNIQUE`` at the DB). Exactly one amount style
    is populated (validated at the service layer). The repository ``SELECT`` and
    this field order share ``id, name, signature, date_column,
    description_column, amount_column, debit_column, credit_column, date_format,
    invert_amount, created_at`` so ``ImportProfile(*row)`` stays aligned."""

    id: int
    name: str
    signature: str
    date_column: str
    description_column: str
    amount_column: str | None
    debit_column: str | None
    credit_column: str | None
    date_format: str
    invert_amount: int
    created_at: str

    def column_mapping(self) -> ColumnMapping:
        """The ``ColumnMapping`` recipe carried by this profile (for parse/preview)."""
        return ColumnMapping(
            date_column=self.date_column,
            description_column=self.description_column,
            amount_column=self.amount_column,
            debit_column=self.debit_column,
            credit_column=self.credit_column,
            date_format=self.date_format,
            invert_amount=bool(self.invert_amount),
        )


@dataclass
class StatementPeriod:
    """One import's coverage-period record (FIBR-0007 D8). The repository
    ``SELECT`` and this field order share ``id, account_id, period_start,
    period_end, source_filename, imported_at`` so ``StatementPeriod(*row)`` stays
    aligned. ``period_*`` are ISO-8601 dates; ``imported_at`` a UTC timestamp.
    ``closing_balance_minor`` (appended **last** at v11, FIBR-0171) is the
    statement's persisted closing balance in signed integer minor units — the
    forecast anchor — or ``None`` for a statement that printed none (Savings) or was
    imported before v11 / from a CSV with no balance column."""

    id: int
    account_id: int
    period_start: str
    period_end: str
    source_filename: str | None
    imported_at: str
    closing_balance_minor: int | None = None


@dataclass(frozen=True)
class PriorImport:
    """The most recent earlier import of one file (FIBR-0088): the account and
    period it went into, read at query time so a renamed account shows its
    current name. ``period_*`` are ISO dates; ``imported_at`` is the UTC
    timestamp of this file's latest import; ``statement_count`` is how many
    statements the file was imported into."""

    account_name: str
    period_start: str
    period_end: str
    imported_at: str
    statement_count: int


@dataclass
class StatementRow:
    """One row of the Statements tab (FIBR-0052 INV-7) — a **view** row, distinct
    from the persistence ``StatementPeriod``: it carries the joined account
    ``name`` and the derived count of transactions currently linked to the
    statement (``statement_period_id = id``), which ``StatementService`` assembles
    with a ``LEFT JOIN`` + ``COUNT`` so a zero-linked statement still appears with
    ``transaction_count`` 0. Not persisted; not a table row."""

    id: int
    account_name: str
    account_id: int
    period_start: str
    period_end: str
    source_filename: str | None
    imported_at: str
    transaction_count: int


@dataclass
class Category:
    """One node of the self-referential ``categories`` tree. ``parent_id`` is
    ``None`` for the two Type roots; ``kind`` is a ``CategoryKind`` token on the
    roots only, ``None`` on every descendant (FIBR-0006). The repository
    ``SELECT`` and this field order share ``id, parent_id, name, kind,
    created_at`` so ``Category(*row)`` stays aligned — ``id`` and ``parent_id``
    are adjacent ``int`` columns, so a swap would compile but corrupt."""

    id: int
    parent_id: int | None
    name: str
    kind: str | None
    created_at: str


class TransferStatus(StrEnum):
    """The two decisions a user can record about a candidate transfer pair
    (FIBR-0011). The ``.value`` is the stored, non-translated token in
    ``transfer_pairs.status``; ``CONFIRMED`` excludes the pair from totals,
    ``REJECTED`` merely remembers the dismissal so it is never re-offered."""

    CONFIRMED = "confirmed"
    REJECTED = "rejected"


@dataclass
class TransferPair:
    """One row of the ``transfer_pairs`` table (FIBR-0011): an ordered transaction
    pair (canonical ``txn_a_id`` < ``txn_b_id``, D4) plus its decision. The
    repository ``SELECT`` shares this field order so ``TransferPair(*row)`` stays
    aligned. Direction (which side is debit/credit) is not stored — it is recovered
    from each transaction's sign at read time."""

    id: int
    txn_a_id: int
    txn_b_id: int
    status: str
    created_at: str


@dataclass
class TransferCandidate:
    """A suggested (not-yet-decided) transfer: the two matched rows named by
    direction — ``debit`` (the negative side, money out) and ``credit`` (the
    positive side, money in) — plus the shared positive ``display_amount`` and the
    debit's / credit's account names (``from_account`` / ``to_account``). Field
    order pinned so the widget + tests can't diverge (FIBR-0011 Deliverable 1)."""

    debit: Transaction
    credit: Transaction
    display_amount: Decimal
    from_account: str
    to_account: str
    # Both accounts' one currency (FIBR-0087 INV-11).
    currency: str


@dataclass
class ConfirmedTransfer:
    """A confirmed transfer for the tab's Confirmed table + Unlink: the
    ``TransferCandidate`` shape plus the ``pair_id`` Unlink deletes by. Field order
    pinned (FIBR-0011 Deliverable 1)."""

    pair_id: int
    debit: Transaction
    credit: Transaction
    display_amount: Decimal
    from_account: str
    to_account: str
    # The debit account's currency (FIBR-0087 INV-11).
    currency: str


@dataclass
class Summary:
    """The dashboard's income-vs-spending tiles (FIBR-0012 D5). All three are
    display ``Decimal``s (positive magnitudes for income/expenditure; ``net`` may
    be negative). Computed on integer ``amount_minor``; only these final values
    cross to ``Decimal`` (INV-13). Field order pinned so the widget + tests agree."""

    income: Decimal
    expenditure: Decimal
    net: Decimal


@dataclass
class CategorySpend:
    """One category-donut slice (FIBR-0012 D5): a positive spending magnitude.
    ``category_id is None`` marks the synthetic **Uncategorised** bucket, so the UI
    identifies it by **id, not the display name** — a real leaf a user names
    "Uncategorised" stays a distinct slice (INV-5). For the ``None`` bucket
    ``name`` is ``""`` (a non-displayed sentinel); the UI renders its label via
    ``tr("Uncategorised")`` (a non-``QObject`` service can't translate, INV-12).
    Real categories carry their stored leaf name, shown as-is."""

    category_id: int | None
    name: str
    amount: Decimal


@dataclass
class MonthlyTotal:
    """One trend-chart month (FIBR-0012 D5). ``label`` is the display month tag
    (e.g. ``"2026-06"``; the axis renders it — formatting is a UI concern, not
    stored). ``income`` / ``expenditure`` are positive display magnitudes."""

    label: str
    income: Decimal
    expenditure: Decimal


@dataclass(frozen=True)
class DrillNode:
    """One node of the expandable dashboard drill-down (FIBR-0138 D2). A single
    recursive shape renders every level — a top branch (Income / Spending /
    Transfers), a category, a merchant, an account pair, or an individual
    transaction leaf — so the tree needs no per-level type zoo. ``amount`` is a
    summed **positive** display magnitude (integer ``amount_minor`` throughout,
    INV-8); ``count`` is a real row count, ``0`` only for an empty top branch; the
    grouping decides *which* node a row sits under, never a total (INV-1). Frozen +
    ``children`` a ``tuple`` so the model is immutable; it carries **no** id — the
    INV-7 sort runs at build time, before construction — and no colour (the UI
    threads that down the recursion). Frozen-friendly, hashable, testable."""

    label: str
    amount: Decimal
    count: int
    children: tuple[DrillNode, ...]


@dataclass(frozen=True)
class DrillLabels:
    """The five ``tr()``-ed fixed strings the drill-down's *service-built* labels
    need (FIBR-0138 D2/INV-9). Because ``ReportingService`` is not a ``QObject`` it
    cannot translate, so the ``QObject`` caller passes these in — the exact
    ``build_donut_chart(spending, tr("Uncategorised"), tr("Other"))`` precedent.
    Every other label (a category / merchant / account name, a date) is data, not a
    translated string."""

    income: str
    spending: str
    transfers: str
    uncategorised: str
    # A transfer pair's label, filled with the two account names: a template rather
    # than a fixed arrow so a translation can reorder or mirror it (FIBR-0391).
    transfer_pair: str


class Direction(StrEnum):
    """Money direction of a recurring group (FIBR-0142 D12). The ``.value`` is the
    stored, non-translated ASCII token; display labels are a separate UI concern."""

    IN = "in"
    OUT = "out"


class Cadence(StrEnum):
    """The closed set of detected recurrence cadences (FIBR-0142 D6/D12). The
    ``.value`` is a stable ASCII token, never the translated display text."""

    WEEKLY = "weekly"
    FORTNIGHTLY = "fortnightly"
    MONTHLY = "monthly"
    YEARLY = "yearly"


@dataclass
class RecurringItem:
    """One detected recurring arrangement (FIBR-0142). Field order pinned so the
    widget + tests can't diverge. ``amount`` is the representative (``median_low``)
    magnitude as a display ``Decimal``; ``monthly_equivalent`` is it normalised to
    per-month by cadence (D8). ``merchant`` is the earliest member's cleaned name;
    ``merchant_key`` the ``text.merchant_key`` group key."""

    merchant: str
    merchant_key: str
    direction: Direction
    cadence: Cadence
    amount: Decimal
    monthly_equivalent: Decimal
    occurrences: int
    first_seen: date
    last_seen: date
    next_expected: date
    txn_ids: tuple[int, ...]
    # The day of the month a month-cadence item aims at, which differs from
    # last_seen.day when last_seen was clamped (Feb 28 for a 31st debit order).
    # 0 means "last_seen.day"; the detector always sets it.
    day_of_month: int = 0
    # The currency of the accounts the item was detected in (FIBR-0087 INV-8).
    # Keyword-only because day_of_month above has a default.
    currency: str = field(kw_only=True)


class ForecastMode(StrEnum):
    """Whether the cash-flow forecast (FIBR-0171) projects a real balance or an
    honest net change. ``ANCHORED`` — at least one account has a persisted closing
    balance, so the line starts from a real brought-current balance; ``NET_FLOW`` —
    no account has one, so the line starts at 0 and is framed as a projected
    *change*, never a fabricated balance. A single vault-wide switch (INV-2)."""

    ANCHORED = "anchored"
    NET_FLOW = "net_flow"


@dataclass
class AnchorSource:
    """One contributing account's provenance for the forecast anchor (FIBR-0171 D10).
    The starting figure is the sum over these of ``current_balance_minor`` =
    ``statement_balance_minor`` + the transactions rolled in since ``as_of``. Field
    order pinned. Empty list in ``NET_FLOW`` mode. All money is signed integer minor
    units; the vault has one ``minor_unit_exponent`` so these never mix scales."""

    account_id: int
    account_name: str
    statement_balance_minor: int
    as_of: date  # the source statement's period_end
    since_txn_count: int
    current_balance_minor: int


@dataclass
class ForecastEvent:
    """One projected recurring occurrence in the forecast window (FIBR-0171 D6). Field
    order pinned. ``amount_minor`` is **signed** (``+`` for IN, ``-`` for OUT) and is
    authoritative for the INV-1 sum; ``direction`` is carried for display/colour and
    must agree with the sign (INV-5). ``running_after_minor`` is the running balance
    after applying this event, in the merged stable-sorted event order."""

    on: date
    merchant: str
    direction: Direction
    amount_minor: int
    running_after_minor: int


@dataclass
class ForecastPoint:
    """One vertex of the projected-balance step line (FIBR-0171 D6): the start point,
    one after each event, and a terminal point at the horizon. ``len(points) == 2 +
    len(events)`` (INV-13)."""

    on: date
    balance_minor: int


@dataclass
class Forecast:
    """The cash-flow projection result (FIBR-0171 D6). ``start_minor`` is the anchor
    (0 in ``NET_FLOW``); ``end_minor == start_minor + Σ event.amount_minor`` (INV-1).
    ``points`` is the step line to ``horizon`` (inclusive); ``anchor_sources`` the
    per-account provenance (empty in ``NET_FLOW``). Field order pinned."""

    mode: ForecastMode
    start_minor: int
    end_minor: int
    horizon: date
    points: list[ForecastPoint]
    events: list[ForecastEvent]
    anchor_sources: list[AnchorSource]


@dataclass
class RecurringSummary:
    """Monthly-equivalent recurring totals for the Home (FIBR-0143) dashboard
    card: the sum of confirmed items' ``monthly_equivalent`` per direction, plus
    ``net = monthly_in - monthly_out`` (FIBR-0142 D8). Field order pinned."""

    monthly_in: Decimal
    monthly_out: Decimal
    net: Decimal


class ReconciliationStatus(StrEnum):
    """The health of one account's cross-statement balance reconciliation
    (FIBR-0177 D4). The ``.value`` is a stable ASCII token, never translated
    display text. ``RECONCILED`` — an asset account (≥2 balance-bearing statements)
    whose every consecutive pair bridges exactly; ``OFF`` — ≥1 pair fails;
    ``NOT_ENOUGH_DATA`` — an asset account with < 2 balance-bearing statements
    (nothing to bridge — never an error); ``NOT_SUPPORTED`` — a type outside
    {current, savings} (D1), assigned by the service, never by the pure core."""

    RECONCILED = "reconciled"
    OFF = "off"
    NOT_ENOUGH_DATA = "not_enough_data"
    NOT_SUPPORTED = "not_supported"


@dataclass
class AccountReconciliation:
    """One account's reconciliation rollup (FIBR-0177 D5). Computed, never stored,
    so field order is pinned for the widget + tests, not a SELECT. ``discrepancy_minor``
    is the signed **net** ``Σ(actual − expected)`` over all consecutive pairs (0 when
    reconciled), where ``expected = C_prev + bridge_sum`` and ``actual = C_curr``;
    ``off_pair_count`` counts the pairs with a non-zero diff; ``checked_pair_count``
    is ``max(0, nodes − 1)`` (never ``−1``). For any status with no pairs to examine
    — ``NOT_ENOUGH_DATA`` / ``NOT_SUPPORTED`` — all three int fields are ``0``."""

    account_id: int
    status: ReconciliationStatus
    discrepancy_minor: int
    off_pair_count: int
    checked_pair_count: int


class AlertKind(StrEnum):
    """The three spending-alert kinds (FIBR-0172 D1). The ``.value`` is the stable
    ASCII token embedded in each alert's dismissal ``key`` (never translated); the
    UI switches on the enum member to build the display string (D9/FIBR-0138)."""

    NEW_RECURRING = "new_recurring"
    CATEGORY_SPIKE = "category_spike"
    MISSED_DEBIT = "missed_debit"


@dataclass
class SpendingAlert:
    """One dashboard spending alert (FIBR-0172 § 3). Field order pinned (repo
    convention). All money is a **positive magnitude** integer in minor units — the
    UI owns sign/format (INV-15). ``key`` is the opaque stable dismissal identity
    (D5); ``baseline_minor`` / ``on`` are the only kind-specific fields — a category
    spike carries its rolling-average spend in ``baseline_minor`` (0 for a/c) and a
    missed debit carries the due date in ``on`` (``None`` for a/b). The view switches
    on ``kind`` to render."""

    kind: AlertKind
    key: str
    label: str
    amount_minor: int
    baseline_minor: int
    on: date | None
    # The currency of the accounts the alert was computed over (FIBR-0087 INV-9).
    currency: str


class MonthVerdict(StrEnum):
    """What the plain-English month summary says a month did (FIBR-0231 § 4.6).
    ``NORMAL`` is a real verdict, not an absence: an unremarkable month collapses
    to one short sentence rather than to silence."""

    HIGHER = "higher"
    LOWER = "lower"
    NORMAL = "normal"


@dataclass(frozen=True)
class MonthCause:
    """The merchant family a HIGHER month's movement is attributed to
    (FIBR-0231 § 4.6). The unit is a **family**, never a row, and the quantity is
    its **excess over its own baseline** — a routine bill present in every
    baseline month has an excess of 0 and so explains nothing (§ 2.2).

    ``excess_minor`` is deliberately the only figure carried: it is what the gate
    tested, what slot 3 removes and what slot 2 prints. The family's *gross*
    spend in M is a different and, for a family with real baseline spend, false
    number to print ("R1,900 more than usual" when the excess is R1,500).
    ``name`` is carried at FULL length — the 40-character display truncation is
    the strip's (INV-12)."""

    merchant_key: str
    name: str
    excess_minor: int


@dataclass(frozen=True)
class MonthSummary:
    """The facts behind the Home month-summary strip (FIBR-0231 § 4.7).

    **Facts, never prose** — an enum verdict, integers and booleans. The only
    ``str``s are ``month`` (``"YYYY-MM"``) and ``MonthCause.name``, which is
    derived from the user's own transaction text. Every sentence is assembled in
    ``ui.month_summary``, where ``tr()`` exists (INV-12).

    ``exponent`` rides along so the strip can format without a vault handle;
    ``show_year`` is computed by the service, which already has ``today``.
    ``residual_minor`` is ``None`` **iff no correction sentence is warranted** —
    no cause, or a residual below the materiality floor — so
    ``residual_minor is not None`` is the strip's render condition and the strip
    evaluates no threshold of its own (§ 4.6)."""

    month: str
    partial: bool
    days: int
    exponent: int
    show_year: bool
    verdict: MonthVerdict
    spend_minor: int
    baseline_minor: int
    movement_minor: int
    cause: MonthCause | None
    residual_minor: int | None
