"""Feature-conformance tests — statement date-format auto-detect + confirm.

Enforces `docs/specs/FIBR-0146.md`. Three layers:

* the pure detector `detect_date_format` (no Qt, plain strings — the heart);
* the `CsvImporter.parse` friendly per-row date error (D3/INV-3);
* the `ImportService.validate_mapping` empty-format reject (D4 — the
  `strptime("", "")` -> 1900-01-01 trap);
* the `ImportWizardWidget` picker / auto-detect / live-preview / banner
  (`qtbot`, D4-D8/INV-1/INV-4/INV-5).

Every vault uses `tmp_path`; fixtures are tiny in-repo strings — no real
statements, no network (testing.md § 6).
"""

from __future__ import annotations

import ast
import sys
import warnings

import pytest

# --------------------------------------------------------------------------- #
# Layer 1 — the pure detector (detect_date_format). No Qt, plain strings.      #
# --------------------------------------------------------------------------- #


def test_day_first_numeric_disambiguated_by_day_gt_12():
    """The tester's shape: DD-first with a day > 12 rules out month-first."""
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(["20/07/2026", "21/07/2026", "31/07/2026", "02/08/2026"])
    assert guess.fmt == "%d/%m/%Y"
    assert guess.ambiguous is False


def test_iso_and_slashed_iso():
    from finbreak.importers.date_detect import detect_date_format

    assert detect_date_format(["2026-07-20"]).fmt == "%Y-%m-%d"
    assert detect_date_format(["2026/07/20"]).fmt == "%Y/%m/%d"


def test_month_first_us_disambiguated_by_second_field_gt_12():
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(["07/20/2026", "07/21/2026"])
    assert guess.fmt == "%m/%d/%Y"
    assert guess.ambiguous is False


def test_dotted_both_directions():
    from finbreak.importers.date_detect import detect_date_format

    assert detect_date_format(["20.07.2026"]).fmt == "%d.%m.%Y"
    assert detect_date_format(["07.20.2026"]).fmt == "%m.%d.%Y"


def test_dotted_all_days_le_12_is_ambiguous():
    """A US-dotted statement must not be read day-first silently — the tie fires."""
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(["05.06.2026", "07.08.2026"])
    assert guess.fmt == "%d.%m.%Y"  # fixed-order winner
    assert guess.ambiguous is True


@pytest.mark.parametrize(
    "month_column",
    [
        ["20 May 2026", "21 May 2026", "22 May 2026"],  # the reported case
        ["03 May 2026", "04 May 2026"],  # days <= 12 too: still not day/month
        ["01 Sep 2026"],  # Sep/September differ, so %B does not tie here
    ],
)
def test_FIBR0264_named_month_tie_that_reads_identically_is_not_ambiguous(month_column):
    """A May statement fired the day/month nudge (FIBR-0264). English spells the
    abbreviated and full month name identically, so `%d %b %Y` and `%d %B %Y`
    both parse every row and tie on count — but they read every row to the SAME
    date, so there is nothing for the user to check. The nudge says "the day and
    month might be the other way around", which is not the axis this tie is on.
    A monthly statement is normal input, not a corner case."""
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(month_column)
    assert guess.fmt == "%d %b %Y", "the fixed-order winner is unchanged"
    assert guess.ambiguous is False, (
        f"{month_column[0]!r}: both candidates read this identically, so the "
        "day/month nudge describes a problem that isn't there"
    )


def test_FIBR0264_a_tie_that_reads_DIFFERENTLY_is_still_ambiguous():
    """The other half, and the one that must not regress: when the tied
    candidates disagree about what date a row is, the nudge is exactly right.
    Asserted as dates, not just the flag — the flag is only meaningful because
    these two readings differ."""
    from datetime import datetime

    from finbreak.importers.date_detect import detect_date_format

    column = ["05/06/2026", "07/08/2026"]
    assert datetime.strptime(column[0], "%d/%m/%Y") != datetime.strptime(
        column[0], "%m/%d/%Y"
    ), "precondition: these two really do read the same cell as different days"
    guess = detect_date_format(column)
    assert guess.fmt == "%d/%m/%Y"
    assert guess.ambiguous is True


def test_two_digit_year_ambiguity_fires_the_nudge():
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(["05/06/26", "07/08/26"])
    assert guess.fmt == "%d/%m/%y"
    assert guess.ambiguous is True


def test_ambiguous_all_days_le_12_winner_is_fixed_order():
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(["05/06/2026", "07/08/2026"])
    assert guess.ambiguous is True
    assert guess.fmt == "%d/%m/%Y"  # day-first, ahead of %m/%d/%Y in the list


def test_named_month_variants():
    from finbreak.importers.date_detect import detect_date_format

    assert detect_date_format(["20 Jul 2026"]).fmt == "%d %b %Y"
    assert detect_date_format(["20 July 2026"]).fmt == "%d %B %Y"
    assert detect_date_format(["Jul 20, 2026"]).fmt == "%b %d, %Y"
    assert detect_date_format(["20-Jul-2026"]).fmt == "%d-%b-%Y"


