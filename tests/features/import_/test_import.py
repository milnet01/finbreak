"""FIBR-0007 — P05 CSV import. Enforces tests/features/import_/spec.md.

The pure `CsvImporter` (text + `ColumnMapping` -> `ParseResult`), the
`ImportService` orchestrator (match/save profiles, multiset-delta dedup, the
atomic write + coverage-period record), the `import_profiles` /
`statement_periods` repositories, the extended `TransactionRepository`, the
v3->v4 forward migration, and the non-modal import-wizard screen. Headless
layers tested directly; the wizard round-trips (INV-10) use the pytest-qt
`qtbot` fixture. Every on-disk vault uses `tmp_path`; CSV fixtures are tiny
in-repo strings — no real financial data, no network (testing.md § 6).
"""

import logging
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from PySide6.QtCore import QSignalBlocker, Qt

from conftest import (
    _PW,
    StandInVault,
    _acct,
    build_v3_vault,
    cell_text,
    keyed_connection,
    raising_conn,
)
from finbreak.crypto import SALT_LEN, derive_key
from finbreak.errors import VaultLockedError
from finbreak.importers.csv_importer import CsvImporter, read_header
from finbreak.migrations import _MIGRATIONS, LATEST_SCHEMA_VERSION, run_migrations
from finbreak.models import ColumnMapping, NegativeStyle
from finbreak.repositories.import_profiles import ImportProfileRepository
from finbreak.repositories.statement_periods import StatementPeriodRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.import_ import ImportPreview, ImportService, signature_for
from finbreak.services.transactions import TransactionService
from finbreak.ui._amount import format_amount
from finbreak.vault import Vault

pytestmark = pytest.mark.features

HEADER = ["Date", "Details", "Amount"]
SINGLE = ColumnMapping("Date", "Details", "Amount", None, None, "%Y-%m-%d", False)
DC_HEADER = ["Date", "Details", "Debit", "Credit"]
DEBIT_CREDIT = ColumnMapping(
    "Date", "Details", None, "Debit", "Credit", "%Y-%m-%d", False
)


@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")  # first-run migrates straight to latest
    yield svc
    svc.lock()


def _loaded_preview(widget) -> ImportPreview:
    """The wizard's current preview, failing if none is loaded."""
    assert widget._preview is not None, "the wizard holds no preview"
    return widget._preview


def _csv(header: list[str], rows: list[list[str]]) -> str:
    return "\n".join([",".join(header)] + [",".join(r) for r in rows]) + "\n"


def _do_import(imp: ImportService, text: str, mapping, account_id, source="stmt.csv"):
    preview = imp.preview(text, mapping, account_id)
    # Every _do_import call-site imports at least one row, so the derived period
    # is present — assert it (documents the precondition + narrows str | None).
    assert preview.period_start is not None and preview.period_end is not None
    return imp.commit_import(preview, preview.period_start, preview.period_end, source)


def _write_csv(tmp_path: Path, name: str, header, rows) -> Path:
    path = tmp_path / name
    path.write_text(_csv(header, rows), encoding="utf-8")
    return path


# INV-4 (indie-review) — a structurally-broken CSV (an unterminated quote over
# the field-size limit) is parsed LAZILY during iteration, so the csv.Error is
# raised outside the per-row guard. csv.Error is not a ValueError, so without a
# translation the wizard's (ValueError, FinbreakError) net misses it and the
# import CRASHES. Both entry points must surface a friendly ValueError instead.
def test_INV4_malformed_csv_surfaces_valueerror_not_csv_error() -> None:
    import csv

    oversize_field = '"' + "a" * (csv.field_size_limit() + 1000)
    # Malformed HEADER line: read_header's .fieldnames access raises csv.Error.
    with pytest.raises(ValueError):
        read_header(oversize_field)
    # Header ok, malformed DATA row: parse's row iteration raises csv.Error.
    text = ",".join(HEADER) + "\n" + oversize_field
    with pytest.raises(ValueError):
        CsvImporter().parse(text, SINGLE, 2)


# INV-4 (audit 2026-09-27 row 18) — an unclosed quote must not swallow rows
# silently. Non-strict csv ran the quoted field on across newlines: at end of
# file it returned the partial field, and mid-file a later quote closed it, so
# one merged "transaction" was imported and the rows inside it vanished.
def test_INV4_unclosed_quote_at_end_of_file_is_refused() -> None:
    text = ",".join(HEADER) + '\n2026-07-01,"Cash,10\n2026-07-02,Shop,5\n'
    with pytest.raises(ValueError):
        CsvImporter().parse(text, SINGLE, 2)


def test_INV4_unclosed_quote_mid_file_is_a_row_error_not_a_merged_draft() -> None:
    text = (
        ",".join(HEADER)
        + '\n2026-07-01,"Cash,10\n2026-07-02,Shop,5\n2026-07-03,Fuel",7'
        + "\n2026-07-04,Bread,3\n"
    )
    result = CsvImporter().parse(text, SINGLE, 2)
    assert [d.description for d in result.drafts] == ["Bread"], (
        "the merged record is not imported as one transaction"
    )
    assert len(result.errors) == 1
    assert "quote" in str(result.errors[0].reason)


# --------------------------------------------------------------------------- #
# INV-1 — profile CRUD + signature round-trip + upsert
# --------------------------------------------------------------------------- #
def test_INV1_profile_repo_crud_and_signature_lookup(service):
    repo = ImportProfileRepository(service.vault.connection)
    sig = signature_for(HEADER)
    pid = repo.add("MyBank", sig, SINGLE)
    assert isinstance(pid, int)

    got = repo.get(pid)
    assert got is not None
    assert got.name == "MyBank" and got.signature == sig
    assert got.date_column == "Date" and got.description_column == "Details"
    assert got.amount_column == "Amount"
    assert got.debit_column is None and got.credit_column is None
    assert got.date_format == "%Y-%m-%d" and got.invert_amount == 0
    assert got.created_at, "created_at is a well-formed timestamp"

    assert [p.id for p in repo.list_all()] == [pid]
    by_signature = repo.get_by_signature(sig)
    assert by_signature is not None
    assert by_signature.id == pid
    assert repo.get_by_signature("no-such-signature") is None

    # column_mapping() round-trips the mapping recipe back out of the record.
    mapping = got.column_mapping()
    assert mapping.amount_column == "Amount" and mapping.debit_column is None


def test_INV1_save_profile_upserts_by_signature(service):
    imp = ImportService(service.vault)
    imp.save_profile("First", HEADER, SINGLE)
    # A second save under the SAME header/signature updates in place, not a dup.
    other = ColumnMapping("Date", "Details", "Amount", None, None, "%d/%m/%Y", True)
    imp.save_profile("Second", HEADER, other)

    rows = ImportProfileRepository(service.vault.connection).list_all()
    assert len(rows) == 1, "upsert-by-signature, not a duplicate row"
    assert rows[0].name == "Second", "name overwritten"
    assert rows[0].date_format == "%d/%m/%Y" and rows[0].invert_amount == 1


def test_INV1_match_profile_returns_saved_none_or_raises(service):
    imp = ImportService(service.vault)
    assert imp.match_profile(HEADER) is None, "no profile yet"
    imp.save_profile("MyBank", HEADER, SINGLE)
    matched = imp.match_profile(HEADER)
    assert matched is not None and matched.name == "MyBank"
    assert imp.match_profile(["Other", "Columns"]) is None
    with pytest.raises(ValueError):
        imp.match_profile(["Date", "Amount", "Amount"])  # duplicate header names


# --------------------------------------------------------------------------- #
# INV-2 — signature is the exact header fingerprint
# --------------------------------------------------------------------------- #
def test_INV2_signature_is_exact_fingerprint():
    base = signature_for(["Date", "Amount", "Details"])
    assert base == signature_for(["Date", "Amount", "Details"]), "identical -> equal"
    assert base != signature_for(["date", "amount", "details"]), "case is significant"
    assert base != signature_for([" Date ", "Amount", "Details"]), "spacing significant"
    assert base != signature_for(["Amount", "Date", "Details"]), "order is significant"


def test_INV2_duplicate_header_names_refused():
    with pytest.raises(ValueError):
        signature_for(["Date", "Amount", "Amount"])


