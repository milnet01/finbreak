"""Shared importer value objects (FIBR-0008 D12).

``ParseResult`` and ``RowError`` are the uniform output every importer produces —
design.md's ``parse(source) -> ParseResult`` interface. They live here (not in
``csv_importer``) so ``csv_importer``, ``ofx_importer`` and ``standard_bank`` — and
the ``ImportService`` that consumes them — share the exact same types with no
importer depending on another for them. ``csv_importer`` re-exports them, so its
public surface is unchanged (INV-9).
"""

from __future__ import annotations

from dataclasses import dataclass

from finbreak.errors import UserMessage
from finbreak.models import TransactionDraft


@dataclass
class RowError:
    """A per-row parse failure, surfaced (never raised) so valid rows still
    import and every failure shows in the preview (INV-4/INV-3). ``row_number``
    is the 1-based source row, so the preview can flag it in file order."""

    row_number: int
    reason: UserMessage


@dataclass(frozen=True)
class SourceAccountHint:
    """What a statement says about the account it belongs to (FIBR-0086).

    Everything here is as-PRINTED, never normalised — normalisation is a matching
    concern and lives in ``services/account_match.py``. Every field except
    ``number`` is best-effort: the formats differ in what they print.

    ``family`` is typed ``str`` rather than the Standard Bank ``Family`` enum so
    this module keeps depending on nothing but ``models`` — it is imported by
    every importer, and a ``Family`` import here would make the shared value
    object depend on one importer's."""

    number: str  # as printed, grouping and padding intact
    name: str | None = None  # the product name, where the layout prints one
    family: str | None = None  # the Family value, as a str; None for non-SB
    # The issuing bank's display name, where the reader knows it (FIBR-0284).
    # Never inferred from the number's shape: that is the guess FIBR-0283 removed.
    bank: str | None = None


@dataclass
class ParseResult:
    """An importer's output: valid ``drafts`` + collected ``errors`` (both carry
    their ``row_number`` for file-order interleaving) + the coverage span
    (``None``/``None`` when a CSV has zero drafts; the embedded DTSTART/DTEND for
    OFX, D4). Fills design.md's uniform ``parse(source) -> ParseResult`` importer
    interface (the CSV, OFX and Standard Bank importers all produce this type).

    ``closing_balance_minor`` (appended **last** at FIBR-0171, default ``None``) is
    the statement's printed closing balance in signed integer minor units — the
    forecast anchor. The default ``None`` keeps every existing 4-arg positional
    construction unchanged (INV-8); CSV / manual leave it ``None`` (no balance
    column in v1), Standard Bank / OFX set it when the source prints one."""

    drafts: list[TransactionDraft]
    errors: list[RowError]
    period_start: str | None
    period_end: str | None
    closing_balance_minor: int | None = None
    # FIBR-0086, appended last so every existing positional construction is
    # unchanged (the same reasoning as closing_balance_minor above). ``None`` when
    # the format carries no account number, or the layout family is excluded from
    # detection — credit-card statements label the debit-order account, not their
    # own, so reading theirs would file every card statement under the current
    # account (FIBR-0086 §2.3).
    source_account: SourceAccountHint | None = None