def test_two_and_four_digit_year_cleanly_separated_no_guard():
    """`%Y` needs 4 digits, `%y` 2 — strptime separates them, no year window."""
    from finbreak.importers.date_detect import detect_date_format

    two = detect_date_format(["20/07/26"])
    assert two.fmt == "%d/%m/%y"
    assert two.ambiguous is False

    four = detect_date_format(["20/07/2026"])
    assert four.fmt == "%d/%m/%Y"

    # A dashed 2-digit year is slash-only in the known list -> unmatched.
    assert detect_date_format(["20-07-26"]).fmt is None


def test_no_match_returns_none():
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(["not a date", "banana"])
    assert guess.fmt is None
    assert guess.ambiguous is False


def test_empty_and_blank_samples_return_none():
    from finbreak.importers.date_detect import detect_date_format

    assert detect_date_format([]).fmt is None
    assert detect_date_format(["", "  "]).fmt is None


def test_one_junk_row_does_not_veto_the_guess():
    """A single garbage cell must not stop the majority format winning."""
    from finbreak.importers.date_detect import detect_date_format

    guess = detect_date_format(["20/07/2026", "21/07/2026", "junk", "31/07/2026"])
    assert guess.fmt == "%d/%m/%Y"


def test_determinism_independent_of_sample_order():
    from finbreak.importers.date_detect import detect_date_format

    samples = ["05/06/2026", "07/08/2026", "09/10/2026"]
    first = detect_date_format(samples)
    second = detect_date_format(list(reversed(samples)))
    assert first == second


def test_clock_free_far_past_and_far_future(monkeypatch):
    """INV-2 falsifier: a hidden year window / date.today() would flip a
    decades-out year. Both a 1998 and a 2099 column must read day-first."""
    from datetime import datetime

    from finbreak.importers import date_detect
    from finbreak.importers.date_detect import detect_date_format

    # Poison the clock through the name the module binds: `datetime`, whose
    # `strptime` the detector needs and whose `now` / `today` it must not call.
    # No `raising=False`: if the module stops binding `datetime`, this fails.
    class _NoClock(datetime):
        @classmethod
        def now(cls, tz=None):  # pragma: no cover - must never be called
            raise AssertionError("detector must not read the clock (INV-2)")

        @classmethod
        def today(cls):  # pragma: no cover - must never be called
            raise AssertionError("detector must not read the clock (INV-2)")

    monkeypatch.setattr(date_detect, "datetime", _NoClock)
    assert detect_date_format(["20/07/1998", "21/07/1998"]).fmt == "%d/%m/%Y"
    assert detect_date_format(["20/07/2099", "21/07/2099"]).fmt == "%d/%m/%Y"


def test_known_formats_are_ordered_iso_first_then_day_first():
    """INV-2: the list order is the ambiguity tiebreak, so ISO precedes the
    numeric day/month variants and day-first precedes month-first."""
    from finbreak.importers.date_detect import KNOWN_DATE_FORMATS

    fmts = [fmt for _example, fmt in KNOWN_DATE_FORMATS]
    assert fmts[0] == "%Y-%m-%d"
    assert fmts.index("%d/%m/%Y") < fmts.index("%m/%d/%Y")
    # Every example renders the fixed reference date 2026-07-20 (day 20, month 07).
    for example, fmt in KNOWN_DATE_FORMATS:
        from datetime import datetime

        parsed = datetime.strptime(example, fmt).date()
        assert (parsed.day, parsed.month) == (20, 7)
        assert parsed.year in (2026, 26)


# --------------------------------------------------------------------------- #
# Layer 2 — CsvImporter.parse friendly per-row date error (D3/INV-3).          #
# --------------------------------------------------------------------------- #


def _single_mapping(date_format: str = "%Y-%m-%d"):
    from finbreak.models import ColumnMapping

    return ColumnMapping("Date", "Details", "Amount", None, None, date_format, False)


def _csv(rows: list[list[str]]) -> str:
    header = "Date,Details,Amount\n"
    return header + "".join(",".join(r) + "\n" for r in rows)


def test_csv_bad_date_yields_friendly_rowerror_no_parser_internals():
    """INV-3: a row the format can't read surfaces `could not read the date
    "<raw>"` — the raw value, never the strptime/`%`-format internals."""
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(
        _csv([["20/07/2026", "Coffee", "-10.00"]]), _single_mapping(), 2
    )
    assert len(result.errors) == 1
    reason = str(result.errors[0].reason)
    assert reason == 'could not read the date "20/07/2026"'
    assert "does not match format" not in reason
    # No parser format token leaks (a junk cell may embed a bare '%', so check
    # for the tokens, not a lone percent sign).
    for token in ("%Y", "%m", "%d", "%y", "%b", "%B"):
        assert token not in reason


def test_csv_percent_in_junk_date_cell_still_no_token_leak():
    """A cell like `50%` embeds a literal '%' in <raw> without a parser leak."""
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(
        _csv([["50%", "Coffee", "-10.00"]]), _single_mapping(), 2
    )
    assert str(result.errors[0].reason) == 'could not read the date "50%"'
    for token in ("%Y", "%m", "%d"):
        assert token not in str(result.errors[0].reason)


def test_csv_empty_date_cell_says_the_cell_is_empty():
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(_csv([["", "Coffee", "-10.00"]]), _single_mapping(), 2)
    assert str(result.errors[0].reason) == "the date cell is empty"