# --------------------------------------------------------------------------- #
# INV-3 — CSV parsing to transaction drafts
# --------------------------------------------------------------------------- #
def test_INV3_draft_fields_row_number_and_stripped_description():
    text = _csv(HEADER, [["2026-01-01", "  Coffee  ", "-10.00"]])
    draft = CsvImporter().parse(text, SINGLE, 2).drafts[0]
    assert draft.row_number == 1, "1-based over data rows"
    assert draft.occurred_on == "2026-01-01"
    assert draft.amount_minor == -1000
    assert draft.description == "Coffee", "parse_transaction trims the description"


def test_INV3a_signed_amount_keeps_sign_and_inverts():
    text = _csv(
        HEADER, [["2026-01-01", "In", "+123.45"], ["2026-01-02", "Out", "-10.00"]]
    )
    result = CsvImporter().parse(text, SINGLE, 2)
    assert [d.amount_minor for d in result.drafts] == [12345, -1000]
    assert result.errors == []
    inv = ColumnMapping("Date", "Details", "Amount", None, None, "%Y-%m-%d", True)
    inverted = CsvImporter().parse(
        _csv(HEADER, [["2026-01-01", "x", "123.45"]]), inv, 2
    )
    assert inverted.drafts[0].amount_minor == -12345


def test_INV3b_debit_negative_credit_positive():
    text = _csv(
        DC_HEADER,
        [["2026-01-01", "ATM", "10.00", ""], ["2026-01-02", "Pay", "", "200.00"]],
    )
    result = CsvImporter().parse(text, DEBIT_CREDIT, 2)
    assert [d.amount_minor for d in result.drafts] == [-1000, 20000]
    assert result.errors == []


def test_INV3c_date_format_reemitted_iso():
    mapping = ColumnMapping("Date", "Details", "Amount", None, None, "%d/%m/%Y", False)
    result = CsvImporter().parse(
        _csv(HEADER, [["31/01/2026", "Rent", "-100.00"]]), mapping, 2
    )
    assert result.drafts[0].occurred_on == "2026-01-31"


def test_INV3d_over_precise_amount_is_row_error_not_rounded():
    result = CsvImporter().parse(
        _csv(HEADER, [["2026-01-01", "Odd", "1.234"]]), SINGLE, 2
    )
    assert result.drafts == [], "not silently rounded to 1.23"
    assert [e.row_number for e in result.errors] == [1]


# FIBR-0501: a NaN debit cell reached `magnitude < 0`, which raises
# InvalidOperation for a NaN, so the row showed "something unexpected went
# wrong". Every non-finite cell must name itself, as "abc" does.
_INVERTED = ColumnMapping("Date", "Details", "Amount", None, None, "%Y-%m-%d", True)


@pytest.mark.parametrize(
    ("header", "mapping", "cells", "shown"),
    [
        (DC_HEADER, DEBIT_CREDIT, ["NaN", ""], "NaN"),
        (DC_HEADER, DEBIT_CREDIT, ["", "sNaN"], "sNaN"),
        (DC_HEADER, DEBIT_CREDIT, ["Infinity", ""], "Infinity"),
        (HEADER, SINGLE, ["NaN"], "NaN"),
        (HEADER, _INVERTED, ["sNaN"], "sNaN"),
    ],
    ids=["debit-nan", "credit-snan", "debit-inf", "single-nan", "inverted-snan"],
)
def test_FIBR0501_non_finite_amount_cell_names_itself(header, mapping, cells, shown):
    result = CsvImporter().parse(
        _csv(header, [["2026-01-01", "Odd", *cells]]), mapping, 2
    )
    assert result.drafts == []
    assert [str(e.reason) for e in result.errors] == [
        f'could not read the amount "{shown}"'
    ]


# FIBR-0589: negating a Decimal rounds it to the context, so a huge exponent raised
# decimal.Overflow past the per-row handler and lost the whole import, and extra
# digits were rounded away before the precision check could refuse them.
@pytest.mark.parametrize(
    ("cell", "reason"),
    [
        ("1e9999999", "amount is too large to store"),
        ("1." + "0" * 30 + "1", "more fractional digits"),
    ],
    ids=["overflow", "rounded"],
)
@pytest.mark.parametrize(
    ("header", "mapping", "blank"),
    [(HEADER, _INVERTED, []), (DC_HEADER, DEBIT_CREDIT, [""])],
    ids=["inverted", "debit"],
)
def test_FIBR0589_a_negated_amount_is_refused_as_its_own_row(
    header, mapping, blank, cell, reason
):
    rows = [
        ["2026-01-01", "Bad", cell, *blank],
        ["2026-01-02", "Good", "10.00", *blank],
    ]
    result = CsvImporter().parse(_csv(header, rows), mapping, 2)
    assert [d.amount_minor for d in result.drafts] == [-1000]
    assert [e.row_number for e in result.errors] == [1]
    assert reason in str(result.errors[0].reason)


def test_INV3_period_is_min_max_of_draft_dates():
    rows = [
        ["2026-01-05", "a", "-1.00"],
        ["2026-01-02", "b", "-1.00"],
        ["2026-01-09", "c", "-1.00"],
    ]
    result = CsvImporter().parse(_csv(HEADER, rows), SINGLE, 2)
    assert result.period_start == "2026-01-02" and result.period_end == "2026-01-09"


# --------------------------------------------------------------------------- #
# INV-4 — per-row errors collected, never silent; valid rows still import
# --------------------------------------------------------------------------- #
def test_INV4_row_errors_collected_valid_rows_still_import():
    rows = [
        ["2026-01-01", "Good", "-10.00"],  # 1 ok
        ["nope", "BadDate", "-1.00"],  # 2 unparseable date
        ["2026-01-03", "", "-1.00"],  # 3 blank description
        ["2026-01-04", "BadAmt", "abc"],  # 4 non-numeric (InvalidOperation)
        ["2026-01-05", "Zero", "0.00"],  # 5 zero amount
        ["2026-01-06", "Good2", "5.00"],  # 6 ok
    ]
    result = CsvImporter().parse(_csv(HEADER, rows), SINGLE, 2)
    assert [d.row_number for d in result.drafts] == [1, 6], "valid rows still import"
    assert sorted(e.row_number for e in result.errors) == [2, 3, 4, 5]


def test_INV4_short_ragged_row_is_error_not_crash():
    # A row with fewer cells than the header -> DictReader pads with None; the
    # importer must guard it up-front (Decimal(None)/None.strip() would crash).
    text = "Date,Details,Amount\n2026-01-01,OnlyTwo\n2026-01-02,Fine,-3.00\n"
    result = CsvImporter().parse(text, SINGLE, 2)
    assert [d.row_number for d in result.drafts] == [2]
    assert [e.row_number for e in result.errors] == [1]


def test_INV4_debit_credit_malformed_pairs_are_errors():
    rows = [
        ["2026-01-01", "BothEmpty", "", ""],  # 1 neither populated
        ["2026-01-02", "BothSet", "10.00", "5.00"],  # 2 both populated
        ["2026-01-03", "NegMag", "-10.00", ""],  # 3 negative magnitude
        ["2026-01-04", "OK", "", "20.00"],  # 4 ok
    ]
    result = CsvImporter().parse(_csv(DC_HEADER, rows), DEBIT_CREDIT, 2)
    assert [d.row_number for d in result.drafts] == [4]
    assert sorted(e.row_number for e in result.errors) == [1, 2, 3]


def test_INV4_zero_data_rows_yields_no_drafts_and_none_period():
    result = CsvImporter().parse("Date,Details,Amount\n", SINGLE, 2)
    assert result.drafts == [] and result.errors == []
    assert result.period_start is None and result.period_end is None


def test_INV4_empty_file_has_no_header():
    with pytest.raises(ValueError):
        read_header("")


# FIBR-0501: read_header parsed without `strict`, so a header whose quote never
# closes came back as a bogus "Details\n" column for the mapping step, and only
# the later row read refused the file. Refuse it at the header.
@pytest.mark.parametrize(
    "text",
    ['Date,"Details\n', 'Date,"De"tails,Amount\n2026-01-01,x,1.00\n'],
    ids=["unclosed-quote", "text-after-closing-quote"],
)
def test_FIBR0501_read_header_refuses_what_the_row_reader_refuses(text):
    with pytest.raises(ValueError, match="not valid CSV"):
        read_header(text)


