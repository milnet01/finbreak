"""ImportService — orchestrates CSV import over the vault (FIBR-0007).

Owns the DB side the pure ``CsvImporter`` deliberately avoids: matching /
upserting mapping profiles, the multiset-delta dedup (D6/INV-5), the atomic
write of the deduped rows **and** the coverage-period record (D7/INV-7), and the
span-dedup (INV-6). Constructed like the other services — takes a ``Vault`` and
builds a fresh repository per operation from ``self._vault.connection``.

``signature_for`` is a module-level function (no vault needed, so the signature
is headless-testable): the **exact** header fingerprint (D4) — the tuple of
fieldnames joined in file order by ``\\x1f`` (a control char that cannot occur in
a header). A header with two equal names is refused (a name-based mapping is
ambiguous — ``csv.DictReader`` would silently collapse the columns).
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, cast

from finbreak.db import owned_transaction
from finbreak.errors import QT_TRANSLATE_NOOP, UserMessage
from finbreak.importers.base import ParseResult, RowError
from finbreak.importers.csv_importer import CsvImporter, read_header
from finbreak.importers.pdf_importer import PdfImporter, open_pdf
from finbreak.importers.sniff import open_regular_file
from finbreak.importers.standard_bank import StandardBankImporter
from finbreak.models import ColumnMapping, ImportProfile, PriorImport, TransactionDraft
from finbreak.repositories.import_profiles import ImportProfileRepository
from finbreak.repositories.imported_files import ImportedFileRepository
from finbreak.repositories.statement_periods import StatementPeriodRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.categorization import recategorize_auto_rows
from finbreak.services.transactions import read_minor_unit_exponent
from finbreak.text import normalise_text
from finbreak.vault import Vault

if TYPE_CHECKING:  # the annotation only; vault.py imports it at runtime
    from sqlcipher3 import dbapi2

log = logging.getLogger(__name__)

_SIGNATURE_DELIMITER = "\x1f"  # unit separator — cannot occur in a CSV header

# Import file-size cap (FIBR-0008 D13/INV-10), enforced for every format by
# ``ImportService._read_capped``, which never holds more than one byte past it.
# Orders of magnitude above any real personal statement (KB–low-MB);
# one-line-tunable. The per-format count caps
# (_MAX_OFX_TRANSACTIONS, _MAX_PDF_ROWS, _MAX_CSV_ROWS) live on their importers.
_MAX_IMPORT_BYTES = 16 * 1024 * 1024  # 16 MiB


# Every strptime directive that reads a YEAR from the input (FIBR-0273).
# %y is the 2-digit year, %G the ISO-8601 week-based year, and %x/%c the
# locale's date / date-and-time representations, all of which carry one. The
# set is deliberately generous: a format wrongly called year-less would be
# REFUSED, removing a layout the "Custom…" escape hatch exists to preserve
# (FIBR-0146 INV-4), which is the worse of the two errors.
_YEAR_DIRECTIVES = frozenset("YyGxc")


def _has_year_token(date_format: str) -> bool:
    """True if ``date_format`` reads a year from the input (FIBR-0273).

    Scans ``%``-directives rather than substring-matching, so ``"%%Y"`` — a
    literal percent followed by a literal ``Y`` — is correctly year-less. A
    trailing lone ``%`` is not a directive and ends the scan.
    """
    i = 0
    while i < len(date_format) - 1:
        if date_format[i] != "%":
            i += 1
            continue
        if date_format[i + 1] in _YEAR_DIRECTIVES:
            return True
        i += 2  # skip the whole directive, so "%%" cannot be misread
    return False


def signature_for(header: list[str]) -> str:
    """The exact header fingerprint (D4). Case, spacing, and order are all
    significant. Raises ``ValueError`` on a duplicate column name (ambiguous)."""
    if len(set(header)) != len(header):
        raise ValueError(
            UserMessage(
                QT_TRANSLATE_NOOP(
                    "Refusal",
                    "the header has duplicate column names — a mapping is ambiguous",
                )
            )
        )
    return _SIGNATURE_DELIMITER.join(header)


# A PDF's candidate tables: rows of cells, as `PdfImporter.candidate_tables`
# returns them.
type PdfTables = list[list[list[str | None]]]


def read_pdf(plaintext: bytes, exponent: int) -> ParseResult | PdfTables:
    """The slow half of reading a PDF: a Standard Bank statement's parse,
    else the generic candidate tables. It reads only the bytes it is given,
    never the vault, so it can run on a worker thread (FIBR-0104, FIBR-0468).
    The single-file wizard and the batch both call it. Both readers share one
    opened document, so another bank's PDF is parsed once, not twice
    (FIBR-0470)."""
    with open_pdf(plaintext) as pdf:
        sb_result = StandardBankImporter().parse_document(pdf, exponent)
        if sb_result is not None:
            return sb_result
        return PdfImporter().tables_in(pdf)


@dataclass
class ImportPreview:
    """The no-write analysis of a file under a mapping: the parsed drafts, the
    per-row errors, the derived dedup counts, and the default coverage span.

    The drafts and errors are statement content, so they stay out of the repr,
    as ``BatchFile``'s do (FIBR-0483)."""

    account_id: int
    drafts: list[TransactionDraft] = field(repr=False)
    errors: list[RowError] = field(repr=False)
    new_count: int
    duplicate_count: int
    period_start: str | None
    period_end: str | None
    # The statement's persisted closing balance (FIBR-0171 D4), carried from the
    # ParseResult across the preview boundary so commit_import can persist it; None
    # for a CSV / manual / balance-less source. Last field, default None.
    closing_balance_minor: int | None = None
    # The ``row_number`` of every draft the dedup delta will DROP (FIBR-0204).
    # ``duplicate_count`` alone is a total with no way back to the rows, so the
    # preview labelled every draft "OK" — including the ones that were never going
    # to land. The kept set is already computed inside ``_dedup``; this is it,
    # inverted, so the table can point at the rows the user will not get.
    duplicate_row_numbers: frozenset[int] = frozenset()