def test_csv_amount_error_text_unregressed():
    """The date-parse split must not change the amount-error message (D3).

    INV-3 covers the amount branch too, and this test used to assert only that
    the reason was non-empty and said nothing about dates — which a raw
    `[<class 'decimal.ConversionSyntax'>]` satisfies, and that is exactly what
    shipped (FIBR-0271). Now it asserts the message a person can act on.
    """
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(
        _csv([["2026-07-20", "Coffee", "not-a-number"]]), _single_mapping(), 2
    )
    assert len(result.errors) == 1
    reason = str(result.errors[0].reason)
    assert "date" not in reason.lower()
    assert reason == 'could not read the amount "not-a-number"'
    for leak in ("decimal", "Decimal", "class ", "Traceback", "Syntax"):
        assert leak not in reason, f"parser internals leaked: {reason!r}"


def test_FIBR0497_a_long_number_in_an_unreadable_cell_is_masked():
    """A column holding an account or card number, mapped as the date or the
    amount by mistake, put the whole number in the error. The echo keeps only
    its last four digits, as the Accounts screen does. Synthetic numbers."""
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(
        _csv(
            [
                ["9876543210", "Coffee", "-10.00"],
                ["2026-07-20", "Coffee", "4000-1234-5678-9010"],
            ]
        ),
        _single_mapping(),
        2,
    )
    reasons = [str(e.reason) for e in result.errors]
    assert reasons == [
        'could not read the date "•••• 3210"',
        'could not read the amount "•••• 9010"',
    ]


# FIBR-0547: synthetic numbers only. Every grouping a printed number uses must
# join its digits into one number, and a date must come through readable.
_NBSP = "\u00a0"


@pytest.mark.parametrize(
    "grouped",
    [
        "4000.1234.5678.9010",
        "4000/1234/5678/9010",
        "4000\t1234\t5678\t9010",
        f"4000{_NBSP}1234{_NBSP}5678{_NBSP}9010",
        "4000  1234  5678  9010",
        "4000 - 1234 - 5678 - 9010",
        "4000\u20131234\u20135678\u20139010",
    ],
)
def test_FIBR0547_a_number_grouped_by_any_separator_is_masked(grouped):
    from finbreak.text import mask_long_numbers

    assert mask_long_numbers(f"CARD {grouped} SHOP") == "CARD •••• 9010 SHOP"


@pytest.mark.parametrize(
    "date",
    [
        "2024-01-15",
        "2024/01/15",
        "15/01/2024",
        "15.01.2024",
        "01-15-2024",
        "15/01/24",
        "20240115",
    ],
)
def test_FIBR0547_a_date_is_not_masked(date):
    from finbreak.text import mask_long_numbers

    assert mask_long_numbers(f"PAID {date} REF 123456") == (
        f"PAID {date} REF •••• 3456"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2024-01-15 9876543210", "2024-01-15 •••• 3210"),  # a date then a number
        ("2024-13-45", "•••• 1345"),  # no such day: a number
        ("99999999", "•••• 9999"),  # eight digits, not a day
        ("1234.56", "1234.56"),  # an amount's decimal part is not counted
        ("123456.78", "•••• 3456.78"),
        ("12345", "12345"),
        ("123456", "•••• 3456"),
        # A date joined to more digits is part of a number, not a date.
        ("4000 20240115 9010", "•••• 9010"),
        ("40001234  20240115", "•••• 0115"),
        ("1234\u201320240115", "•••• 0115"),
        ("1234-2024-01-15", "•••• 0115"),
        ("18991231", "•••• 1231"),  # outside 1900-2099
        # A date range keeps both dates; an impossible date is still named.
        ("01/01/2024-31/01/2024", "01/01/2024-31/01/2024"),
        ("31/02/2024", "31/02/2024"),
        # Any run of grouping characters joins; two amounts stay two amounts.
        ("4000    1234    5678    9010", "•••• 9010"),
        ("100.00 200.00", "100.00 200.00"),
        ("5555.6666.77", "•••• 6677"),
        ("12.34.56.78.90", "•••• 7890"),  # pairs grouped by dots
        ("100.00 123456", "100.00 •••• 3456"),
        # A digit joined after a date makes it part of a number too.
        ("2024-01-15-1234", "•••• 1234"),
        ("20240115 9010", "•••• 9010"),
    ],
)
def test_FIBR0547_edges_of_the_date_and_amount_rules(text, expected):
    from finbreak.text import mask_long_numbers

    assert mask_long_numbers(text) == expected


def test_FIBR0547_a_date_the_format_cannot_read_is_named_whole():
    """INV-3: the error names the value it could not read. A mapping set to
    day-first meets ISO and compact dates; each is echoed as written."""
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(
        _csv(
            [
                ["2024-01-15", "Coffee", "-10.00"],
                ["20240115", "Coffee", "-10.00"],
                ["1234.5678.9012", "Coffee", "-10.00"],
            ]
        ),
        _single_mapping("%d/%m/%Y"),
        2,
    )
    assert [str(e.reason) for e in result.errors] == [
        'could not read the date "2024-01-15"',
        'could not read the date "20240115"',
        'could not read the date "•••• 9012"',
    ]