def test_read_header_returns_fieldnames():
    assert read_header("Date,Details,Amount\n1,2,3\n") == ["Date", "Details", "Amount"]


# --------------------------------------------------------------------------- #
# Service-layer mapping-config validation (D3/D5/D10)
# --------------------------------------------------------------------------- #
_NO_STYLE = ColumnMapping("Date", "Details", None, None, None, "%Y-%m-%d", False)


_BOTH_HEADER = ["Date", "Details", "Amount", "Debit", "Credit"]


@pytest.mark.parametrize(
    "bad, header, message",
    [
        (_NO_STYLE, HEADER, "exactly one amount style"),
        (
            ColumnMapping("Date", "Details", "Missing", None, None, "%Y-%m-%d", False),
            HEADER,
            "not in the file header",
        ),
        # Every column is in this header, so only the one-amount-style check can
        # refuse it; with HEADER the missing-column check refused it instead.
        (
            ColumnMapping(
                "Date", "Details", "Amount", "Debit", "Credit", "%Y-%m-%d", False
            ),
            _BOTH_HEADER,
            "exactly one amount style",
        ),
    ],
    ids=["no_amount_style", "missing_column", "both_styles"],
)
def test_service_preview_rejects_bad_mapping_config(service, bad, header, message):
    # Parametrized (FIBR-0063) so one bad-config's failure can't mask the others.
    imp = ImportService(service.vault)
    acct = _acct(service)
    row = ["2026-01-05", "a", "-1.00", "", ""][: len(header)]
    text = _csv(header, [row])
    with pytest.raises(ValueError, match=message):
        imp.preview(text, bad, acct)


def test_service_save_profile_rejects_no_amount_style(service):
    # A distinct code path from preview() validation (FIBR-0063 split).
    with pytest.raises(ValueError):
        ImportService(service.vault).save_profile("bad", HEADER, _NO_STYLE)