@dataclass(frozen=True)
class ImportSource:
    """A picked file read once (FIBR-0088): its bytes, and the SHA-256 of
    exactly those bytes. The caller parses ``data``, so the bytes hashed are the
    bytes imported. Neither is in the repr: the file is statement content, and
    no fingerprint may reach the log (FIBR-0088 INV-10)."""

    data: bytes = field(repr=False)
    sha256: str = field(repr=False)


@dataclass
class ImportResult:
    """The outcome of a committed import."""

    inserted_count: int
    duplicate_count: int
    error_count: int
    period_recorded: bool
    # A re-import's closing balance disagreed with the one already recorded for
    # the span, which was kept (FIBR-0171 INV-12). Usually the wrong file for
    # the period, so the screen says so (FIBR-0410).
    closing_balance_mismatch: bool = False


class ImportService:
    def __init__(self, vault: Vault):
        self._vault = vault

    @property
    def _conn(self) -> dbapi2.Connection:
        return self._vault.connection

    @staticmethod
    def _normalise(text: str) -> str:
        """The dedup transform (D6, description-only): the shared ``normalise_text``
        (FIBR-0010 D2) — fold whitespace, then casefold, byte-identical to before.
        Distinct from ``signature_for``'s exact fingerprint."""
        return normalise_text(text)

    # -- profiles -------------------------------------------------------------
    def match_profile(self, header: list[str]) -> ImportProfile | None:
        """The saved profile whose signature exactly matches ``header``, or
        ``None`` for an unknown (but valid) header. Propagates ``ValueError`` for
        a duplicate-named header (INV-1/INV-9)."""
        signature = signature_for(header)  # raises on a duplicate-named header
        return ImportProfileRepository(self._conn).get_by_signature(signature)

    def save_profile(
        self, name: str, header: list[str], mapping: ColumnMapping
    ) -> ImportProfile:
        """Upsert a mapping profile by signature (D4): a first save inserts, a
        second under the same signature updates in place (name + mapping
        overwritten). Validates the mapping config first (``ValueError``)."""
        self.validate_mapping(mapping, header)
        signature = signature_for(header)
        repo = ImportProfileRepository(self._conn)
        existing = repo.get_by_signature(signature)
        if existing is not None:
            repo.update(existing.id, name, mapping)
        else:
            repo.add(name, signature, mapping)
        log.info("import profile saved")
        # get_by_signature is Optional; the row was just written, so it is present.
        return cast(ImportProfile, repo.get_by_signature(signature))

    # -- preview + commit -----------------------------------------------------
    def read_file(self, path: str) -> str:
        """Decode a picked CSV file as ``utf-8-sig`` so a BOM is tolerated (D11).

        Refuses an oversized file **before** loading it into memory — the CSV
        counterpart to ``read_file_bytes``' cap (FIBR-0041 / security-model
        INV-5b: the CSV path previously loaded an arbitrarily large file whole).
        Any OS read error (missing / permission-denied / removed mid-read) is
        mapped to the friendly ``ValueError`` the wizard catches, matching this
        module's ValueError-only boundary (indie-review H-F/H-G)."""
        return self.decode_csv(self._read_capped(path))

    def read_source(self, path: str) -> ImportSource:
        """Read a picked file once, with ``_read_capped``'s cap and refusals,
        and fingerprint the bytes as read — before any CSV decode or PDF
        decrypt, so a locked PDF is recognised before its password prompt
        (FIBR-0088 § 3 decision 1)."""
        data = self._read_capped(path)
        return ImportSource(data, hashlib.sha256(data).hexdigest())

    def prior_import(self, sha256: str) -> PriorImport | None:
        """The latest earlier import of the file with this fingerprint, or
        ``None`` (FIBR-0088)."""
        return ImportedFileRepository(self._conn).latest(sha256)

    @staticmethod
    def decode_csv(data: bytes) -> str:
        """Decode a CSV file's bytes as ``utf-8-sig`` (D11), refusing non-UTF-8
        text with a friendly ``ValueError``."""
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            # The codec's own text ("can't decode byte 0xe9 in position 34")
            # reached the wizard as-is (FIBR-0406).
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "the file is not UTF-8 text; save it as UTF-8 and try again",
                    )
                )
            ) from exc

    def read_file_bytes(self, path: str) -> bytes:
        """Read a picked file as raw bytes, refusing an oversized file **before**
        loading it into memory (FIBR-0008 D13/INV-10) — the bytes counterpart to
        ``read_file``. Format-neutral (FIBR-0009 D10)."""
        return self._read_capped(path)

    @staticmethod
    def _read_capped(path: str) -> bytes:
        """Read a picked file as bytes with an **enforced** size ceiling, mapping
        any ``OSError`` to a friendly ``ValueError`` (the module's boundary
        convention). Shared by the text (CSV) and bytes (OFX/PDF) read paths so the
        cap + error mapping have one definition.

        Reads ``cap + 1`` bytes rather than trusting ``stat().st_size``: a file
        that grows between the stat and the read would slip an unbounded read
        past a stat-only cap — the bounded read caps memory regardless.
        (indie-review H-F/H-G, hardened after the loop-2 review)

        Anything but a regular file is refused before it is read: a device such
        as ``/dev/zero``, and a named pipe, which would block ``open()`` on the
        GUI thread until something wrote to it. So the file is opened without
        waiting and checked on its descriptor (FIBR-0494)."""
        try:
            with open(path, "rb", opener=open_regular_file) as handle:
                data = handle.read(_MAX_IMPORT_BYTES + 1)
        except OSError as exc:
            raise ValueError(
                UserMessage(QT_TRANSLATE_NOOP("Refusal", "this file could not be read"))
            ) from exc
        if len(data) > _MAX_IMPORT_BYTES:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP("Refusal", "this file is too large to import")
                )
            )
        return data

    def preview(
        self, text: str, mapping: ColumnMapping, account_id: int
    ) -> ImportPreview:
        """Parse a CSV + dedup-analyse + default the period — **no write**."""
        header = read_header(text)  # raises ValueError on an empty (headerless) file
        self.validate_mapping(mapping, header)
        exponent = read_minor_unit_exponent(self._conn)
        result = CsvImporter().parse(text, mapping, exponent)
        return self._preview_from_result(result, account_id)

    def preview_result(self, result: ParseResult, account_id: int) -> ImportPreview:
        """Dedup-analyse a ``ParseResult`` the caller already parsed (FIBR-0008
        D2): the wizard's OFX and Standard Bank statements, and every format in
        a batch. The dedup + period-carry is the ``_preview_from_result`` that
        ``preview`` also uses, so both reach the identical ``commit_import``."""
        return self._preview_from_result(result, account_id)

    def retarget(self, preview: ImportPreview, account_id: int) -> ImportPreview:
        """Re-run the dedup analysis of an already-built preview under a different
        target account (FIBR-0057): the user correcting the destination on the
        wizard's preview step. The drafts, per-row errors and coverage span are
        account-independent (already parsed) — only the dedup delta and the baked
        ``account_id`` change. No write; the returned preview feeds the unchanged
        ``commit_import``, so the committed rows land on the chosen account."""
        return self._build_preview(
            account_id,
            preview.drafts,
            preview.errors,
            preview.period_start,
            preview.period_end,
            preview.closing_balance_minor,  # a re-target must not drop it (D4)
        )

    def _preview_from_result(
        self, result: ParseResult, account_id: int
    ) -> ImportPreview:
        """The dedup-analysis + period-carry tail shared by ``preview`` (CSV) and
        ``preview_result`` (FIBR-0008 D2): the multiset-delta dedup delta and the
        ``ParseResult``'s coverage span carried into an ``ImportPreview``. No
        write; ``commit_import`` is unchanged and consumes either path's preview."""
        return self._build_preview(
            account_id,
            result.drafts,
            result.errors,
            result.period_start,
            result.period_end,
            result.closing_balance_minor,
        )

    def _build_preview(
        self,
        account_id: int,
        drafts: list[TransactionDraft],
        errors: list[RowError],
        period_start: str | None,
        period_end: str | None,
        closing_balance_minor: int | None = None,
    ) -> ImportPreview:
        """Run the multiset-delta dedup for ``account_id`` over ``drafts`` and pack
        the counts + (account-independent) errors/span into an ``ImportPreview``.
        The single construction point shared by a fresh parse
        (``_preview_from_result``) and a re-target (``retarget``, FIBR-0057)."""
        to_insert = self._dedup(account_id, drafts, TransactionRepository(self._conn))
        new_count = len(to_insert)
        # Identity, not equality: `_dedup` returns the very draft objects it kept,
        # so the dropped set is the row numbers it did not return. Two drafts can
        # be equal (that is what a duplicate IS), which is why this cannot be a
        # value comparison.
        kept_rows = {id(draft) for draft in to_insert}
        dropped = frozenset(
            draft.row_number for draft in drafts if id(draft) not in kept_rows
        )
        return ImportPreview(
            account_id=account_id,
            drafts=drafts,
            errors=errors,
            new_count=new_count,
            duplicate_count=len(drafts) - new_count,
            period_start=period_start,
            period_end=period_end,
            closing_balance_minor=closing_balance_minor,
            duplicate_row_numbers=dropped,
        )

    def commit_import(
        self,
        preview: ImportPreview,
        period_start: str,
        period_end: str,
        source_filename: str,
        source_sha256: str | None = None,
    ) -> ImportResult:
        """Atomically insert the deduped rows and (unless the span already exists)
        the coverage-period record — one ``BEGIN … COMMIT``/``ROLLBACK`` the
        service owns (D7/INV-7). The dedup delta and the span check are read
        **inside** the transaction, before the inserts, so nothing is counted
        then races an insert (single-connection, single-thread).

        ``source_sha256``, when given, records the file against the period in the
        same transaction — on a reused span too, and whether or not any row is
        new, so a file picked again is recognised (FIBR-0088 INV-2)."""
        period_start, period_end = self._validate_span(period_start, period_end)
        conn = self._conn
        tx_repo = TransactionRepository(conn)
        period_repo = StatementPeriodRepository(conn)
        with owned_transaction(conn):
            to_insert = self._dedup(preview.account_id, preview.drafts, tx_repo)
            # The exact "rows this import added" boundary for the recompute below:
            # SQLite gives a new row max(rowid) + 1, so everything inserted after
            # this read has a strictly greater id (FIBR-0213).
            max_id_before = tx_repo.max_id()
            # Resolve the period id FIRST so every inserted row can be stamped with
            # it (FIBR-0052 INV-8/D8): reuse the existing span's id, else create the
            # period row now and take its new id. ``period_recorded`` is true only
            # for a new span (FIBR-0007 INV-6 semantics unchanged).
            existing_id = period_repo.id_for_span(
                preview.account_id, period_start, period_end
            )
            period_recorded = existing_id is None
            mismatch = False
            if existing_id is None:
                period_id = period_repo.add(
                    preview.account_id,
                    period_start,
                    period_end,
                    Path(source_filename).name,  # store the basename, not the path
                    preview.closing_balance_minor,  # persist the forecast anchor (D4)
                )
            else:
                period_id = existing_id
                # Span-reuse: fill a NULL balance left by a prior CSV-only import,
                # but never overwrite a fixed non-NULL one (FIBR-0171 D4/INV-12).
                if preview.closing_balance_minor is not None:
                    mismatch = period_repo.update_closing_balance(
                        period_id, preview.closing_balance_minor
                    )
            if source_sha256 is not None:
                ImportedFileRepository(conn).add(period_id, source_sha256)
            if to_insert:
                tx_repo.add_batch(
                    [
                        (
                            preview.account_id,
                            d.occurred_on,
                            d.amount_minor,
                            d.description,
                        )
                        for d in to_insert
                    ],
                    period_id,
                )
            # Last step before commit (FIBR-0010 D9): categorise the just-inserted
            # rows (auto/NULL) from the current rules, inside this same transaction —
            # so a fresh import arrives categorised with no uncategorised flash and no
            # second transaction. Manual rows are excluded, so INV-3 holds.
            #
            # Scoped to THIS import's rows (FIBR-0213). It used to rescan every auto
            # row in the vault — all accounts, all statements — inside this write
            # transaction on the GUI thread, so importing 20 rows into a 50k-row
            # vault ran 50k matches plus their UPDATEs while holding the DB lock. It
            # also meant a library change between releases silently re-filed hundreds
            # of unrelated historical rows on the next import, moving every chart. A
            # whole-vault re-file is the Rules tab's "Apply now" — an explicit user
            # action, which is where a surprise that large belongs.
            recategorize_auto_rows(conn, min_txn_id=max_id_before)
        log.info("import committed")
        return ImportResult(
            inserted_count=len(to_insert),
            duplicate_count=len(preview.drafts) - len(to_insert),
            error_count=len(preview.errors),
            period_recorded=period_recorded,
            closing_balance_mismatch=mismatch,
        )

    # -- helpers --------------------------------------------------------------
    def _dedup(
        self,
        account_id: int,
        drafts: list[TransactionDraft],
        tx_repo: TransactionRepository,
    ) -> list[TransactionDraft]:
        """The multiset-delta dedup (D6/INV-5): for each ``(occurred_on,
        amount_minor, _normalise(description))`` key, keep the **first** ``max(0,
        incoming − existing)`` drafts in file order (their raw descriptions
        preserved). Existing counts are taken against **all** rows in the bucket,
        so a duplicate of a manually-entered row is deduped too."""
        incoming = Counter(self.dedup_key(d) for d in drafts)
        existing_by_bucket: dict[tuple[str, int], Counter[str]] = {}
        delta: dict[tuple[str, int, str], int] = {}
        for key in incoming:
            occurred_on, amount_minor, norm = key
            bucket = (occurred_on, amount_minor)
            if bucket not in existing_by_bucket:
                existing_by_bucket[bucket] = Counter(
                    self._normalise(desc)
                    for desc in tx_repo.existing_for(
                        account_id, occurred_on, amount_minor
                    )
                )
            delta[key] = max(0, incoming[key] - existing_by_bucket[bucket][norm])

        kept: Counter[tuple[str, int, str]] = Counter()
        to_insert: list[TransactionDraft] = []
        for draft in drafts:
            key = self.dedup_key(draft)
            if kept[key] < delta[key]:
                kept[key] += 1
                to_insert.append(draft)
        return to_insert

    def dedup_key(self, draft: TransactionDraft) -> tuple[str, int, str]:
        return (
            draft.occurred_on,
            draft.amount_minor,
            self._normalise(draft.description),
        )

    @staticmethod
    def validate_mapping(mapping: ColumnMapping, header: list[str]) -> None:
        """Exactly one amount style, every mapped column present in the header
        (D3/D5), and a non-empty date format — the form-boundary ``ValueError``
        (D10)."""
        # An empty date format is a TRAP, not merely unparseable: strptime("", "")
        # succeeds and returns 1900-01-01, so a blank date cell (PDF-serialised
        # tables produce these routinely) under an empty format would silently
        # import a phantom 1900 date rather than error. Reject it here (FIBR-0146
        # D4) so the format is never silently defaulted either.
        if not mapping.date_format.strip():
            raise ValueError(
                UserMessage(QT_TRANSLATE_NOOP("Refusal", "choose a date format"))
            )
        # A format with no YEAR token is the same trap by another route
        # (FIBR-0273): strptime("20/07", "%d/%m") succeeds and returns
        # 1900-07-20, so a whole statement imports into 1900 with the live
        # preview cheerfully showing it. CPython already deprecates this —
        # 3.15 will raise or pick a different default year — so rejecting it
        # closes today's silent-wrong-year AND tomorrow's crash.
        if not _has_year_token(mapping.date_format):
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "this date format has no year in it — add %Y (or %y), or every "
                        "row will be dated 1900",
                    )
                )
            )
        has_amount = mapping.amount_column is not None
        has_debit = mapping.debit_column is not None
        has_credit = mapping.credit_column is not None
        single = has_amount and not has_debit and not has_credit
        pair = has_debit and has_credit and not has_amount
        if not (single or pair):
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "a mapping needs exactly one amount style: "
                        "a single amount column, "
                        "or a debit + credit pair",
                    )
                )
            )
        style_cols = (
            [mapping.amount_column]
            if single
            else [mapping.debit_column, mapping.credit_column]
        )
        mapped = [mapping.date_column, mapping.description_column]
        mapped += [col for col in style_cols if col is not None]
        missing = [col for col in mapped if col not in header]
        if missing:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal", "mapped column(s) not in the file header: {columns}"
                    ),
                    columns=str(missing),
                )
            )
        # Each role must map to a *distinct* column — else the same cell is read
        # for two purposes (e.g. date == description), silently misrouting data
        # rather than erroring. (indie-review M-csv-cols)
        if len(set(mapped)) != len(mapped):
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "each field must map to a different column — "
                        "a column is mapped "
                        "to more than one role",
                    )
                )
            )

    @staticmethod
    def _validate_span(period_start: str, period_end: str) -> tuple[str, str]:
        """Hold a (possibly hand-edited) coverage span to the same ISO-date rigor
        as a transaction's date: both endpoints parse, and start <= end (INV-6).
        Returns them canonical (YYYY-MM-DD): ``fromisoformat`` also accepts
        "20260105" and week dates, and the span is stored, keyed and sorted as a
        string — as transaction dates are canonicalised (FIBR-0216, FIBR-0406)."""
        try:
            start = date.fromisoformat(period_start)
            end = date.fromisoformat(period_end)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal", "period endpoints must be valid ISO-8601 dates"
                    )
                )
            ) from exc
        if start > end:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal", "period_start must not be after period_end"
                    )
                )
            )
        return start.isoformat(), end.isoformat()