def test_csv_empty_amount_cell_says_the_cell_is_empty():
    """The empty-cell case gets its own sentence, as the date branch does —
    `could not read the amount ""` names nothing the user can look for."""
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(
        _csv([["2026-07-20", "Coffee", ""]]), _single_mapping(), 2
    )
    assert str(result.errors[0].reason) == "the amount cell is empty"


def test_csv_debit_credit_junk_amount_is_friendly_too_INV3():
    """The debit/credit style builds its Decimal in a different helper, so it
    needs its own leg — the same raw `InvalidOperation` escaped from there."""
    from finbreak.importers.csv_importer import CsvImporter
    from finbreak.models import ColumnMapping

    mapping = ColumnMapping(
        "Date", "Details", None, "Debit", "Credit", "%Y-%m-%d", False
    )
    text = "Date,Details,Debit,Credit\n2026-07-20,Coffee,not-a-number,\n"
    result = CsvImporter().parse(text, mapping, 2)
    assert str(result.errors[0].reason) == 'could not read the amount "not-a-number"'


def test_csv_valid_row_still_parses_INV6():
    """INV-6 no-regression anchor: the happy path is unchanged."""
    from finbreak.importers.csv_importer import CsvImporter

    result = CsvImporter().parse(
        _csv([["2026-07-20", "Coffee", "-10.00"]]), _single_mapping(), 2
    )
    assert result.errors == []
    assert len(result.drafts) == 1
    assert result.drafts[0].occurred_on == "2026-07-20"
    assert result.drafts[0].amount_minor == -1000


# --------------------------------------------------------------------------- #
# Layer 3 — validate_mapping empty-format reject (D4, the 1900-01-01 trap).    #
# --------------------------------------------------------------------------- #


def test_empty_date_format_is_the_1900_trap():
    """Documents WHY the empty format is rejected: strptime('', '') succeeds and
    returns 1900-01-01, so a blank date cell under an empty format would import a
    phantom date rather than error."""
    from datetime import datetime

    assert datetime.strptime("", "").date().isoformat() == "1900-01-01"


@pytest.mark.parametrize("bad_format", ["", "   "])
def test_validate_mapping_rejects_empty_date_format(bad_format):
    from finbreak.models import ColumnMapping
    from finbreak.services.import_ import ImportService

    mapping = ColumnMapping("Date", "Details", "Amount", None, None, bad_format, False)
    with pytest.raises(ValueError, match="choose a date format"):
        ImportService.validate_mapping(mapping, ["Date", "Details", "Amount"])


def test_validate_mapping_accepts_a_real_date_format():
    from finbreak.models import ColumnMapping
    from finbreak.services.import_ import ImportService

    mapping = ColumnMapping("Date", "Details", "Amount", None, None, "%d/%m/%Y", False)
    ImportService.validate_mapping(mapping, ["Date", "Details", "Amount"])  # no raise


@pytest.mark.skipif(
    sys.version_info >= (3, 15),
    reason="CPython 3.15 changes year-less strptime (gh-70647); this records "
    "the stdlib trap, and the rejection test below is what guards finbreak",
)
def test_FIBR0273_year_less_format_is_the_same_1900_trap():
    """Precondition for the rejection below: a year-less format does NOT fail —
    it silently succeeds and dates the row 1900, which is why validation has to
    catch it. (CPython also warns here: 3.15 will change this to an exception or
    a different default year, so the rejection closes both halves.)

    This asserts CPython's behaviour, not finbreak's, so it is bound to the
    interpreters that have it."""
    from datetime import datetime

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        assert datetime.strptime("20/07", "%d/%m").date().isoformat() == "1900-07-20"


@pytest.mark.parametrize(
    "bad_format",
    ["%d/%m", "%m/%d", "%d.%m", "%d %b", "  %d/%m  ", "%%Y/%d/%m"],
)
def test_FIBR0273_validate_mapping_rejects_a_year_less_date_format(bad_format):
    """A format with no year token files the WHOLE statement in 1900 — the same
    trap the empty format was closed for, reached by a different route. `%%Y` is
    a literal percent followed by a literal Y, not a year, so a substring check
    for "%Y" would wrongly accept the last case."""
    from finbreak.models import ColumnMapping
    from finbreak.services.import_ import ImportService

    mapping = ColumnMapping("Date", "Details", "Amount", None, None, bad_format, False)
    with pytest.raises(ValueError, match="no year"):
        ImportService.validate_mapping(mapping, ["Date", "Details", "Amount"])


@pytest.mark.parametrize(
    "good_format",
    ["%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d %b %Y", "%b %d, %Y", "%G-W%V-%u", "%x"],
)
def test_FIBR0273_year_bearing_formats_still_accepted_INV4(good_format):
    """INV-4 capability preserved: the rejection must not cost a layout that DOES
    carry a year. `%y` (2-digit), `%G` (ISO year) and `%x` (locale date) all read
    a year from the file, so all three stay importable through "Custom…" — a
    check that only knew `%Y` would silently remove them."""
    from finbreak.models import ColumnMapping
    from finbreak.services.import_ import ImportService

    mapping = ColumnMapping("Date", "Details", "Amount", None, None, good_format, False)
    ImportService.validate_mapping(mapping, ["Date", "Details", "Amount"])  # no raise