# --------------------------------------------------------------------------- #
# INV-5 — dedup is multiset-delta (description normalised)
# --------------------------------------------------------------------------- #
def test_INV5_zero_on_reimport(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    text = _csv(
        HEADER,
        [["2026-01-01", "Coffee", "-10.00"], ["2026-01-31", "Salary", "1000.00"]],
    )
    r1 = _do_import(imp, text, SINGLE, acct)
    assert r1.inserted_count == 2
    after_first = TransactionRepository(conn).count_for_account(acct)
    r2 = _do_import(imp, text, SINGLE, acct)
    assert r2.inserted_count == 0 and r2.duplicate_count == 2
    assert TransactionRepository(conn).count_for_account(acct) == after_first


def test_INV5_overlap_adds_only_new(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    t1 = _csv(
        HEADER,
        [
            ["2026-01-01", "A", "-1.00"],
            ["2026-01-02", "B", "-2.00"],
            ["2026-01-03", "C", "-3.00"],
        ],
    )
    t2 = _csv(
        HEADER,
        [
            ["2026-01-02", "B", "-2.00"],
            ["2026-01-03", "C", "-3.00"],
            ["2026-01-04", "D", "-4.00"],
        ],
    )
    _do_import(imp, t1, SINGLE, acct)
    r = _do_import(imp, t2, SINGLE, acct)
    assert r.inserted_count == 1
    assert {t.description for t in TransactionRepository(conn).list_all()} == {
        "A",
        "B",
        "C",
        "D",
    }


def test_INV5_genuine_repeats_kept_first_time(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    text = _csv(
        HEADER, [["2026-01-01", "Coffee", "-10.00"], ["2026-01-01", "Coffee", "-10.00"]]
    )
    assert _do_import(imp, text, SINGLE, acct).inserted_count == 2, (
        "both kept first time"
    )
    assert _do_import(imp, text, SINGLE, acct).inserted_count == 0, "zero on re-import"
    assert TransactionRepository(conn).count_for_account(acct) == 2


def test_INV5_dedup_against_manual_row(service):
    acct = _acct(service)
    TransactionService(service.vault).add_transaction(
        acct, "2026-01-01", "-10.00", "Coffee"
    )
    imp = ImportService(service.vault)
    r = _do_import(
        imp, _csv(HEADER, [["2026-01-01", "Coffee", "-10.00"]]), SINGLE, acct
    )
    assert r.inserted_count == 0 and r.duplicate_count == 1


def test_INV5_normalised_description_dedups_case_and_space(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    _do_import(
        imp, _csv(HEADER, [["2026-01-01", "POS  Coffee", "-10.00"]]), SINGLE, acct
    )
    r = _do_import(
        imp, _csv(HEADER, [["2026-01-01", "pos coffee", "-10.00"]]), SINGLE, acct
    )
    assert r.inserted_count == 0, "case/whitespace-only difference dedups"
    assert TransactionRepository(conn).count_for_account(acct) == 1


# --------------------------------------------------------------------------- #
# INV-6 — coverage period recorded + span-deduped
# --------------------------------------------------------------------------- #
def test_INV6_period_recorded(service):
    imp, acct = ImportService(service.vault), _acct(service)
    text = _csv(HEADER, [["2026-01-05", "a", "-1.00"], ["2026-01-20", "b", "-2.00"]])
    result = _do_import(imp, text, SINGLE, acct, source="/home/user/jan-stmt.csv")
    assert result.period_recorded is True
    periods = StatementPeriodRepository(service.vault.connection).list_for_account(acct)
    assert len(periods) == 1
    p = periods[0]
    assert p.period_start == "2026-01-05" and p.period_end == "2026-01-20"
    assert p.source_filename == "jan-stmt.csv", "stored as basename, not the full path"
    assert p.imported_at


def test_INV6_span_deduped(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    text = _csv(HEADER, [["2026-01-05", "a", "-1.00"], ["2026-01-20", "b", "-2.00"]])
    _do_import(imp, text, SINGLE, acct)
    _do_import(imp, text, SINGLE, acct)  # same span -> no 2nd period row
    assert len(StatementPeriodRepository(conn).list_for_account(acct)) == 1
    text2 = _csv(HEADER, [["2026-02-01", "c", "-1.00"], ["2026-02-10", "d", "-2.00"]])
    _do_import(imp, text2, SINGLE, acct)  # different span -> adds one
    assert len(StatementPeriodRepository(conn).list_for_account(acct)) == 2


def test_INV6_skip_period_but_import_new_transactions(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    text1 = _csv(HEADER, [["2026-01-01", "a", "-1.00"], ["2026-01-31", "b", "-2.00"]])
    _do_import(imp, text1, SINGLE, acct)
    # same span [01-01, 01-31], plus one new row inside it
    text2 = _csv(
        HEADER,
        [
            ["2026-01-01", "a", "-1.00"],
            ["2026-01-15", "c", "-3.00"],
            ["2026-01-31", "b", "-2.00"],
        ],
    )
    result = _do_import(imp, text2, SINGLE, acct)
    assert result.inserted_count == 1 and result.period_recorded is False
    assert len(StatementPeriodRepository(conn).list_for_account(acct)) == 1
    assert TransactionRepository(conn).count_for_account(acct) == 3


def test_INV6_zero_rows_no_period(service):
    imp, acct = ImportService(service.vault), _acct(service)
    preview = imp.preview("Date,Details,Amount\n", SINGLE, acct)
    assert preview.period_start is None and preview.period_end is None
    assert len(preview.drafts) == 0


def test_INV6_rejects_inverted_or_malformed_span(service):
    imp, acct = ImportService(service.vault), _acct(service)
    preview = imp.preview(_csv(HEADER, [["2026-01-05", "a", "-1.00"]]), SINGLE, acct)
    with pytest.raises(ValueError):
        imp.commit_import(preview, "2026-02-01", "2026-01-01", "s.csv")  # inverted
    with pytest.raises(ValueError):
        imp.commit_import(preview, "not-a-date", "2026-01-06", "s.csv")  # malformed


def test_FIBR0406_a_span_is_stored_in_canonical_iso(service):
    """date.fromisoformat accepts "20260105" and "2026-W02-1", so the span check
    passed them and the raw string was stored - as the period's key, its sort
    order and its display. Transaction dates are canonicalised (FIBR-0216); the
    span is now too."""
    from finbreak.repositories.statement_periods import StatementPeriodRepository

    imp, acct = ImportService(service.vault), _acct(service)
    preview = imp.preview(_csv(HEADER, [["2026-01-05", "a", "-1.00"]]), SINGLE, acct)
    imp.commit_import(preview, "20260105", "2026-W02-2", "s.csv")
    (period,) = StatementPeriodRepository(service.vault.connection).list_for_account(
        acct
    )
    assert (period.period_start, period.period_end) == ("2026-01-05", "2026-01-06")


def test_INV6_fresh_span_zero_delta_still_records_period(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    text = _csv(HEADER, [["2026-01-05", "a", "-1.00"], ["2026-01-20", "b", "-2.00"]])
    _do_import(imp, text, SINGLE, acct)  # records span [01-05, 01-20]
    preview = imp.preview(text, SINGLE, acct)  # all-duplicate
    assert preview.new_count == 0 and len(preview.drafts) == 2
    result = imp.commit_import(
        preview, "2026-01-01", "2026-01-31", "s.csv"
    )  # fresh span
    assert result.inserted_count == 0 and result.period_recorded is True
    assert len(StatementPeriodRepository(conn).list_for_account(acct)) == 2


# --------------------------------------------------------------------------- #
# INV-7 — atomic write across both tables
# --------------------------------------------------------------------------- #
def test_INV7_atomic_write_rolls_back_both_tables(service):
    imp, acct, conn = (
        ImportService(service.vault),
        _acct(service),
        service.vault.connection,
    )
    text = _csv(HEADER, [["2026-01-05", "a", "-1.00"], ["2026-01-20", "b", "-2.00"]])
    preview = imp.preview(text, SINGLE, acct)

    wedge = ImportService(
        cast(
            Vault,  # the stand-in carries only the .connection the service reads
            StandInVault(
                raising_conn(
                    conn,
                    "INSERT INTO transactions",
                    "injected failure at the transactions batch INSERT",
                    on="executemany",
                )
            ),
        )
    )
    assert preview.period_start is not None and preview.period_end is not None
    with pytest.raises(RuntimeError):
        wedge.commit_import(preview, preview.period_start, preview.period_end, "s.csv")

    # SAME connection, before any reopen: neither transactions nor a period row —
    # the period row inserted before the failing batch was rolled back too.
    assert TransactionRepository(conn).count_for_account(acct) == 0
    assert StatementPeriodRepository(conn).list_for_account(acct) == []
    # And a retry on the real service imports cleanly.
    assert _do_import(imp, text, SINGLE, acct).inserted_count == 2


# --------------------------------------------------------------------------- #
# INV-8 — v3->v4 migration: forward-only, atomic, idempotent, tables untouched
# --------------------------------------------------------------------------- #
def test_INV8_v3_upgrades_to_v4_creates_tables_others_untouched(paths):
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    build_v3_vault(vault_path, sidecar_path, salt, [("2026-01-01", -100, "a")])

    conn = keyed_connection(vault_path, salt)
    before_tx = conn.execute(
        "SELECT id, amount_minor, description FROM transactions"
    ).fetchall()
    before_acct = conn.execute("SELECT id, name, type FROM accounts").fetchall()
    before_cats = conn.execute("SELECT id, name, kind FROM categories").fetchall()

    run_migrations(conn)  # v3 -> latest (full run_migrations now walks to LATEST)
    assert (
        conn.execute("SELECT version FROM schema_version").fetchone()[0]
        == LATEST_SCHEMA_VERSION
    )
    assert conn.execute("SELECT count(*) FROM import_profiles").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM statement_periods").fetchone()[0] == 0

    assert (
        conn.execute(
            "SELECT id, amount_minor, description FROM transactions"
        ).fetchall()
        == before_tx
    )
    assert conn.execute("SELECT id, name, type FROM accounts").fetchall() == before_acct
    assert (
        conn.execute("SELECT id, name, kind FROM categories").fetchall() == before_cats
    )
    conn.close()


def test_INV8_atomic_rollback_on_second_create_leaves_v3(paths):
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    build_v3_vault(vault_path, sidecar_path, salt, [])
    conn = keyed_connection(vault_path, salt)

    with pytest.raises(RuntimeError):
        run_migrations(
            raising_conn(
                conn,
                "CREATE TABLE statement_periods",
                "injected failure at statement_periods CREATE",
            )
        )

    assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 3
    for table in ("import_profiles", "statement_periods"):
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            is None
        ), f"the {table} CREATE was rolled back"
    conn.close()


def test_INV8_idempotent_at_latest(paths):
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    build_v3_vault(vault_path, sidecar_path, salt, [])
    conn = keyed_connection(vault_path, salt)
    run_migrations(conn)  # v3 -> latest
    run_migrations(conn)  # re-run: no-op at latest
    assert (
        conn.execute("SELECT version FROM schema_version").fetchone()[0]
        == LATEST_SCHEMA_VERSION
    )
    conn.close()


def test_INV8_first_run_vault_is_latest_with_empty_import_tables(service):
    conn = service.vault.connection
    assert (
        conn.execute("SELECT version FROM schema_version").fetchone()[0]
        == LATEST_SCHEMA_VERSION
    )
    assert conn.execute("SELECT count(*) FROM import_profiles").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM statement_periods").fetchone()[0] == 0


def test_INV8_v4_is_reachable_from_the_latest_schema() -> None:
    """INV-8 is this feature's own v3 -> v4 step, so it pins that the
    walk reaches v4 rather than what the latest happens to be (FIBR-0451)."""
    assert LATEST_SCHEMA_VERSION >= 4
    assert 4 in _MIGRATIONS


# --------------------------------------------------------------------------- #
# INV-9 — a changed header is unmapped, never mis-parsed
# --------------------------------------------------------------------------- #
def test_INV9_changed_header_returns_no_match(service):
    imp = ImportService(service.vault)
    imp.save_profile("MyBank", HEADER, SINGLE)
    renamed = ["Date", "Description", "Amount"]  # "Details" -> "Description"
    assert imp.match_profile(renamed) is None, "a renamed column is a fresh layout"


# --------------------------------------------------------------------------- #
# INV-10 — import-wizard UI round-trip (qtbot)
# --------------------------------------------------------------------------- #
def test_INV10a_matching_profile_skips_mapping(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct = _acct(service)
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    path = _write_csv(
        tmp_path, "stmt.csv", HEADER, [["2026-01-05", "Coffee", "-10.00"]]
    )

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    widget._select_file(str(path))

    assert widget._stack.currentIndex() == 2, "auto-matched -> straight to preview"
    assert widget._preview_table.rowCount() == 1


def test_INV10b_no_match_shows_mapping_and_saves_profile(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct = _acct(service)
    path = _write_csv(
        tmp_path, "stmt.csv", HEADER, [["2026-01-05", "Coffee", "-10.00"]]
    )

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    widget._select_file(str(path))
    assert widget._stack.currentIndex() == 1, "no profile -> mapping step"

    widget._column_combos["date"].setCurrentIndex(
        widget._column_combos["date"].findData("Date")
    )
    widget._column_combos["description"].setCurrentIndex(
        widget._column_combos["description"].findData("Details")
    )
    widget._amount_style.setCurrentIndex(widget._amount_style.findData("single"))
    widget._column_combos["amount"].setCurrentIndex(
        widget._column_combos["amount"].findData("Amount")
    )
    widget._date_format.setCurrentIndex(widget._date_format.findData("%Y-%m-%d"))
    widget._profile_name.setText("MyBank")
    widget._map_next_button.click()

    assert widget._error.text() == ""
    assert widget._stack.currentIndex() == 2
    assert widget._preview_table.rowCount() == 1
    matched = ImportService(service.vault).match_profile(HEADER)
    assert matched is not None
    assert matched.name == "MyBank", "profile persisted"


def test_INV10c_preview_shows_rows_summary_and_period(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct = _acct(service)
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    rows = [
        ["2026-01-05", "Coffee", "-10.00"],
        ["bad", "BadDate", "-1.00"],
        ["2026-01-20", "Salary", "1000.00"],
    ]
    path = _write_csv(tmp_path, "stmt.csv", HEADER, rows)

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    widget._select_file(str(path))

    assert widget._stack.currentIndex() == 2
    assert widget._preview_table.rowCount() == 3, (
        "every data row in file order (incl. the error row)"
    )
    preview = _loaded_preview(widget)
    assert preview.new_count == 2 and preview.duplicate_count == 0
    assert len(preview.errors) == 1
    assert widget._summary_label.text() != ""
    # The Amount column shows the decimal amount, not raw minor units: rows
    # interleave by row_number, so row 0 is Coffee (-10.00) and row 2 is Salary.
    # Rendered through the SHARED money formatter since FIBR-0327 -- this is
    # the last screen before an irreversible commit, so it must read the way
    # every other money surface does. The first leg keeps the original
    # decimal-not-minor-units intent independently of that formatter.
    coffee = cell_text(widget._preview_table, 0, 2)
    assert "10" in coffee and "1000" not in coffee, coffee
    assert coffee == format_amount(Decimal("-10.00"), "ZAR", NegativeStyle.MINUS)
    assert cell_text(widget._preview_table, 2, 2) == format_amount(
        Decimal("1000.00"), "ZAR", NegativeStyle.MINUS
    )
    assert widget._period_start.date().toString(Qt.DateFormat.ISODate) == "2026-01-05"
    assert widget._period_end.date().toString(Qt.DateFormat.ISODate) == "2026-01-20"


def test_INV10d_import_inserts_rows_and_records_period(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct, conn = _acct(service), service.vault.connection
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    rows = [["2026-01-05", "Coffee", "-10.00"], ["2026-01-20", "Salary", "1000.00"]]
    path = _write_csv(tmp_path, "stmt.csv", HEADER, rows)

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    returned: list[bool] = []
    widget.done.connect(lambda: returned.append(True))
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    widget._select_file(str(path))

    assert widget._import_button.isEnabled()
    widget._import_button.click()
    assert TransactionRepository(conn).count_for_account(acct) == 2
    assert len(StatementPeriodRepository(conn).list_for_account(acct)) == 1
    assert returned == [True], "returns to the main window on import"


def test_INV10e_second_import_is_all_duplicate(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct, conn = _acct(service), service.vault.connection
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    rows = [["2026-01-05", "Coffee", "-10.00"], ["2026-01-20", "Salary", "1000.00"]]
    path = _write_csv(tmp_path, "stmt.csv", HEADER, rows)
    _do_import(ImportService(service.vault), _csv(HEADER, rows), SINGLE, acct)
    assert TransactionRepository(conn).count_for_account(acct) == 2

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    widget._select_file(str(path))
    assert _loaded_preview(widget).new_count == 0
    assert widget._import_button.isEnabled(), (
        "all-duplicate stays enabled (to record the period)"
    )
    widget._import_button.click()
    assert TransactionRepository(conn).count_for_account(acct) == 2, "no new rows"


def test_INV10_import_disabled_when_no_drafts(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct = _acct(service)
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    path = _write_csv(
        tmp_path, "stmt.csv", HEADER, [["bad", "BadDate", "-1.00"]]
    )  # all error

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    widget._select_file(str(path))
    assert widget._preview_table.rowCount() == 1, "the error row is still shown"
    assert not widget._import_button.isEnabled(), "zero drafts disables Import"


# --------------------------------------------------------------------------- #
# FIBR-0057 — the destination account is confirmable + editable on the preview
# step, so a wrong default can be corrected before the irreversible Import
# (previously the account was snapshotted at file-select and never re-read).
# --------------------------------------------------------------------------- #
def _two_accounts(service) -> tuple[int, int]:
    """A deterministic (Current, Credit Card) id pair, regardless of any seed."""
    svc = AccountService(service.vault)
    current = svc.add_account("Current acct", "current").id
    credit = svc.add_account("Credit Card acct", "credit_card").id
    return current, credit


def test_FIBR0057_retarget_recomputes_dedup_for_new_account(service):
    imp = ImportService(service.vault)
    current, credit = _two_accounts(service)
    rows = [["2026-01-05", "Coffee", "-10.00"]]
    # Seed the row under Current so the dedup delta differs by account.
    _do_import(imp, _csv(HEADER, rows), SINGLE, current)

    under_current = imp.preview(_csv(HEADER, rows), SINGLE, current)
    assert under_current.new_count == 0 and under_current.duplicate_count == 1

    # Re-target the SAME preview to a fresh account: dedup is re-run, so the row
    # is new there; the drafts/period (account-independent) are untouched.
    under_credit = imp.retarget(under_current, credit)
    assert under_credit.account_id == credit
    assert under_credit.new_count == 1 and under_credit.duplicate_count == 0
    assert under_credit.drafts == under_current.drafts
    assert under_credit.period_start == under_current.period_start
    assert under_credit.period_end == under_current.period_end


def test_FIBR0057_preview_step_exposes_destination_account(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import ImportWizardWidget

    current, _credit = _two_accounts(service)
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    path = _write_csv(
        tmp_path, "stmt.csv", HEADER, [["2026-01-05", "Coffee", "-10.00"]]
    )

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(current))
    widget._select_file(str(path))

    assert widget._stack.currentIndex() == 2
    # The preview step carries the destination account, seeded from step 0, so it
    # is visible before the user presses Import.
    assert widget._confirm_account_combo.currentData() == current
    assert _loaded_preview(widget).account_id == current


def test_FIBR0057_changing_account_on_preview_retargets_the_commit(
    qtbot, service, tmp_path
):
    from finbreak.ui.import_wizard import ImportWizardWidget

    current, credit = _two_accounts(service)
    conn = service.vault.connection
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    rows = [["2026-01-05", "Coffee", "-10.00"], ["2026-01-20", "Salary", "1000.00"]]
    path = _write_csv(tmp_path, "stmt.csv", HEADER, rows)

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    # The user leaves step 0 at the default "Current" (the mis-link trap) ...
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(current))
    widget._select_file(str(path))
    assert _loaded_preview(widget).account_id == current

    # ... then corrects the destination on the preview step to "Credit Card".
    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(credit)
    )
    assert _loaded_preview(widget).account_id == credit, (
        "changing the account on the preview step re-targets the import"
    )

    widget._import_button.click()
    # The statement + ALL its transactions land on Credit Card, not Current.
    assert TransactionRepository(conn).count_for_account(credit) == 2
    assert TransactionRepository(conn).count_for_account(current) == 0
    assert len(StatementPeriodRepository(conn).list_for_account(credit)) == 1
    assert len(StatementPeriodRepository(conn).list_for_account(current)) == 0


def test_FIBR0057_retarget_relabels_the_preview_status_column(qtbot, service, tmp_path):
    """Re-targeting re-runs the dedup, so a row's Duplicate/OK label changes with
    the account. The summary counts followed it, but the per-row Status column kept
    the old account's labels — a wrong value on the screen read before commit."""
    from finbreak.ui.import_wizard import ImportWizardWidget

    current, credit = _two_accounts(service)
    imp = ImportService(service.vault)
    rows = [["2026-01-05", "Coffee", "-10.00"]]
    _do_import(imp, _csv(HEADER, rows), SINGLE, current)
    imp.save_profile("MyBank", HEADER, SINGLE)
    path = _write_csv(tmp_path, "stmt.csv", HEADER, rows)

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(current))
    widget._select_file(str(path))
    status_col = widget._preview_table.columnCount() - 1
    assert cell_text(widget._preview_table, 0, status_col) == "Duplicate"

    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(credit)
    )
    assert cell_text(widget._preview_table, 0, status_col) == "OK"


# --------------------------------------------------------------------------- #
# INV-11 — no secret logged across a match -> preview -> import cycle
# --------------------------------------------------------------------------- #
def test_INV11_import_cycle_logs_no_secret(service, caplog):
    password = _PW.decode()
    acct = _acct(service)
    imp = ImportService(service.vault)
    text = _csv(HEADER, [["2026-01-05", "Coffee", "-10.00"]])
    with caplog.at_level(logging.INFO, logger="finbreak"):
        imp.save_profile("MyBank", HEADER, SINGLE)
        imp.match_profile(HEADER)
        preview = imp.preview(text, SINGLE, acct)
        assert preview.period_start is not None and preview.period_end is not None
        imp.commit_import(preview, preview.period_start, preview.period_end, "s.csv")

    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert password not in joined, "the master password must never be logged"
    params = service.load_params()
    key = derive_key(bytearray(_PW), params.salt, params)
    assert bytes(key).hex() not in joined, "the derived key (hex) must never be logged"


def test_read_file_maps_os_error_to_value_error(service, tmp_path):
    """A missing/unreadable file surfaces as the friendly ValueError the wizard
    catches, not a raw OSError. (indie-review H-F)"""
    missing = str(tmp_path / "nope.csv")
    with pytest.raises(ValueError):
        ImportService(service.vault).read_file(missing)
    with pytest.raises(ValueError):
        ImportService(service.vault).read_file_bytes(missing)


def test_read_file_refuses_oversized_csv(service, tmp_path, monkeypatch):
    """The CSV read path enforces the same size cap as the bytes path, so a
    multi-GB mis-pick can't be loaded whole into memory (FIBR-0041). (H-G)"""
    import finbreak.services.import_ as import_mod

    big = tmp_path / "big.csv"
    big.write_text("Date,Details,Amount\n" + "x,y,1.00\n" * 500)
    monkeypatch.setattr(import_mod, "_MAX_IMPORT_BYTES", 100)
    with pytest.raises(ValueError):
        ImportService(service.vault).read_file(str(big))


def test_validate_mapping_rejects_duplicate_column_roles():
    """Two roles mapped to one column is refused, not silently misrouted.
    (indie-review M-csv-cols)"""
    dup = ColumnMapping("Date", "Date", "Amount", None, None, "%Y-%m-%d", False)
    with pytest.raises(ValueError, match="different column"):
        ImportService.validate_mapping(dup, ["Date", "Amount"])


def test_read_capped_bounds_read_against_endless_symlink(
    service, tmp_path, monkeypatch
):
    """The size cap is enforced by a bounded read, so an endless source is
    refused as 'too large' rather than read unbounded into memory — a
    stat-only cap sees st_size 0 and would slip through. (indie-review
    hardening of the FIBR-0041 cap)

    The endless source is a fake handle: a regression to an unbounded read
    must FAIL here, not allocate until the machine runs out of memory. The file
    on disk is empty, so its size says 0. (A real /dev/zero is now refused
    sooner, as not a regular file — FIBR-0494.)
    """
    import finbreak.services.import_ as import_module

    class _Endless:
        def __enter__(self) -> "_Endless":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            if size is None or size < 0:
                raise AssertionError(
                    "the import read an endless source with no size bound"
                )
            return b"\0" * size

    path = tmp_path / "statement.csv"
    path.write_bytes(b"")
    monkeypatch.setattr(
        import_module, "open", lambda *a, **k: _Endless(), raising=False
    )
    with pytest.raises(ValueError, match="too large"):
        ImportService(service.vault).read_file_bytes(str(path))


# --------------------------------------------------------------------------- #
# INV-4 — a structurally-broken CSV must never crash a Qt slot
# --------------------------------------------------------------------------- #
def test_INV4_unterminated_quote_surfaces_a_message_not_a_crash(
    qtbot, service, tmp_path
):
    """A stray quote mid-file must reach the user as an error, not kill the app.

    `csv.DictReader` parses lazily, so an over-long field (an unterminated quote
    swallowing the rest of the file) raises `csv.Error` while ADVANCING the
    reader. `csv.Error` is not a `ValueError` subclass, so the wizard's
    `(ValueError, OSError, FinbreakError)` nets do not catch it and it escapes
    the slot into the Qt event loop.

    `csv_importer` already guards both of its own readers and both comments say
    exactly this — but `_date_samples` in the wizard rolled a third, unguarded
    `DictReader`. The header parses fine (it is line 1), so `_select_file` gets
    past `read_header`, and the unmatched-profile branch then calls
    `_autodetect_date_format()` straight into the broken rows.
    """
    acct = _acct(service)
    # Header is well formed; row 2 opens a quote it never closes, so the reader
    # accumulates the remaining bytes into one field and trips field_size_limit.
    broken = ",".join(HEADER) + '\n2026-01-05,"' + ("x" * 200_000) + ",-10.00\n"
    path = tmp_path / "broken.csv"
    path.write_text(broken, encoding="utf-8")

    from finbreak.ui.import_wizard import ImportWizardWidget

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))

    widget._select_file(str(path))  # must not raise

    assert widget._error.text(), "the malformed file must surface a user-facing message"


def test_INV4_map_step_date_slots_survive_a_broken_body(qtbot, service, tmp_path):
    """The same broken body, reached from the BATCH ask step — where nothing
    guarded it (FIBR-0268).

    The file pick above can never leave a broken body ON the map step: its
    failure clears `_text` and refuses the file. A batch can. SCAN reads the
    file, no profile matches, and ASK re-shows the map step for it — and from
    there every date slot reads the body again. `_autodetect_date_format` and
    `_update_date_preview` both go through `_date_samples`, so before this fix
    the first of them raised a `ValueError` straight out of a Qt slot on the
    documented way to use the screen (change the Date column, change the
    format).
    """
    from finbreak.services.batch_import import BatchFile
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct = _acct(service)
    broken = ",".join(HEADER) + '\n2026-01-05,"' + ("x" * 200_000) + ",-10.00\n"

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))

    widget._ask_mapping(BatchFile(path=str(tmp_path / "b.csv"), source_text=broken))

    # Precondition: the body really is unreadable, so every leg below is testing
    # a guard that has something to catch (a readable body would pass vacuously).
    with pytest.raises(ValueError):
        widget._date_samples(widget._column_combos["date"].currentData())

    assert widget._stack.currentIndex() == 1, "the map step is shown, not crashed past"
    assert widget._error.text(), "the broken body surfaces a message"

    # The two map-step slots, each on the path a user actually takes.
    for slot in (
        lambda: widget._on_date_column_changed(0),
        widget._on_date_format_changed,
    ):
        widget._error.clear()
        slot()  # must not raise out of the slot
        assert widget._error.text(), "the broken body surfaces a message, every fire"
        assert widget._date_format.currentData() == "%Y-%m-%d", "picker unchanged"


# --------------------------------------------------------------------------- #
# INV-5a — the preview says WHICH rows the dedup will drop
# --------------------------------------------------------------------------- #
def test_INV5a_preview_marks_the_rows_dedup_will_drop(service, tmp_path):
    """A row that will not be imported must not be labelled "OK".

    `_fill_preview_table` set the Status cell to "OK" for every draft, and the
    dedup delta was exposed only as a COUNT (`new_count` / `duplicate_count`) that
    was never mapped back to rows. So the summary could read "1 new, 1 duplicate"
    while both rows showed OK, and the user had no way to see which of their
    transactions was about to be silently discarded. In a money app the row that
    is NOT going to land is the one worth pointing at.

    The kept set is already computed inside `_dedup` — it was just thrown away.
    """
    imp = ImportService(service.vault)
    acct = _acct(service)
    rows = [["2026-01-05", "Coffee", "-10.00"], ["2026-01-06", "Lunch", "-50.00"]]
    text = _csv(HEADER, rows)

    first = imp.preview(text, SINGLE, acct)
    assert first.duplicate_row_numbers == frozenset(), "nothing imported yet"
    imp.commit_import(first, "2026-01-05", "2026-01-06", "stmt.csv")

    # Re-importing the same file: both rows are now duplicates.
    again = imp.preview(text, SINGLE, acct)
    assert again.new_count == 0 and again.duplicate_count == 2
    assert again.duplicate_row_numbers == {d.row_number for d in again.drafts}, (
        "every draft the dedup will drop must be identifiable by row number"
    )

    # A file with one genuinely new row names only the repeat.
    mixed = _csv(HEADER, [rows[0], ["2026-01-07", "Dinner", "-90.00"]])
    third = imp.preview(mixed, SINGLE, acct)
    assert third.new_count == 1 and third.duplicate_count == 1
    dropped = [d for d in third.drafts if d.row_number in third.duplicate_row_numbers]
    assert [d.description for d in dropped] == ["Coffee"]


def test_FIBR0327_preview_honours_the_negative_style_preference(
    qtbot, service, tmp_path
):
    """FIBR-0327 — the preview's Amount column bypassed the shared money
    formatter, so it ignored the user's negative-amount style along with the
    grouping and the currency symbol. That is the last screen before an
    irreversible commit, and it showed money differently from every other screen.

    Asserted on the style the user actually chose, so the pref reaching the
    widget is what is being pinned — not merely that some formatter ran.
    """
    from finbreak.services.preferences import AmountPrefs
    from finbreak.ui.import_wizard import ImportWizardWidget

    acct = _acct(service)
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    path = _write_csv(
        tmp_path, "stmt.csv", HEADER, [["2026-01-05", "Coffee", "-10.00"]]
    )

    widget = ImportWizardWidget(
        service, amount_prefs=AmountPrefs(NegativeStyle.BRACKETS, True)
    )
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    widget._select_file(str(path))

    cell = cell_text(widget._preview_table, 0, 2)
    assert cell.startswith("(") and cell.endswith(")"), (
        "FIBR-0327: a user who chose bracketed negatives must see them here too.\n"
        f"  actual: {cell!r}"
    )
    assert cell == format_amount(Decimal("-10.00"), "ZAR", NegativeStyle.BRACKETS)


# --------------------------------------------------------------------------- #
# FIBR-0327 — an idle auto-lock must not escape a wizard slot
# --------------------------------------------------------------------------- #
_OFX_HEADER = (
    "OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
    "ENCODING:USASCII\r\nCHARSET:1252\r\nCOMPRESSION:NONE\r\nOLDFILEUID:NONE\r\n"
    "NEWFILEUID:NONE\r\n\r\n"
)


def _write_ofx(tmp_path: Path, name: str) -> str:
    """A one-transaction OFX. Only the account-match path matters here, so the
    body is the smallest thing ``OfxImporter`` accepts."""
    body = (
        _OFX_HEADER + "<OFX>\n"
        "<BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>\n"
        "<STMTRS><CURDEF>ZAR<BANKACCTFROM><BANKID>250655<ACCTID>1234567890"
        "<ACCTTYPE>CHECKING</BANKACCTFROM>\n"
        "<BANKTRANLIST><DTSTART>20260101\n<DTEND>20260131\n"
        "<STMTTRN>\n<TRNTYPE>DEBIT\n<DTPOSTED>20260105\n<TRNAMT>-10.00\n"
        "<NAME>shop\n<FITID>F1\n</STMTTRN>\n</BANKTRANLIST>\n"
        "<LEDGERBAL><BALAMT>0.00<DTASOF>20260131</LEDGERBAL>\n"
        "</STMTRS></STMTTRNRS></BANKMSGSRSV1>\n</OFX>\n"
    )
    (tmp_path / name).write_bytes(body.encode())
    return str(tmp_path / name)


def _seed_csv_preview(widget, service, tmp_path, accounts):
    """Drive the wizard to the preview step, pointed at the first account."""
    current, _other = accounts
    ImportService(service.vault).save_profile("MyBank", HEADER, SINGLE)
    path = _write_csv(
        tmp_path, "stmt.csv", HEADER, [["2026-01-05", "Coffee", "-10.00"]]
    )
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(current))
    widget._select_file(str(path))
    assert widget._preview is not None, "the fixture did not reach the preview step"


def _case_refill_account_combos(widget, service, tmp_path, monkeypatch, accounts):
    return widget._refill_account_combos


def _case_pick_file(widget, service, tmp_path, monkeypatch, accounts):
    # An OFX file, deliberately not a CSV. The CSV branch routes its vault reads
    # through a `FinbreakError` handler already, so that leg would pass whether
    # or not this slot is guarded. OFX reaches `_apply_account_match`, which sits
    # outside every try on this path — measured: with a CSV here, removing the
    # guard did not turn the test red.
    path = _write_ofx(tmp_path, "stmt.ofx")
    monkeypatch.setattr(
        "finbreak.ui.import_wizard.QFileDialog.getOpenFileNames",
        staticmethod(lambda *a, **k: ([path], "")),
    )
    return widget._on_pick_file


def _case_ofx_statement_changed(widget, service, tmp_path, monkeypatch, accounts):
    widget._select_file(_write_ofx(tmp_path, "stmt.ofx"))
    assert widget._ofx_statements, "the fixture parsed no OFX statement"
    return lambda: widget._on_ofx_statement_changed(0)


def _case_pdf_password(widget, service, tmp_path, monkeypatch, accounts):
    # The decrypt itself is not under test — the vault read that follows it is.
    # Hand the slot plaintext and a dialog that says "remember".
    monkeypatch.setattr(widget, "_try_decrypt", lambda data, password: b"%PDF-1.4\n")
    dialog = SimpleNamespace(password=lambda: "hunter2", remember=lambda: True)
    return lambda: widget._on_pdf_password(dialog, b"encrypted")


def _case_pdf_table_changed(widget, service, tmp_path, monkeypatch, accounts):
    widget._pdf_candidates = [[HEADER, ["2026-01-05", "Coffee", "-10.00"]]]
    return lambda: widget._on_pdf_table_changed(0)


def _case_confirm_account_changed(widget, service, tmp_path, monkeypatch, accounts):
    _seed_csv_preview(widget, service, tmp_path, accounts)
    _current, other = accounts
    combo = widget._confirm_account_combo
    index = combo.findData(other)
    assert index >= 0, "the destination combo never listed the other account"
    # Point it at the OTHER account without firing the slot, so the re-target
    # happens after the lock rather than during setup.
    with QSignalBlocker(combo):
        combo.setCurrentIndex(index)
    return lambda: widget._on_confirm_account_changed(index)


def _case_import_carries_stored_password(
    widget, service, tmp_path, monkeypatch, accounts
):
    _seed_csv_preview(widget, service, tmp_path, accounts)
    # The rows commit, and the vault locks before the password is saved
    # — the one leg whose guard sits AFTER the work has already succeeded.
    from finbreak.services.import_ import ImportResult

    monkeypatch.setattr(
        widget._imports,
        "commit_import",
        lambda *a, **k: ImportResult(
            inserted_count=0, duplicate_count=0, error_count=0, period_recorded=False
        ),
    )
    widget._remember_pw = "hunter2"
    return widget._on_import


def _at_map_step(widget, tmp_path, accounts):
    """An unmatched CSV, so the map step shows with its columns guessed."""
    current, _other = accounts
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(current))
    path = _write_csv(tmp_path, "odd.csv", HEADER, [["2026-01-05", "Coffee", "-10.00"]])
    widget._select_file(str(path))
    assert widget._stack.currentIndex() == 1, "the fixture did not reach the map step"


def _case_map_next_named(widget, service, tmp_path, monkeypatch, accounts):
    # FIBR-0389 B2: a named layout reaches save_profile before the preview.
    _at_map_step(widget, tmp_path, accounts)
    widget._profile_name.setText("MyBank")
    return widget._on_map_next


def _case_map_next_unnamed(widget, service, tmp_path, monkeypatch, accounts):
    _at_map_step(widget, tmp_path, accounts)
    return widget._on_map_next


def _case_date_format_changed(widget, service, tmp_path, monkeypatch, accounts):
    # Reads no vault today; here so a later vault read on this path is caught.
    _at_map_step(widget, tmp_path, accounts)
    combo = widget._date_format
    return lambda: combo.setCurrentIndex((combo.currentIndex() + 1) % combo.count())


def _case_preview_back(widget, service, tmp_path, monkeypatch, accounts):
    # Reads no vault today; here so a later vault read on this path is caught.
    _seed_csv_preview(widget, service, tmp_path, accounts)
    return widget._back_button.click


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param(_case_map_next_named, id="map_next_named"),
        pytest.param(_case_map_next_unnamed, id="map_next_unnamed"),
        pytest.param(_case_date_format_changed, id="date_format_changed"),
        pytest.param(_case_preview_back, id="preview_back"),
        pytest.param(_case_refill_account_combos, id="refill_account_combos"),
        pytest.param(_case_pick_file, id="on_pick_file"),
        pytest.param(_case_ofx_statement_changed, id="on_ofx_statement_changed"),
        pytest.param(_case_pdf_password, id="on_pdf_password"),
        pytest.param(_case_pdf_table_changed, id="on_pdf_table_changed"),
        pytest.param(_case_confirm_account_changed, id="on_confirm_account_changed"),
        pytest.param(_case_import_carries_stored_password, id="on_import"),
    ],
)
def test_FIBR0327_an_auto_lock_never_escapes_a_wizard_slot(
    qtbot, service, tmp_path, monkeypatch, setup
):
    """Every wizard entry point that reads the vault must survive an idle
    auto-lock (2026-08-31 audit).

    The vault locks on an idle timer, so any service call can raise
    ``VaultLockedError`` at any moment. Raising one out of a Qt slot is the
    crash class FIBR-0212 exists to stop, and these slots reach the vault
    through helpers sitting OUTSIDE the ``try`` their caller does have —
    several through no ``try`` at all.

    The lock is a real ``service.lock()`` rather than a patched method, so each
    leg meets the state an actual auto-lock leaves behind: setup runs against a
    live vault, the vault locks, and only then does the slot run.

    The accounts are created BEFORE the widget on purpose — the combos are
    filled in ``__init__``, and seeding afterwards leaves the destination combo
    empty, which makes the re-target leg return early and pass whether or not
    the guard is there.

    The review named two sites; re-derived against current source there are
    seven, reached from these entry points.
    """
    from finbreak.ui.import_wizard import ImportWizardWidget

    accounts = _two_accounts(service)
    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    invoke = setup(widget, service, tmp_path, monkeypatch, accounts)

    service.lock()
    assert not service.vault.is_open, "the fixture did not actually lock the vault"

    try:
        invoke()
    except VaultLockedError as exc:  # pragma: no cover - the defect under test
        pytest.fail(
            "FIBR-0327: an idle auto-lock escaped this wizard slot into Qt, "
            "which is the crash class FIBR-0212 exists to stop.\n"
            f"  raised: {exc!r}"
        )