# --------------------------------------------------------------------------- #
# Layer 4 — the wizard picker / auto-detect / live preview / banner (qtbot).   #
# --------------------------------------------------------------------------- #
from collections.abc import Iterator  # noqa: E402
from pathlib import Path  # noqa: E402

from conftest import _PW, _acct, wait_for_pdf_read  # noqa: E402
from finbreak.errors import UserMessage  # noqa: E402
from finbreak.models import ColumnMapping  # noqa: E402
from finbreak.services.auth import AuthService  # noqa: E402

HEADER = ["Date", "Details", "Amount"]
_DAY_FIRST = [["20/07/2026", "Coffee", "-10.00"], ["21/07/2026", "Tea", "-5.00"]]


@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


def _write(tmp_path: Path, header: list[str], rows: list[list[str]]) -> str:
    text = ",".join(header) + "\n" + "".join(",".join(r) + "\n" for r in rows)
    path = tmp_path / "stmt.csv"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _wizard(qtbot, service, acct):
    from finbreak.ui.import_wizard import ImportWizardWidget

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    return widget


def test_autodetect_seeds_picker_day_first(qtbot, service, tmp_path):
    """The tester's bug: day-first dates now pre-select %d/%m/%Y, not the old
    ISO default — so the import lands rows instead of 165 errors."""
    acct = _acct(service)
    path = _write(tmp_path, HEADER, _DAY_FIRST)
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)

    assert widget._stack.currentIndex() == 1, "unmatched -> map step"
    assert widget._date_format.currentData() == "%d/%m/%Y"


def test_regression_end_to_end_day_first_imports_rows(qtbot, service, tmp_path):
    """The whole point: a day-first statement imports cleanly (was all-errors)."""
    from finbreak.repositories.transactions import TransactionRepository

    acct = _acct(service)
    conn = service.vault.connection
    path = _write(tmp_path, HEADER, _DAY_FIRST)
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)
    # Map the non-date roles (date column defaults to header[0] = "Date").
    widget._column_combos["description"].setCurrentIndex(
        widget._column_combos["description"].findData("Details")
    )
    widget._amount_style.setCurrentIndex(widget._amount_style.findData("single"))
    widget._column_combos["amount"].setCurrentIndex(
        widget._column_combos["amount"].findData("Amount")
    )
    widget._map_next_button.click()

    assert widget._error.text() == ""
    assert widget._preview.new_count == 2 and len(widget._preview.errors) == 0
    # INV-1: detection + preview commit NOTHING — the vault is still empty until
    # the explicit Import press (the irreversible write is the user's alone).
    assert TransactionRepository(conn).count_for_account(acct) == 0
    widget._import_button.click()
    assert TransactionRepository(conn).count_for_account(acct) == 2


def test_live_preview_reads_dates_and_flips_on_wrong_format(qtbot, service, tmp_path):
    acct = _acct(service)
    path = _write(tmp_path, HEADER, [["20/07/2026", "Coffee", "-10.00"]])
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)

    assert "2026-07-20" in widget._date_preview.text()
    assert "Dates read as" in widget._date_preview.text()
    # Force a wrong format -> the "couldn't be read" fallback.
    widget._date_format.setCurrentIndex(widget._date_format.findData("%m/%d/%Y"))
    assert "couldn't be read" in widget._date_preview.text()


def test_ambiguity_nudge_shows_then_clears_on_manual_pick(qtbot, service, tmp_path):
    acct = _acct(service)
    path = _write(
        tmp_path, HEADER, [["05/06/2026", "A", "-1.00"], ["07/08/2026", "B", "-2.00"]]
    )
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)

    assert widget._date_format.currentData() == "%d/%m/%Y"
    assert "the other way around" in widget._date_preview.text(), "ambiguity nudge"
    # A manual pick clears the nudge (never stale against a hand-chosen format).
    widget._date_format.setCurrentIndex(widget._date_format.findData("%m/%d/%Y"))
    assert "the other way around" not in widget._date_preview.text()


def test_two_preview_fallbacks_blank_and_junk(qtbot, service, tmp_path):
    acct = _acct(service)
    # All-blank date column -> "No dates found".
    blank = _write(tmp_path, HEADER, [["", "A", "-1.00"]])
    widget = _wizard(qtbot, service, acct)
    widget._select_file(blank)
    assert "No dates found" in widget._date_preview.text()

    # Junk (non-date) column -> "couldn't be read", picker stays at ISO default.
    junk_path = tmp_path / "junk.csv"
    junk_path.write_text("Date,Details,Amount\nbanana,A,-1.00\n", encoding="utf-8")
    widget2 = _wizard(qtbot, service, acct)
    widget2._select_file(str(junk_path))
    assert widget2._date_format.currentData() == "%Y-%m-%d", "None -> ISO default"
    assert "couldn't be read" in widget2._date_preview.text()


def test_short_column_uses_clean_branch(qtbot, service, tmp_path):
    """<3 samples still gets the clean 'Dates read as' branch (all-shown gate)."""
    acct = _acct(service)
    path = _write(
        tmp_path, HEADER, [["20/07/2026", "A", "-1.00"], ["21/07/2026", "B", "-2.00"]]
    )
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)
    assert "Dates read as" in widget._date_preview.text()
    assert "couldn't be read" not in widget._date_preview.text()


def test_preview_refreshed_exactly_once_per_autodetect_fire(qtbot, service, tmp_path):
    acct = _acct(service)
    path = _write(tmp_path, HEADER, [["20/07/2026", "A", "-1.00"]])
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)

    calls = {"n": 0}
    original = widget._update_date_preview

    def _counting():
        calls["n"] += 1
        original()

    widget._update_date_preview = _counting  # type: ignore[method-assign]
    widget._on_date_column_changed(0)
    assert calls["n"] == 1, "one owner: the fire point refreshes once, not twice"


def test_custom_roundtrip_exotic_saved_format(qtbot, service, tmp_path):
    from finbreak.importers.date_detect import KNOWN_DATE_FORMATS
    from finbreak.services.import_ import ImportService

    acct = _acct(service)
    exotic = "%Y.%m.%d"
    assert exotic not in [fmt for _e, fmt in KNOWN_DATE_FORMATS]
    imp = ImportService(service.vault)
    imp.save_profile(
        "Exotic",
        HEADER,
        ColumnMapping("Date", "Details", "Amount", None, None, exotic, False),
    )
    profile = imp.match_profile(HEADER)

    widget = _wizard(qtbot, service, acct)
    widget._populate_mapping_combos(HEADER)
    widget._apply_profile_to_combos(profile)

    from finbreak.ui.import_wizard import _CUSTOM_FORMAT

    assert widget._date_format.currentData() is _CUSTOM_FORMAT
    assert widget._date_format_custom.text() == exotic
    # isHidden(), not isVisible(): the map page isn't shown in the test, but the
    # explicit-hide flag reflects the reveal regardless of ancestor visibility.
    assert not widget._date_format_custom.isHidden(), "INV-4 shown + editable"
    assert widget._mapping_from_form().date_format == exotic, "no silent rewrite"


def test_empty_custom_format_rejected_on_map_next(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import _CUSTOM_FORMAT

    acct = _acct(service)
    path = _write(tmp_path, HEADER, [["20/07/2026", "Coffee", "-10.00"]])
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)

    widget._column_combos["description"].setCurrentIndex(
        widget._column_combos["description"].findData("Details")
    )
    widget._column_combos["amount"].setCurrentIndex(
        widget._column_combos["amount"].findData("Amount")
    )
    # Select "Custom…" and leave the field blank.
    widget._date_format.setCurrentIndex(widget._date_format.findData(_CUSTOM_FORMAT))
    widget._date_format_custom.setText("")
    widget._map_next_button.click()

    assert "choose a date format" in widget._error.text()
    assert widget._stack.currentIndex() == 1, "stays on the map step"


def test_matched_profile_is_authoritative(qtbot, service, tmp_path):
    """A matched profile's stored format wins and never re-runs auto-detect over
    the data (INV-4/D5). The date column is deliberately OFF column 0 so the
    programmatic date-combo set actually changes the index — masking it at index 0
    would let an unblocked _on_date_column_changed slip through untested."""
    from finbreak.services.import_ import ImportService

    header = ["Ref", "Date", "Amount"]  # date is NOT column 0
    acct = _acct(service)
    imp = ImportService(service.vault)
    imp.save_profile(
        "US",
        header,
        ColumnMapping("Date", "Ref", "Amount", None, None, "%m/%d/%Y", False),
    )
    profile = imp.match_profile(header)
    widget = _wizard(qtbot, service, acct)
    widget._date_ambiguous = True  # a stale flag a matched profile must clear
    widget._populate_mapping_combos(header)
    # Auto-detect must NOT fire while applying a matched profile (D5).
    calls = {"n": 0}
    widget._autodetect_date_format = lambda: calls.__setitem__("n", calls["n"] + 1)  # type: ignore[method-assign]
    widget._apply_profile_to_combos(profile)

    assert calls["n"] == 0, "matched profile does not re-run auto-detect over the data"
    assert widget._column_combos["date"].currentData() == "Date"
    assert widget._date_format.currentData() == "%m/%d/%Y", "profile format wins"
    assert widget._date_ambiguous is False, "matched profile is never ambiguous"


def test_whole_import_banner_D7(qtbot, service, tmp_path):
    from finbreak.importers.base import RowError
    from finbreak.services.import_ import ImportPreview

    acct = _acct(service)
    widget = _wizard(qtbot, service, acct)

    # isHidden() reflects the setVisible intent without showing the preview page.
    all_error = ImportPreview(
        acct, [], [RowError(1, UserMessage("x"))], 0, 0, None, None
    )
    widget._apply_preview_counts(all_error)
    assert not widget._preview_banner.isHidden(), "0 new · 0 dup · N error -> banner"

    from finbreak.models import TransactionDraft

    draft = TransactionDraft(1, "2026-07-20", -1000, "A")
    some_new = ImportPreview(acct, [draft], [], 1, 0, "2026-07-20", "2026-07-20")
    widget._apply_preview_counts(some_new)
    assert widget._preview_banner.isHidden(), "any success hides the banner"

    header_only = ImportPreview(acct, [], [], 0, 0, None, None)
    widget._apply_preview_counts(header_only)
    assert widget._preview_banner.isHidden(), "0·0·0 -> no banner (nothing failed)"