def test_FIBR0328_custom_date_format_field_has_an_accessible_name(qtbot, service):
    """The custom date-format field carries an accessible name (2026-08-31
    audit, LOW/INFO).

    Its form row is ``addRow("", ...)`` — deliberately unlabelled, because it
    belongs to the Date format combo above it. But an empty label is not a
    buddy, so it is the one field on that step a screen reader could not name.
    """
    from finbreak.ui.import_wizard import ImportWizardWidget

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    assert widget._date_format_custom.accessibleName() != ""


# --------------------------------------------------------------------------- #
# INV-12 (FIBR-0361) — a saved profile written by an OLDER RELEASE still matches
#
# Every profile test above saves and matches within one build, so a change to
# signature_for or to the stored column layout would pass them all while every
# user's saved bank layouts silently stopped auto-applying after an update. The
# fixture is a .fbk written by v0.1.12's own save_profile + export_backup (see
# tests/fixtures/backup_restore/README.md), restored here by today's build.
# --------------------------------------------------------------------------- #
_OLD_PROFILE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "backup_restore"


def _load_old_profile_fixture_module():
    """Load ``_generate_fibr0361_fixture.py`` by path, so the header, mapping and
    passwords come from the one place that wrote the fixture."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_fibr0361_old_profile_fixture",
        _OLD_PROFILE_DIR / "_generate_fibr0361_fixture.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_INV12_profile_saved_by_an_earlier_release_still_matches(tmp_path):
    from finbreak.services.backup import BackupService

    old = _load_old_profile_fixture_module()
    fbk = _OLD_PROFILE_DIR / "v0.1.12-schema8-import-profile.fbk"
    assert fbk.exists(), f"missing fixture: {fbk} — see its README to regenerate"

    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    auth = AuthService(dest_dir / "vault.db", dest_dir / "vault.kdf.json")
    new_master = "fibr0361-restored-new-master-pw"
    BackupService(auth.vault, auth).restore_backup(fbk, old.BACKUP_PASSWORD, new_master)
    assert auth.unlock(bytearray(new_master, "utf-8")) is True
    try:
        profile = ImportService(auth.vault).match_profile(list(old.HEADER))
        assert profile is not None, (
            "a profile saved by v0.1.12 no longer matches its own bank's header "
            "under today's signature_for — every saved bank layout would stop "
            "auto-applying after an update"
        )
        assert profile.name == old.PROFILE_NAME

        mapping = profile.column_mapping()
        expected = ColumnMapping(
            date_column=old.DATE_COLUMN,
            description_column=old.DESCRIPTION_COLUMN,
            amount_column=None,
            debit_column=old.DEBIT_COLUMN,
            credit_column=old.CREDIT_COLUMN,
            date_format=old.DATE_FORMAT,
            invert_amount=False,
        )
        assert mapping == expected, (
            f"the v0.1.12 profile's mapping did not survive into today's build\n"
            f"  expected: {expected}\n  actual:   {mapping}"
        )

        # The outcome a user sees: the old profile still parses their statement.
        text = (
            ",".join(old.HEADER) + "\n"
            "03/02/2026,Coffee,12.50,,987.50\n"
            "04/02/2026,Salary,,300.00,1287.50\n"
        )
        result = CsvImporter().parse(text, mapping, 2)
        assert result.errors == []
        got = [(d.occurred_on, d.amount_minor, d.description) for d in result.drafts]
        assert got == [
            ("2026-02-03", -1250, "Coffee"),
            ("2026-02-04", 30000, "Salary"),
        ]
    finally:
        auth.lock()


def test_FIBR0406_a_non_utf8_file_is_refused_in_plain_words(service, tmp_path):
    """A statement saved in another encoding showed the codec's own text in
    the wizard ("'utf-8' codec can't decode byte 0xe9 in position ...")."""
    path = tmp_path / "latin1.csv"
    path.write_bytes(
        "Date,Details,Amount\n2026-01-05,Caf\u00e9,-1.00\n".encode("latin-1")
    )
    with pytest.raises(ValueError) as excinfo:
        ImportService(service.vault).read_file(str(path))
    message = str(excinfo.value)
    assert "codec" not in message and "0xe9" not in message, message
    assert "UTF-8" in message, message


def test_FIBR0494_a_csv_over_the_row_cap_is_refused():
    """security-model INV-5b promises a 100 000-row cap; the CSV reader had
    none, so a 16 MiB file of short rows became millions of dicts."""
    from finbreak.importers.csv_importer import read_rows

    header = "Date,Details,Amount\n"
    at_cap = header + "2026-01-01,x,1.00\n" * 100_000
    assert len(read_rows(at_cap)) == 100_000, "exactly the cap is allowed"
    with pytest.raises(ValueError, match="too many rows"):
        read_rows(at_cap + "2026-01-01,x,1.00\n")


def test_FIBR0494_a_picked_named_pipe_is_refused_not_waited_on(service, tmp_path):
    """``open()`` on a named pipe waits for a writer, forever, on the GUI
    thread. It is refused as unreadable instead."""
    import os
    import threading

    if not hasattr(os, "mkfifo"):
        pytest.skip("no named pipes on this platform")
    fifo = tmp_path / "statement.csv"
    os.mkfifo(fifo)
    outcome: list[BaseException | bytes] = []

    def read() -> None:
        try:
            outcome.append(ImportService(service.vault).read_file_bytes(str(fifo)))
        except BaseException as exc:  # handed to the assertion below
            outcome.append(exc)

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    worker.join(timeout=5)
    if worker.is_alive():
        # Release the blocked open() so the thread ends, then fail.
        with open(fifo, "wb"):
            pass
        worker.join(timeout=5)
        pytest.fail("reading a named pipe blocked waiting for a writer")
    assert len(outcome) == 1 and isinstance(outcome[0], ValueError), outcome
    assert "could not be read" in str(outcome[0])