def test_FIBR0253_banner_remedy_follows_the_map_step(qtbot, service, tmp_path):
    """FIBR-0253 — D7's trigger is right for every source; its remedy is not.

    "Go back and check the column mapping" names the map step, and the split is
    NOT CSV-vs-the-rest: a generic (non-SB) PDF is extracted to a CSV-text table
    and mapped exactly like a CSV, and that is this spec's own bug report (a PDF
    with 165 error rows). Only OFX and a *recognised* Standard Bank statement
    skip mapping. Keying the remedy on CSV-ness denied it to the very user D7
    was written for, which is what the FIBR-0253 review caught.

    Every leg drives the real `_select_file` dispatch rather than setting the
    flag by hand — the flag is only worth anything if the format dispatch sets
    it, and the dispatch is where the two PDF kinds part.
    """
    from finbreak.importers.base import RowError
    from finbreak.services.import_ import ImportPreview

    acct = _acct(service)
    widget = _wizard(qtbot, service, acct)
    all_error = ImportPreview(
        acct, [], [RowError(1, UserMessage("x"))], 0, 0, None, None
    )

    def banner_for(path: str) -> str:
        widget._select_file(path)
        wait_for_pdf_read(qtbot, widget)
        widget._apply_preview_counts(all_error)
        assert not widget._preview_banner.isHidden(), "the D7 trigger is unchanged"
        return widget._preview_banner.text()

    csv_text = banner_for(_write(tmp_path, ["Date", "Details", "Amount"], []))
    assert widget._has_mapping_step is True, "precondition: a CSV is mapped"
    assert "column mapping" in csv_text, (
        "the mapped-source remedy is the one D7 specifies and must survive"
    )

    sb = Path(__file__).parent.parent / "standard_bank_pdf" / "fixtures"
    sb_text = banner_for(str(sb / "family_a_zero_fee.pdf"))
    assert widget._has_mapping_step is False, (
        "precondition: a RECOGNISED SB statement skips the map step"
    )
    assert "column mapping" not in sb_text, f"unfollowable advice: {sb_text!r}"
    assert sb_text.strip(), "a banner with no text is worse than the wrong one"

    # The leg the first cut of this fix got wrong: a PDF the SB reader does not
    # recognise falls through to the table extractor and the map step, so it
    # keeps the mapping remedy. Same extension as the row above, opposite answer
    # — which is why the flag cannot be a filename or sniff test. The PDF must
    # yield a table: `non_sb.pdf` has none, so its pick is refused on the pick
    # step and never reaches a map step or a preview (FIBR-0104).
    generic = Path(__file__).parent.parent / "pdf_import" / "fixtures"
    generic_text = banner_for(str(generic / "single_table.pdf"))
    assert widget._stack.currentIndex() == 1, "precondition: it reached the map step"
    assert widget._has_mapping_step is True, (
        "precondition: a generic PDF IS mapped (extracted to a CSV-text table)"
    )
    assert "column mapping" in generic_text, (
        "a generic PDF sees the map step, so it must keep D7's mapping remedy — "
        f"got {generic_text!r}"
    )


def test_date_column_change_redetects_off_column_0(qtbot, service, tmp_path):
    """D5c + on-entry-column dependency: date is NOT column 0, so on entry the
    picker stays at ISO and the preview can't read the junk col; selecting the
    real date column re-detects."""
    acct = _acct(service)
    path = tmp_path / "off.csv"
    path.write_text(
        "Ref,Posted,Amount\nR1,20/07/2026,-1.00\nR2,21/07/2026,-2.00\n",
        encoding="utf-8",
    )
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))

    assert widget._date_format.currentData() == "%Y-%m-%d", "col0 junk -> ISO default"
    assert "couldn't be read" in widget._date_preview.text()
    # Point the date column at the real date column -> re-detect.
    widget._column_combos["date"].setCurrentIndex(
        widget._column_combos["date"].findData("Posted")
    )
    assert widget._date_format.currentData() == "%d/%m/%Y"
    assert "2026-07-20" in widget._date_preview.text()


_PDF_HEADER = ["Date", "Details", "Amount"]
_PDF_DAY_FIRST = [
    _PDF_HEADER,
    ["20/07/2026", "Coffee", "-10.00"],
    ["21/07/2026", "Tea", "-5.00"],
]
_PDF_ISO = [
    _PDF_HEADER,
    ["2026-07-20", "Coffee", "-10.00"],
    ["2026-07-21", "Tea", "-5.00"],
]


def test_pdf_table_switch_redetects_D5b(qtbot, service, tmp_path):
    """D5(b): a PDF is serialised to the same self._text, so switching to a table
    with a different date layout re-detects the format + refreshes the preview for
    the new table (no stale reading). Exercises the untested _on_pdf_table_changed
    auto-detect fire point on real candidate tables."""
    acct = _acct(service)
    widget = _wizard(qtbot, service, acct)
    widget._pdf_candidates = [_PDF_DAY_FIRST, _PDF_ISO]

    widget._on_pdf_table_changed(0)
    assert widget._date_format.currentData() == "%d/%m/%Y"
    assert "2026-07-20" in widget._date_preview.text()

    widget._on_pdf_table_changed(1)
    assert widget._date_format.currentData() == "%Y-%m-%d", "re-detected for table 2"
    assert "2026-07-20" in widget._date_preview.text()


def test_pdf_matched_table_uses_profile_not_autodetect_D5b(qtbot, service, tmp_path):
    """D5(b) matched branch: a saved profile for the table wins (no auto-detect),
    and the caller still refreshes the preview."""
    from finbreak.services.import_ import ImportService

    acct = _acct(service)
    ImportService(service.vault).save_profile(
        "PdfBank",
        _PDF_HEADER,
        ColumnMapping("Date", "Details", "Amount", None, None, "%m/%d/%Y", False),
    )
    widget = _wizard(qtbot, service, acct)
    widget._pdf_candidates = [_PDF_DAY_FIRST]
    calls = {"n": 0}
    widget._autodetect_date_format = lambda: calls.__setitem__("n", calls["n"] + 1)  # type: ignore[method-assign]

    widget._on_pdf_table_changed(0)
    assert calls["n"] == 0, "a matched table uses the profile, never auto-detect"
    assert widget._date_format.currentData() == "%m/%d/%Y"


def test_added_strings_tr_wrapped_and_data_fixed_tokens(qtbot, service, tmp_path):
    """INV-5: the new user-facing strings go through tr(); the combo DATA values
    are the fixed % patterns (not the display example text)."""
    from finbreak.importers.date_detect import KNOWN_DATE_FORMATS

    src = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "finbreak"
        / "ui"
        / "import_wizard.py"
    ).read_text(encoding="utf-8")
    # Parsed, not searched as text: a comment quoting a phrase must not count.
    translated = [
        str(node.args[0].value)
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "tr"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "self"
        and node.args
        and isinstance(node.args[0], ast.Constant)
    ]
    for phrase in (
        "Custom…",
        "No dates found in this column.",
        "the day and month might be",
        "None of the rows could be imported.",
    ):
        assert any(phrase in text for text in translated), f"{phrase} not tr-wrapped"

    acct = _acct(service)
    widget = _wizard(qtbot, service, acct)  # keep a ref so the C++ combo survives
    combo = widget._date_format
    datas = [combo.itemData(i) for i in range(combo.count())]
    for _example, fmt in KNOWN_DATE_FORMATS:
        assert fmt in datas, "combo item DATA is the fixed % pattern"


def test_FIBR0269_map_step_reads_the_statement_once_per_load(
    qtbot, service, tmp_path, monkeypatch
):
    """INV-7: the loaded text is read ONCE per load, not once per keystroke.

    ``_date_samples`` bounds what it *collects* at 50, but ``read_rows``
    materialises the whole file before that bound can bite — and it ran twice per
    refresh (detect + preview) on every keystroke in the Custom-format field.
    Measured 2026-08-14: 81 ms per read on a 50k-row CSV, linear in the row count.
    Counting reads, not seconds: a timing assertion is flaky, a call count is not.
    """
    import finbreak.ui.import_wizard as wizard_mod
    from finbreak.ui.import_wizard import _CUSTOM_FORMAT

    calls = {"n": 0}
    real_read_rows = wizard_mod.read_rows

    def _counting(text: str):
        calls["n"] += 1
        return real_read_rows(text)

    monkeypatch.setattr(wizard_mod, "read_rows", _counting)

    acct = _acct(service)
    path = _write(tmp_path, HEADER, _DAY_FIRST)
    widget = _wizard(qtbot, service, acct)
    widget._select_file(path)
    # Precondition: the counter is wired to the reader the wizard actually calls,
    # so a zero below means "cached", never "never patched".
    assert calls["n"] > 0, "precondition: the patched reader is the wizard's"

    # Eight keystrokes in the Custom field, each firing _on_date_format_changed.
    calls["n"] = 0
    widget._date_format.setCurrentIndex(widget._date_format.findData(_CUSTOM_FORMAT))
    for i in range(1, len("%d/%m/%Y") + 1):
        widget._date_format_custom.setText("%d/%m/%Y"[:i])
    assert calls["n"] == 0, (
        f"same file, same column, {calls['n']} re-reads — the samples are already known"
    )

    # A different date column is genuinely new data: ONE read, not two (detect and
    # preview share it).
    calls["n"] = 0
    widget._column_combos["date"].setCurrentIndex(
        widget._column_combos["date"].findData("Details")
    )
    assert calls["n"] <= 1, f"detect + preview read the file {calls['n']} times"


def test_FIBR0408_the_date_nudge_and_samples_are_one_template(
    qtbot, service, tmp_path, translate_one
):
    """design.md § i18n: the day/month nudge was glued to the sample line with
    " " +, so a translation could not put the samples first."""
    translate_one("ImportWizardWidget", "{warning} {dates}", "{dates} || {warning}")
    path = _write(
        tmp_path, HEADER, [["05/06/2026", "A", "-1.00"], ["07/08/2026", "B", "-2.00"]]
    )
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(path)
    shown = widget._date_preview.text()
    assert " || " in shown, shown
    dates, warning = shown.split(" || ")
    assert dates.startswith("Dates read as") and "other way around" in warning
