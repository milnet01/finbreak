"""FIBR-0050 — Standard Bank statement text-parser. Enforces
tests/features/standard_bank_pdf/spec.md.

Pure line-grammar helpers are unit-tested on synthetic text strings (no PDF); the
end-to-end + security + wizard legs use committed SYNTHETIC reportlab fixtures
(fake data + the SB legal marker). Encrypted variants are made in-test with pikepdf.
"""

import io
import logging
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pytest
from PySide6.QtWidgets import QDialog

from conftest import _PW, _acct, import_again, wait_for_pdf_read
from finbreak.importers import standard_bank
from finbreak.importers.standard_bank import (
    _E_ROW,
    _MONEY,
    Family,
    StandardBankImporter,
    _capture_closing,
    _cc_opening,
    _detect_number_format,
    _infer_years,
    _is_terminator,
    _looks_like_row,
    _parse_amount,
    _parse_family_a,
    _parse_family_b,
    _parse_family_c,
    _parse_family_e,
    _span,
    _split_credit_card_line,
    _table_region,
    _verify_checksum,
    _verify_e_totals,
    detect_standard_bank,
)
from finbreak.models import TransactionDraft
from finbreak.services.auth import AuthService
from finbreak.services.import_ import ImportService
from finbreak.services.transactions import read_minor_unit_exponent

pytestmark = pytest.mark.features

_FIXTURES = Path(__file__).parent / "fixtures"


def _fx(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def _parse(name: str, password: str | None = None):
    return StandardBankImporter().parse(_fx(name), 2, password)


def _text(name: str) -> str:
    """The fixture's extracted text layer — what ``parse`` sees before detection.
    A repo grep cannot read a PDF's text stream, so the FIBR-0190 D6 / INV-2 legs
    extract it here instead."""
    import pdfplumber

    with pdfplumber.open(io.BytesIO(_fx(name))) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages)


# The fixtures that pre-date Family E — the corpus FIBR-0190 must not disturb.
_PRE_E_FIXTURES = sorted(
    p.name for p in _FIXTURES.glob("*.pdf") if not p.name.startswith("family_e_")
)


def _encrypt(raw: bytes, *, user: str, owner: str = "owner-pw") -> bytes:
    out = io.BytesIO()
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        pdf.save(out, encryption=pikepdf.Encryption(owner=owner, user=user, R=6))
    return out.getvalue()


# --------------------------------------------------------------------------- #
# Pure helpers (no PDF)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text, expected",
    [
        # Grouped (SB's actual format) — unchanged.
        ("bal 1,234.56 amt 78.90", ["1,234.56", "78.90"]),
        ("12.34", ["12.34"]),
        ("1,234,567.89", ["1,234,567.89"]),
        # FIBR-0067: ungrouped 4+-digit runs are now accepted.
        ("1234.56", ["1234.56"]),
        ("1234567.89", ["1234567.89"]),
        # Still excluded: 3-decimal rates, and — via the tail guard — a
        # dotted-date fragment. ISO/spaced dates carry no two-decimal tail.
        ("interest rate 7.050%", []),
        ("2025.07.21", []),
        ("2025-07-21", []),
    ],
    ids=[
        "grouped_pair",
        "small",
        "grouped_millions",
        "ungrouped_4digit",
        "ungrouped_7digit",
        "reject_3dp_rate",
        "reject_dotted_date",
        "iso_date_no_tail",
    ],
)
def test_FIBR0067_money_regex_accepts_ungrouped_rejects_dates(text, expected):
    """_MONEY now matches ungrouped 4+-digit amounts (FIBR-0067) while still
    excluding 3-decimal rates and dotted-date fragments (the (?![.,]?\\d) guard).
    Validated end-to-end against all six real statement families (throwaway, never
    committed) — they always group, so this widening added zero matches there."""
    assert _MONEY.findall(text) == expected


def test_INV8_number_format_us_and_eu():
    assert _detect_number_format("1,427.41 730.55- 12.10") == "us"
    assert _detect_number_format("239.206,04- 1.910,76-") == "eu"


def test_INV8_mixed_number_format_refused():
    with pytest.raises(ValueError, match="mixes number formats"):
        _detect_number_format("1,234.56 and 1.234,56")


def test_INV8a_euro_and_us_same_value_same_minor():
    assert _parse_amount("1.910,76-", "eu") == _parse_amount("1,910.76-", "us")
    assert _parse_amount("-R4,200.00", "us") == Decimal("4200.00")


def test_INV9a_year_rollover_dec_to_jan():
    years = _infer_years([(12, 30), (1, 3)], ("2023-08-19", "2024-02-17"))
    assert years == [2023, 2024]


def test_INV9a_year_rollover_nov_to_feb_gap():
    # A dormant account: Nov then Feb, no Dec/Jan — a strict 12->1 test would miss it.
    years = _infer_years([(11, 20), (2, 15)], ("2023-08-19", "2024-02-17"))
    assert years == [2023, 2024]


@pytest.mark.parametrize(
    ("md_pairs", "period", "expected"),
    [
        # A 28 February row on a March statement is February of 2026, and the
        # March rows after it stay in 2026 (FIBR-0424).
        ([(2, 28), (3, 2), (3, 15)], ("2026-03-01", "2026-03-31"), [2026, 2026, 2026]),
        # A 30 December row on a January statement is the year BEFORE the start.
        ([(12, 30), (1, 3)], ("2026-01-01", "2026-01-31"), [2025, 2026]),
    ],
)
def test_INV9a_back_dated_row_takes_the_year_that_fits_the_period(
    md_pairs, period, expected
):
    """FIBR-0050 D8: each row takes the one year that puts it inside the period
    widened by 31 days. Rolling the year on a month decrease dated a back-dated
    first row, and every row after it, a year late (FIBR-0424)."""
    assert _infer_years(md_pairs, period) == expected


def test_INV9a_row_outside_the_period_is_refused():
    """A row more than 31 days outside the period fits no year: refuse rather
    than guess (D8, INV-11)."""
    with pytest.raises(ValueError, match="which year"):
        _infer_years([(3, 2), (1, 15)], ("2026-03-01", "2026-03-31"))


def test_INV9a_row_two_years_fit_is_refused():
    """On a period long enough that a month-day fits two years of the widened
    window, the row is refused rather than given either (D8, INV-11)."""
    with pytest.raises(ValueError, match="which year"):
        _infer_years([(1, 15)], ("2025-01-10", "2025-12-20"))


@pytest.mark.parametrize(
    ("md_pairs", "period", "expected"),
    [
        ([(5, 2), (5, 32)], ("2026-05-01", "2026-05-31"), [2026, 2026]),
        # The START's year, not the widened window's low end or the end's year.
        ([(2, 30)], ("2025-12-15", "2026-01-14"), [2025]),
    ],
)
def test_INV9a_month_day_real_in_no_year_takes_the_start_year(
    md_pairs, period, expected
):
    """D8: a month-day that is a real date in no year (day 32, 30 February) is
    not a year question. It takes the period start's year so the row reaches
    parse_transaction, which rejects its date: a zero row degrades and a
    money-moving row refuses for its own cause (FIBR-0216, FIBR-0255)."""
    assert _infer_years(md_pairs, period) == expected


def test_INV9a_leap_day_with_no_leap_day_in_the_window_is_refused():
    """29 February is real in a leap year, so it stays a year question (D8): with
    no leap day in the widened period it fits no year and refuses, and with one
    it is dated there."""
    with pytest.raises(ValueError, match="which year"):
        _infer_years([(2, 29)], ("2026-03-01", "2026-03-31"))
    assert _infer_years([(2, 29)], ("2024-03-01", "2024-03-31")) == [2024]


def test_INV9a_impossible_period_date_is_a_friendly_refusal():
    """A garbled period line can name a day the month does not have. The year
    rule does date arithmetic on the period, so that must reach the user as the
    statement's own refusal, never Python's "day is out of range" (FIBR-0424)."""
    with pytest.raises(ValueError, match="didn't parse cleanly"):
        _infer_years([(6, 15)], ("2026-06-31", "2026-07-30"))


def test_split_credit_card_line_two_segments():
    segs = _split_credit_card_line("21 Apr 26 Shop 350.00 9 May 26 Cafe 415.94")
    assert segs == ["21 Apr 26 Shop 350.00", "9 May 26 Cafe 415.94"]


def test_INV2a_detect_family_and_none():
    assert (
        detect_standard_bank(
            "BANK STATEMENT / TAX INVOICE\n"
            "Details Service Fee Debits Credits Date Balance\n"
            "The Standard Bank of South Africa Limited"
        )
        is Family.A
    )
    # legal marker present but no recognised header -> None (generic fallback).
    marked = "The Standard Bank of South Africa\nrandom prose"
    assert detect_standard_bank(marked) is None
    # no legal marker -> None.
    assert detect_standard_bank("Some Other Bank\nDate Description Amount") is None


@pytest.mark.parametrize(
    "header, expected",
    [
        ("Posting Effective Cash\nDebit Credit Balance", Family.B),
        (
            "Transaction description Withdrawals Deposits Interest rate Balance",
            Family.D,
        ),
        (
            "Date Description Amount Date Description Amount\nTitanium Credit Card",
            Family.C,
        ),
    ],
    ids=["family_b", "family_d", "family_c"],
)
def test_INV2a_each_family_detected_by_its_own_signature(header, expected):
    # Parametrized (FIBR-0063) so a regression in one family's signature doesn't
    # mask the others behind a single bundled-assert failure.
    marker = "\nThe Standard Bank of South Africa Limited"
    assert detect_standard_bank(header + marker) is expected


@pytest.mark.parametrize(
    "dropped", ["Date", "Description", "Payments", "Deposits", "Balance"]
)
def test_FIBR0190_INV1_family_e_needs_all_five_header_words(dropped):
    # A signature that stops requiring one of them still matches every fixture,
    # so only a header lacking that word can tell.
    words = ["Date", "Description", "Payments", "Deposits", "Balance"]
    marker = "\nThe Standard Bank of South Africa Limited"
    assert detect_standard_bank(" ".join(words) + marker) is Family.E
    words.remove(dropped)
    assert detect_standard_bank(" ".join(words) + marker) is None


def test_INV2a_credit_card_wins_over_family_a_detection_order():
    # A statement carrying BOTH the Family-A header tokens AND the credit-card
    # markers must resolve to C — most-specific-first C->D->B->A (D4).
    text = (
        "Date Description Amount\n"
        "Titanium Credit Card\n"
        "Debits Credits Date Balance\n"
        "The Standard Bank of South Africa Limited"
    )
    assert detect_standard_bank(text) is Family.C


def test_D8_span_quiet_bd_falls_back_to_statement_date():
    # B/D print no "Statement from...to..." period; a quiet month (zero drafts)
    # falls back to the statement "Date" line for the coverage span (both the
    # YYYY MM DD and the D Month YYYY forms).
    assert _span(None, [], "Transaction details\nDate 2026 03 31\n") == (
        "2026-03-31",
        "2026-03-31",
    )
    assert _span(None, [], "Statement\nDate 31 March 2026\n") == (
        "2026-03-31",
        "2026-03-31",
    )


def test_INV3a_family_a_keeps_embedded_mm_dd_in_description():
    lines = [
        "BALANCE BROUGHT FORWARD 08 19 1.000,00-",
        "INTEREST ON OVERDRAFT UP TO 08 24 100,00- 08 25 1.100,00-",
    ]
    r = _parse_family_a(lines, 2, "eu", ("2023-08-19", "2024-02-17"))
    assert r.drafts[0].description == "INTEREST ON OVERDRAFT UP TO 08 24"
    assert r.drafts[0].amount_minor == -10000  # -100,00


def test_FIBR0216_zero_amount_row_degrades_instead_of_aborting_the_statement():
    """A printed 0.00 line — a zero fee, "interest capitalised 0.00" — is legitimate
    and fails `parse_transaction`'s "amount must be non-zero". Every `_draft` call
    site was a bare loop or comprehension with no per-row guard, so that ValueError
    propagated out of `parse` and killed the WHOLE import, reading to the user as an
    app bug on an otherwise perfect statement. `csv_importer` degrades per row; this
    now does too.

    Deliberately NOT a hole in the all-or-nothing balance contract (INV-11): the
    row's balance verified fine (0 == 0), and it contributes 0 to every running
    balance, so dropping it changes no arithmetic. A balance MISMATCH still raises,
    because that means the parse is wrong."""
    lines = [
        "BALANCE BROUGHT FORWARD 05 01 1,000.00",
        "SERVICE FEE WAIVED 05 02 0.00 05 02 1,000.00",
        "GROCERIES 05 03 100.00- 05 03 900.00",
    ]
    r = _parse_family_a(lines, 2, "us", ("2026-05-01", "2026-05-31"))

    assert [d.amount_minor for d in r.drafts] == [-10000], (
        "the real transaction still imports"
    )
    assert [e.row_number for e in r.errors] == [1], (
        "the 0.00 row is reported, not fatal"
    )
    assert "non-zero" in str(r.errors[0].reason)


# Audit 2026-09-27 row 20 — three ways a real row was lost with nothing to say so.
# On a statement printing no closing (Savings, E without both totals) the per-row
# gate is the only gate, so each loss was silent there.
def test_row20_a_continuation_anchor_that_disagrees_is_refused():
    """D12: a continuation page's brought-forward equals the prior page's closing.
    The anchor used to overwrite the running balance unchecked, so rows lost at a
    page end restarted the chain and every surviving row still reconciled."""
    head = [
        "BALANCE BROUGHT FORWARD 05 01 1,000.00",
        "GROCERIES 05 03 100.00- 05 03 900.00",
    ]
    tail = ["FUEL 05 04 50.00- 05 04 750.00"]
    agrees = _parse_family_a(
        [*head, "BALANCE BROUGHT FORWARD 900.00", "FUEL 05 04 50.00- 05 04 850.00"],
        2,
        "us",
        ("2026-05-01", "2026-05-31"),
    )
    assert [d.amount_minor for d in agrees.drafts] == [-10000, -5000]
    with pytest.raises(ValueError):
        _parse_family_a(
            [*head, "BALANCE BROUGHT FORWARD 800.00", *tail],
            2,
            "us",
            ("2026-05-01", "2026-05-31"),
        )


def test_row20_b_a_terminator_phrase_inside_a_row_does_not_end_the_region():
    """D11's terminators were a substring test on every line, so a transaction
    described as "CLOSING BALANCE TRANSFER" ended the page's region there."""
    page = [
        "Debit Debit",
        "20 Oct 25 CLOSING BALANCE TRANSFER 100.00",
        "20 Oct 25 Fake Shop 10.00",
        "Closing balance 1,968.77",
    ]
    region = page[_table_region(page, Family.C)]
    assert region == page[1:3]
    assert not _is_terminator("CLOSING BALANCE TRANSFER 05 03 100.00 05 03 1,100.00")
    assert _is_terminator("Closing balance 1,968.77")


@pytest.mark.parametrize(
    ("family", "row"),
    [
        (Family.B, "2026-03-05 CLOSING BALANCE TRANSFER 100.00 1,100.00"),
        (Family.C, "20 Oct 25 CLOSING BALANCE TRANSFER 100.00"),
    ],
)
def test_FIBR0475_closing_marker_inside_a_row_is_not_the_closing(family, row):
    """The closing capture took the first line carrying the family's marker, so a
    transaction described "CLOSING BALANCE TRANSFER" became the statement's closing
    figure — refusing a valid statement, or passing one whose tail rows were lost."""
    text = "\n".join(["Brought forward 1,000.00", row, "Closing balance 1,968.77"])
    assert _capture_closing(text, family, "us") == Decimal("1968.77")


def test_row20_c_a_row_mentioning_a_po_box_is_kept_not_dropped_as_letterhead():
    """The boilerplate filter ran before the row test, so a real transaction whose
    description matched the letterhead patterns was discarded as page furniture."""
    lines = [
        "BALANCE BROUGHT FORWARD 05 01 1,000.00",
        "GROCERIES 05 03 100.00- 05 03 900.00",
        "PO BOX 123 MERCHANT 05 04 25.00- 05 04 875.00",
    ]
    r = _parse_family_a(lines, 2, "us", ("2026-05-01", "2026-05-31"))
    assert [d.amount_minor for d in r.drafts] == [-10000, -2500]


def test_FIBR0255_money_moving_unreadable_row_refuses_the_statement():
    """FIBR-0255 INV-1/INV-3 — a row that MOVED MONEY and cannot be drafted refuses
    the whole statement, on a layout with no completeness gate to catch it.

    Family A Savings prints no closing, so `_verify_checksum` takes its
    `closing is None` early return. `_verify_row` already advanced the running
    balance past this row, so the chain still reconciles and only the draft list is
    short: the page moves -100 -100 +250 = +50, and degrading would import +150.
    """
    lines = [
        "BALANCE BROUGHT FORWARD 05 01 1,000.00",
        "GROCERIES 100.00- 05 02 900.00",
        "MYSTERY 100.00- 05 32 800.00",  # day 32 — no ISO date, and it moved 100.00
        "SALARY 250.00 05 04 1,050.00",
    ]
    with pytest.raises(ValueError) as exc:
        _parse_family_a(lines, 2, "us", ("2026-05-01", "2026-05-31"))

    assert "moved money" in str(exc.value), "says WHY the statement is refused"
    assert "try your bank's CSV or OFX export" in str(exc.value)
    # INV-3: not the arithmetic wording. This statement DOES add up — its running
    # balance reconciles row by row, which is how the row was verified before it
    # was dropped. Only storing the row failed.
    assert "didn't add up" not in str(exc.value)


def test_FIBR0255_money_moving_row_refuses_family_e_too():
    """FIBR-0255 INV-1 — the same on Family E, the second family whose completeness
    gate can be absent (it prints no closing, and this page prints no
    Payments/Deposits totals either). `_iso` does not validate the day, so
    `32 Feb 26` reaches `parse_transaction` as an ISO-date rejection."""
    lines = [
        "STATEMENT OPENING BALANCE 1000.00",
        "02 Feb 26 GROCERIES -100.00 900.00",
        "32 Feb 26 MYSTERY -100.00 800.00",
        "04 Feb 26 SALARY 250.00 1050.00",
    ]
    with pytest.raises(ValueError, match="moved money"):
        _parse_family_e(lines, 2, "us")


def test_FIBR0216_zero_fee_row_with_a_bad_date_still_degrades():
    """FIBR-0255 §4.1 — the discriminator is the AMOUNT, never the rejection reason.

    `parse_transaction` checks the description and the date BEFORE the amount, so a
    printed `0.00` line can be rejected for its date instead of for being zero. It
    still moved no money, so it still degrades — a guard keyed on
    "amount must be non-zero" would refuse the statement here and break FIBR-0216.

    Green before and after the FIBR-0255 fix on purpose: it locks the property the
    fix must not disturb. Forcing it red means the guard was written on the reason.
    """
    lines = [
        "BALANCE BROUGHT FORWARD 05 01 1,000.00",
        "SERVICE FEE WAIVED 0.00 05 32 1,000.00",  # zero amount AND an unreadable date
        "GROCERIES 100.00- 05 03 900.00",
    ]
    r = _parse_family_a(lines, 2, "us", ("2026-05-01", "2026-05-31"))

    assert [d.amount_minor for d in r.drafts] == [-10000]
    assert [e.row_number for e in r.errors] == [1]
    assert "ISO-8601" in str(r.errors[0].reason), (
        "rejected for its DATE, not for being zero — the case that separates "
        "an amount-keyed guard from a reason-keyed one"
    )


def test_FIBR0255_the_rule_is_stated_once_in_draft():
    """FIBR-0255 INV-4 — the rule lives in `_draft` and nowhere else. A future family
    parser reaching `parse_transaction` around `_draft` would reintroduce the hole
    for that family alone, and nothing else would notice."""
    source = Path(standard_bank.__file__).read_text(encoding="utf-8")
    assert source.count("parse_transaction(") == 1, (
        "one call site, inside _draft; the import line carries no parenthesis"
    )


def test_INV6a_family_c_keeps_embedded_price_amount_is_last_token():
    r = _parse_family_c(["24 Apr 26 Patreon Membership 5.75 95.41"], 2, "us")
    assert r.drafts[0].description == "Patreon Membership 5.75"
    assert r.drafts[0].amount_minor == -9541  # 95.41 purchase -> budget negative


def test_FIBR0106_cc_opening_ignores_prose_decoy_before_real_anchor():
    # A credit-card statement can print a prose sentence that CONTAINS the phrase
    # "balance brought forward" — narrating the *closing* position — BEFORE the real
    # brought-forward anchor row. The reader must skip the decoy (its amount is
    # separated from the phrase by narrative text) and read the real opening, whose
    # balance sits immediately after the phrase. (FIBR-0106; synthetic figures.)
    text = (
        "You have a credit balance. Balance brought forward on this statement -251.85\n"
        "21 Jul 25 Balance Brought Forward 6,849.68\n"
        "22 Jul 25 Fake Shop 100.00 6,949.68\n"
    )
    assert _cc_opening(text, "us") == Decimal("6849.68")


def test_FIBR0106_cc_opening_honours_printed_negative_sign():
    # A card that opens in credit prints a trailing-minus brought-forward; the
    # anchor fix must still route through _signed_balance so that sign survives.
    text = "21 Jul 25 Balance Brought Forward 4,200.00-\n"
    assert _cc_opening(text, "us") == Decimal("-4200.00")


def test_INV10_family_c_folds_zero_date_continuation_skips_section_header():
    r = _parse_family_c(
        [
            "2 Apr 26 Fake Payment -100.00",
            "*****9000740 06H54 ref",  # zero-date -> folds into the prior desc
            "Credits Credits",  # section header -> skipped, NOT folded
            "3 Apr 26 Fake Shop 50.00",
        ],
        2,
        "us",
    )
    assert [d.description for d in r.drafts] == [
        "Fake Payment *****9000740 06H54 ref",
        "Fake Shop",
    ]
    assert [d.amount_minor for d in r.drafts] == [10000, -5000]


def test_FIBR0115_family_c_continued_on_next_page_footer_is_skipped_not_folded():
    # FIBR-0115: a multi-page SBSA credit-card statement prints an IN-REGION
    # "<account number> Continued on next page......" footer at every page break.
    # It carries no date, so _fold glued it onto the PRECEDING transaction's
    # description — one corrupted row per page break. Money is unaffected (the
    # line has no amount); the description is what gets mangled.
    #
    # The genuine zero-date continuation on line 2 is the PRECONDITION, not
    # decoration: a fix that simply skipped every zero-date line would pass the
    # footer half of this test while silently dropping real second-line payees,
    # which INV-10 requires be folded.
    r = _parse_family_c(
        [
            "2 Apr 26 Fake Payment -100.00",
            "*****9000740 06H54 ref",  # real continuation -> must STILL fold
            "0400111222 Continued on next page......",  # page-break footer -> skipped
            "3 Apr 26 Fake Shop 50.00",
        ],
        2,
        "us",
    )
    assert [d.description for d in r.drafts] == [
        "Fake Payment *****9000740 06H54 ref",
        "Fake Shop",
    ]
    assert [d.amount_minor for d in r.drafts] == [10000, -5000]


@pytest.mark.parametrize(
    "masked",
    [
        "Account 0000 **** **** 0000",
        "Account number 0000 **** **** 0000",
        "Account Number: 0000 **** **** 0000",
        "Account no. 0000 **** **** 0000",
    ],
)
def test_FIBR0501_family_c_folds_a_continuation_that_starts_with_account(masked):
    # FIBR-0501: _is_cc_skip_line skipped ANY line starting "account", so a
    # second-line payee such as "Account payment thank you" was dropped from
    # the description. Only the masked "Account <card number>" line is skipped,
    # with or without a "number" / "no." / ":" label before the number.
    r = _parse_family_c(
        [
            "2 Apr 26 Fake Payment -100.00",
            "Account payment thank you",  # continuation -> must fold
            masked,  # the masked card line -> skipped
            "3 Apr 26 Fake Shop 50.00",
        ],
        2,
        "us",
    )
    assert [d.description for d in r.drafts] == [
        "Fake Payment Account payment thank you",
        "Fake Shop",
    ]


def test_FIBR0112_family_c_continuation_page_without_column_header_is_captured():
    # A real 3-page SBSA credit-card statement carries the transaction table onto a
    # final page that reprints NO "Date Description Amount" column header — it opens
    # straight into a "Debit Debit" section. The region must still be found, else the
    # page's transactions are silently dropped and the completeness checksum fails
    # ("didn't add up" — FIBR-0112). Region ends at the "Closing balance" terminator.
    page = [
        "Titanium Credit Card",
        "MR A SPECIMEN Page 3 of 3",
        "Tax Invoice",
        "Debit Debit",
        "20 Oct 25 Fake Shop 514.21 20 Oct 25 Fake Fee 23.05",
        "20 Oct 25 Fake Shop Tips 10.00",
        "Closing balance 1,968.77",
    ]
    region = page[_table_region(page, Family.C)]
    assert "20 Oct 25 Fake Shop 514.21 20 Oct 25 Fake Fee 23.05" in region
    assert "20 Oct 25 Fake Shop Tips 10.00" in region
    assert "Closing balance 1,968.77" not in region  # terminator ends the region


def test_FIBR0112_family_c_headerless_summary_page_stays_empty():
    # The header-less fallback must NOT fire on the summary page (also header-less):
    # its only date-bearing lines are spans like "Statement Period 20 Sep 25 to 20 Oct
    # 25" whose trailing token has no 2-decimal amount, so they are not transactions
    # and must not be mistaken for a region (which would fabricate bogus drafts).
    page = [
        "Titanium Credit Card",
        "Statement Period 20 Sep 25 to 20 Oct 25",
        "Statement Date 20 Oct 25",
        "Balance brought forward 1,348.95",
        "Total amount outstanding on this statement 1,968.77",
    ]
    assert _table_region(page, Family.C) == slice(0, 0)


# --------------------------------------------------------------------------- #
# parse() per family (INV-1/3/4/5/6)
# --------------------------------------------------------------------------- #
def test_INV3_family_a_current():
    r = _parse("family_a_current.pdf")
    assert [d.amount_minor for d in r.drafts] == [-10000, 25000, -5000]
    # occurred_on asserted alongside amounts (matches every sibling family test):
    # locks year-inference for the most common US-current-account case.
    assert [d.occurred_on for d in r.drafts] == [
        "2026-05-02",
        "2026-05-03",
        "2026-05-04",
    ]
    assert (r.period_start, r.period_end) == ("2026-05-01", "2026-05-31")


def test_INV8_number_format_detected_from_region_not_footer():
    # A US statement with a European-format token in the FOOTER (outside the
    # transaction region) parses fine — detection is region-scoped (D9), so the
    # footer token can't trip "mixes number formats".
    r = _parse("mixed_footer_a.pdf")
    assert [d.amount_minor for d in r.drafts] == [-10000, 25000]


def test_INV3_family_a_rcp_european_with_rollover():
    r = _parse("family_a_rcp_euro.pdf")
    assert [d.amount_minor for d in r.drafts] == [-10000, 500000]
    # Dec 2023 then Jan 2024 via the month-decrease rollover.
    assert [d.occurred_on for d in r.drafts] == ["2023-12-25", "2024-01-15"]


def test_INV4_family_b_homeloan_unsigned_balance_signed_closing():
    # FIBR-0467 INV-1: the printed balance is the amount OWED, so a row's amount
    # is the NEGATED delta — the fee is money out, the repayment money in.
    r = _parse("family_b_homeloan.pdf")
    assert [d.amount_minor for d in r.drafts] == [-5000, 30000]
    assert [d.occurred_on for d in r.drafts] == ["2025-03-02", "2025-03-05"]


def test_family_b_page_break_boilerplate_not_folded_into_description():
    # FIBR-0119: a Home-Loan page break reprints the registered-office letterhead
    # (bare account number, address, contact) + a repeated column header BETWEEN two
    # transactions. None of those lines carries a date+amount, so _fold used to glue
    # the whole block onto the preceding transaction's description. They must be
    # dropped, leaving the transaction description clean. Balances self-reconcile so
    # the per-row gate passes (the bug corrupts only the description, not the money).
    lines = [
        "2025-11-01 BROUGHT FORWARD 1,000.00",
        "2025-11-01 2025-11-01 Service HL 69.00 1,069.00",
        "2025-11-03 2025-11-02 Insurance Premium 855.14 1,924.14",
        "0400111222",
        "Standard Bank Centre 1st Floor 5 Simmonds Street Johannesburg 2001",
        "P O Box 61690 Marshalltown 2107 South Africa www.standardbank.co.za",
        "Tel. Switchboard: +27 (0)11 636-9112 Fax: +27 (0)11 636-6299",
        "Debit Credit Balance",
        "Date Date Fee",
        "2025-11-20 2025-11-20 Debit Order 100.00 1,824.14",
    ]
    r = _parse_family_b(lines, 2, "us")
    assert [d.description for d in r.drafts] == [
        "Service HL",
        "Insurance Premium",
        "Debit Order",
    ]
    assert [d.amount_minor for d in r.drafts] == [-6900, -85514, 10000]


def test_INV5_family_d_moneymarket_page2_schedule_excluded():
    r = _parse("family_d_moneymarket.pdf")
    assert [d.amount_minor for d in r.drafts] == [-20000, 5000]  # withdrawal, interest
    # only the two page-1 transactions — the page-2 interest schedule row (a
    # YYYY MM DD line that is NOT a transaction) must be region-excluded, not a 3rd.
    assert [d.occurred_on for d in r.drafts] == ["2026-03-02", "2026-03-03"]


def test_INV6_family_c_creditcard_deinterleave_and_flip():
    r = _parse("family_c_creditcard.pdf")
    # credit -100 -> budget +100; purchases 50/30 -> budget -50/-30.
    assert [d.amount_minor for d in r.drafts] == [10000, -5000, -3000]
    # de-interleave keeps both columns of the split line, in column order.
    assert [d.occurred_on for d in r.drafts] == [
        "2026-04-02",
        "2026-04-03",
        "2026-04-05",
    ]


# --------------------------------------------------------------------------- #
# Integrity (INV-7b / INV-11 / D13)
# --------------------------------------------------------------------------- #
def test_INV11_checksum_failure_raises_and_imports_nothing():
    # The per-row gate: a printed amount whose magnitude != its balance change.
    with pytest.raises(ValueError, match="amount doesn't match its balance change"):
        _parse("checksum_fail_a.pdf")


def test_INV11a_completeness_gate_distinct_from_per_row():
    # Every row reconciles (per-row gate passes) but the independently-printed
    # closing figure disagrees with the running-balance endpoint — the completeness
    # gate, a DISTINCT message from the per-row gate (a dropped trailing row).
    with pytest.raises(ValueError, match="running balance and transactions disagree"):
        _parse("completeness_fail_a.pdf")


def test_INV11a_family_b_missing_closing_raises():
    # Home Loan always prints a closing; its absence is all-or-nothing (unlike
    # Savings, which legitimately prints none and rides the per-row gate).
    with pytest.raises(ValueError, match="couldn't find the closing balance"):
        _parse("family_b_no_closing.pdf")


def test_INV11a_family_c_non_reconciling_raises():
    # Credit card has no per-row running balance — it rides the completeness gate
    # (opening - Σ signed) alone; a closing mismatch is the only integrity signal.
    with pytest.raises(ValueError, match="running balance and transactions disagree"):
        _parse("family_c_fail.pdf")


def test_INV11_savings_no_closing_imports_on_per_row_gate():
    r = _parse("savings_no_closing.pdf")  # no closing line -> per-row gate only
    assert [d.amount_minor for d in r.drafts] == [200]  # +2.00 interest


# --------------------------------------------------------------------------- #
# INV-11b (FIBR-0224) — a balance too large to store is a friendly ValueError
# --------------------------------------------------------------------------- #
# The opening and closing balances are the only amounts on a statement that never
# pass through `parse_transaction`, so they inherited none of its money contract —
# the PDF twin of the OFX hole FIBR-0223 closed. Only ONE of FIBR-0222's two
# spellings can reach here: `_MONEY` never matches a token containing `e`, so the
# `decimal.Overflow` half is unreachable, while the 64-bit bound is not.
_UNSTORABLE_MSG = "balance is too large to store"


def test_FIBR0224_INV11b_reconciling_unstorable_balances_refuse():
    """The completeness gate cannot catch this one, because the statement *does*
    reconcile — opening + 69.00 == closing, with both figures past 2**63-1. Before
    the fix `parse` returned a closing_balance_minor of 10000000000000006800 and
    the crash landed at the INSERT as `OverflowError`, which is neither of the two
    classes `_on_import` catches — a dead slot at commit time, not at parse time.
    """
    with pytest.raises(ValueError, match=_UNSTORABLE_MSG):
        _parse("family_b_unstorable_balances.pdf")


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        pytest.param(Decimal("99999999999999999.00"), Decimal("10.00"), id="opening"),
        pytest.param(Decimal("10.00"), Decimal("99999999999999999.00"), id="closing"),
    ],
)
def test_FIBR0224_checksum_gate_bounds_both_figures(opening, closing):
    # Both conversions are on the path to storage, and the OPENING is what makes
    # the reconciling fixture above possible at all: bound only the closing and a
    # crafted statement still walks a huge opening through to `opening + Σ`.
    # These pairs deliberately do NOT reconcile, which puts the magnitude bound and
    # the "didn't add up" comparison in competition — the bound must win. It sits
    # ahead of the comparison, so an unstorable figure is reported as what it is
    # rather than as a phantom reconciliation failure (both are ValueError, so only
    # the message tells them apart).
    with pytest.raises(ValueError, match=_UNSTORABLE_MSG):
        _verify_checksum(
            Family.B,
            opening,
            [TransactionDraft(1, "2025-03-02", 6900, "Fake Service Fee")],
            closing,
            2,
        )


def test_FIBR0224_family_e_totals_gate_bounds_the_opening():
    """Family E reaches `_verify_e_totals` carrying an opening `_verify_checksum`
    never converted: E prints no closing, so the gate takes its `closing is None`
    early return before either conversion. The figure derived here (`opening + Σ`)
    is persisted as the forecast anchor, so the bound belongs on this path too.
    """
    drafts = [
        TransactionDraft(1, "2026-01-02", -10000, "Fake Debit"),
        TransactionDraft(2, "2026-01-03", 5000, "Fake Credit"),
    ]
    with pytest.raises(ValueError, match=_UNSTORABLE_MSG):
        # Both printed totals match the drafts, so the gate verifies and proceeds
        # to the conversion rather than refusing on a totals mismatch.
        _verify_e_totals(
            "Payments 100.00\nDeposits 50.00",
            drafts,
            Decimal("99999999999999999.00"),
            2,
            "us",
        )


def test_D13_quiet_month_returns_empty_draft_with_period():
    r = _parse("quiet_month_a.pdf")
    assert r.drafts == []
    assert (r.period_start, r.period_end) == ("2026-05-01", "2026-05-31")


def test_INV2_non_sb_pdf_returns_none():
    assert _parse("non_sb.pdf") is None


# --------------------------------------------------------------------------- #
# Family E — the "Payments / Deposits" current-account layout (FIBR-0190)
# --------------------------------------------------------------------------- #
_E_TOTALS_MSG = "Payments/Deposits totals don't match"


def test_FIBR0190_INV1_family_e_detected():
    # §7.1 — the header block `Date Description Payments Deposits Balance` plus the
    # legal marker is the fifth transactional layout. Before FIBR-0190 this fell
    # through to the generic PDF path, which imported ZERO of its rows.
    assert detect_standard_bank(_text("family_e_current.pdf")) is Family.E


_PRE_E_EXPECTED = [
    ("checksum_fail_a.pdf", Family.A),
    ("completeness_fail_a.pdf", Family.A),
    ("family_a_current.pdf", Family.A),
    # family_a_current with an invented account number, for the match path.
    ("family_a_numbered.pdf", Family.A),
    ("family_a_rcp_euro.pdf", Family.A),
    # A post-E addition (FIBR-0252), so it has no "as before" — but detection
    # is exactly what breaks if its column header or legal marker is ever
    # disturbed, which is why it earns a place in this list.
    ("family_a_zero_fee.pdf", Family.A),
    ("family_b_homeloan.pdf", Family.B),
    ("family_b_no_closing.pdf", Family.B),
    ("family_b_unstorable_balances.pdf", Family.B),
    ("family_c_creditcard.pdf", Family.C),
    ("family_c_fail.pdf", Family.C),
    ("family_d_moneymarket.pdf", Family.D),
    ("mixed_footer_a.pdf", Family.A),
    ("non_sb.pdf", None),
    ("quiet_month_a.pdf", Family.A),
    ("savings_no_closing.pdf", Family.A),
]


@pytest.mark.parametrize("name, expected", _PRE_E_EXPECTED)
def test_FIBR0190_INV2_existing_fixtures_detect_as_before(name, expected):
    # §7.2 — adding E steals no existing statement. Parametrised so a regression in
    # one family isn't masked behind a bundled assert.
    assert detect_standard_bank(_text(name)) is expected


def test_FIBR0190_INV2_covers_every_pre_e_fixture():
    # Guards the leg above against a new fixture landing uncovered (its list is
    # hand-written, so a glob mismatch is the failure mode). Names, not a count:
    # a renamed fixture, or one added as another goes, keeps the count.
    listed = {name for name, _family in _PRE_E_EXPECTED}
    on_disk = set(_PRE_E_FIXTURES)
    assert listed == on_disk, (
        "the hand-written detection list and the fixture folder disagree.\n"
        f"  on disk, not listed: {sorted(on_disk - listed)}\n"
        f"  listed, not on disk: {sorted(listed - on_disk)}"
    )


def test_FIBR0190_INV4_INV10_INV11_family_e_end_to_end():
    # §7.3 — amounts, dates and signs on the happy path. The stored amount is the
    # running-balance delta (INV-4); "Payments" is the money-OUT column despite the
    # word (INV-10); the date is re-assembled from three capture groups (INV-11).
    r = _parse("family_e_current.pdf")
    assert [d.amount_minor for d in r.drafts] == [
        -10000,
        -25000,
        -5000,
        43000,
        -33055,
        -100000,
    ]
    assert [d.occurred_on for d in r.drafts] == [
        "2026-02-02",
        "2026-02-03",
        "2026-02-04",
        "2026-02-07",
        "2026-02-09",
        "2026-02-11",
    ]
    # the wrapped description is folded whole into its transaction
    assert (
        r.drafts[1].description == "CARD PURCHASE 4067 ****1234 SUPERMARKET BRANCH 0042"
    )
    # E prints no "Statement from … to …" line (D7) — the span is min/max parsed date
    assert (r.period_start, r.period_end) == ("2026-02-02", "2026-02-11")


def test_FIBR0190_INV9_dmy_lead_widening_is_opt_in():
    # §7.4 / D5 — E's rows lead with a date, which no other family's do. Widening
    # `_looks_like_row` globally would promote a Family-A continuation line that
    # happens to start "12 Jan 25" into a row, and A's strict grammar would then
    # refuse the whole statement. The widening must be opt-in.
    line = "12 Jan 25 PAYMENT -10.00 90.00"
    assert _looks_like_row(line) is False
    assert _looks_like_row(line, dmy_lead=True) is True


def test_FIBR0363_a_family_a_continuation_leading_with_a_date_still_folds():
    # INV9 above pins the predicate's default; this pins the FOLD, the caller the
    # widening would actually reach. Mutating `_fold`'s own default to
    # dmy_lead=True survived every other test in this file (FIBR-0358).
    continuation = "12 Jan 25 REF 4421 INVOICE"
    assert _looks_like_row(continuation, dmy_lead=True), (
        "precondition: the line must be one the E widening would promote"
    )
    lines = [
        "BALANCE BROUGHT FORWARD 01 01 100.00",
        "PAYMENT TO SUPPLIER 10.00- 01 12 90.00",
        continuation,
        "DEPOSIT 5.00 01 14 95.00",
    ]
    r = _parse_family_a(lines, 2, "us", ("2025-01-01", "2025-01-31"))

    assert [d.amount_minor for d in r.drafts] == [-1000, 500]
    assert r.drafts[0].description == "PAYMENT TO SUPPLIER 12 Jan 25 REF 4421 INVOICE"


@pytest.mark.parametrize(
    "line, desc, amt, bal",
    [
        # a 2-decimal-looking token INSIDE the description: the `$`-anchored lazy
        # description means the LAST two money tokens win (D3).
        (
            "05 Feb 26 TRANSFER TO 12.34 ACCOUNT -20.00 580.00",
            "TRANSFER TO 12.34 ACCOUNT",
            "-20.00",
            "580.00",
        ),
        # a masked card number and bare digits in the description
        (
            "03 Feb 26 CARD PURCHASE 4067 ****1234 -250.00 650.00",
            "CARD PURCHASE 4067 ****1234",
            "-250.00",
            "650.00",
        ),
        # an R-prefixed reference token: no decimals, so `_MONEY` can't match it
        (
            "04 Feb 26 SERVICE FEE REF R000395711 -50.00 600.00",
            "SERVICE FEE REF R000395711",
            "-50.00",
            "600.00",
        ),
        # a LEADING-minus balance (the opposite of Family A's trailing convention)
        (
            "11 Feb 26 INSURANCE PREMIUM ORDER -1,000.00 -300.55",
            "INSURANCE PREMIUM ORDER",
            "-1,000.00",
            "-300.55",
        ),
        # money-in: no printed sign
        (
            "07 Feb 26 SALARY ACME PAYROLL 430.00 1,030.00",
            "SALARY ACME PAYROLL",
            "430.00",
            "1,030.00",
        ),
    ],
    ids=[
        "embedded_decimal",
        "masked_card",
        "r_reference",
        "negative_balance",
        "money_in",
    ],
)
def test_FIBR0190_INV3_row_grammar_accepts(line, desc, amt, bal):
    m = _E_ROW.match(line)
    assert m is not None
    assert (m["description"], m["amount"], m["balance"]) == (desc, amt, bal)


def test_FIBR0190_INV3_row_grammar_rejects_trailing_minus_balance():
    # D3 — a trailing-minus balance does not occur in the measured statement (0/182)
    # and is deliberately NOT admitted: failing the grammar refuses the statement
    # all-or-nothing, which is safer than guessing a sign.
    assert _E_ROW.match("09 Feb 26 RENT PAYMENT LANDLORD -330.55 699.45-") is None


def test_FIBR0190_INV3_folded_line_that_fails_the_grammar_raises_never_skips():
    # §7.9 — the fold accepts a date-led line under `dmy_lead=True`; the grammar
    # rejects it (one money token, not two). That must RAISE, not `continue` — a
    # skip is exactly how a mis-parse becomes a silent under-import.
    with pytest.raises(ValueError, match="didn't parse cleanly"):
        _parse_family_e(
            [
                "STATEMENT OPENING BALANCE 1,000.00",
                "12 Jan 26 ODD LINE 500.00",
            ],
            2,
            "us",
        )


def test_FIBR0190_INV5_missing_opening_marker_raises():
    # §7.5 — a statement with rows and no opening marker is refused, not started
    # from its first row's balance (§4.4).
    with pytest.raises(ValueError) as exc:
        _parse("family_e_no_opening.pdf")
    assert str(exc.value) == (
        "couldn't find the opening balance on this statement — "
        "try your bank's CSV or OFX export"
    )


@pytest.mark.parametrize(
    "name", ["family_e_totals_fail.pdf", "family_e_deposits_fail.pdf"]
)
def test_FIBR0190_INV6_printed_total_mismatch_raises(name):
    # §7.6 — BOTH halves have a red fixture. Each prints exactly one (mismatched)
    # total, so between them they also kill the "gate on both totals present"
    # mutation, which would skip a lone total and import cleanly. The rows in each
    # are internally consistent — only the printed total is wrong, as a dropped tail
    # would leave it — so the per-row chain cannot be what fails.
    with pytest.raises(ValueError, match=_E_TOTALS_MSG):
        _parse(name)


def test_FIBR0190_INV6_totals_message_is_distinct_from_the_per_row_gate():
    # The per-row gate describes a *running balance* disagreement, which is factually
    # wrong for a truncated tail (every surviving row still reconciles). §4.5 gives
    # the totals gate its own wording; the test contract requires them distinguishable.
    with pytest.raises(ValueError) as exc:
        _parse("family_e_totals_fail.pdf")
    assert str(exc.value) == (
        "this statement didn't add up — its printed Payments/Deposits totals "
        "don't match its transactions; try your bank's CSV or OFX export"
    )


def test_FIBR0190_INV7_INV8_no_totals_imports_on_per_row_gate_alone():
    # §7.7 / D9 — one statement has been observed, so absent totals must degrade to
    # Family-A behaviour rather than refuse. `closing_minor` is withheld (D10).
    r = _parse("family_e_no_totals.pdf")
    assert len(r.drafts) == 6
    assert r.closing_balance_minor is None


def test_FIBR0190_INV8_closing_minor_from_verified_totals():
    # §7.8 — E prints no closing balance, but its final running balance IS the
    # closing figure and the totals gate is what makes it trustworthy (D10).
    r = _parse("family_e_current.pdf")
    assert r.closing_balance_minor == -30055  # opening 1,000.00 + Σ = -300.55


def test_FIBR0190_INV8_lone_matching_total_verifies_but_withholds_closing_minor():
    # §7.8a — the ONLY leg that discriminates "return the anchor whenever any label
    # verified". The lone `Payments` total matches, so the import succeeds (D9) —
    # but only half the sum was corroborated, so FIBR-0171's forecast anchor gets
    # None rather than a number nothing checked (D10).
    r = _parse("family_e_one_total.pdf")
    assert len(r.drafts) == 6
    assert r.closing_balance_minor is None


@pytest.mark.parametrize(
    "name, message",
    [
        ("family_e_amount_corrupt.pdf", "amount doesn't match its balance change"),
        ("family_e_sign_flipped.pdf", "sign doesn't match its balance change"),
    ],
    ids=["magnitude", "sign"],
)
def test_FIBR0190_INV4_per_row_gate_red(name, message):
    # §7.11 — the only legs that falsify INV-4. The end-to-end "amount equals the
    # bracketing balance difference" assertion is true by construction (the delta IS
    # what's stored), so it stays green with the `_verify_row` call deleted or given
    # `check_sign=False`. These two fixtures are what notice.
    with pytest.raises(ValueError, match=message):
        _parse(name)


@pytest.mark.parametrize("name", _PRE_E_FIXTURES)
def test_FIBR0190_D6_no_existing_fixture_carries_the_e_opening_marker(name):
    # §7.10 — the premise that makes widening `_anchor_balance` / `_capture_opening`
    # globally safe (D6). It must be a text-EXTRACTION leg: the fixtures are binary
    # PDFs whose text streams a repo grep cannot read, so a `workspace_search`
    # returning 0 hits would prove nothing.
    assert "statement opening balance" not in _text(name).lower()


# --------------------------------------------------------------------------- #
# FIBR-0252 — per-row errors reach the caller
# --------------------------------------------------------------------------- #
# The thirteen authored lines of `family_a_zero_fee.pdf`, whose recipe (and the
# ablation table saying which of them are load-bearing) is
# docs/specs/FIBR-0252-standard-bank-row-errors.md § 4.2. Held here as an
# explicit allow-list for the INV-6 leg below.
_ZERO_FEE_PAGE = [
    "Standard Bank",
    "BANK STATEMENT / TAX INVOICE",
    "PRESTIGE CURRENT ACCOUNT Account Number 00 000 000 0",
    "Month-end Balance R1,000.00",
    "Statement from 1 May 2026 to 31 May 2026",
    "Details Service Fee Debits Credits Date Balance",
    "BALANCE BROUGHT FORWARD 05 01 1,000.00",
    "FAKE SHOP PURCHASE 100.00- 05 02 900.00",
    "SERVICE FEE WAIVED 0.00 05 03 900.00",
    "FAKE SALARY DEPOSIT 250.00 05 04 1,150.00",
    "Balance at date of statement 1,150.00",
    "Please verify all transactions reflected on this statement.",
    "The Standard Bank of South Africa Limited (Reg. No. 1962/000738/06)",
]


def _collapse(line: str) -> str:
    """`pdfplumber` does not promise to reproduce authored spacing, so the INV-6
    allow-list compares on collapsed whitespace rather than byte equality."""
    return " ".join(line.split())


def test_FIBR0252_parse_propagates_row_errors():
    """FIBR-0252 INV-1/INV-2/INV-3 — `parse` returns the RowErrors its family
    parser produced, instead of the literal `[]` that discarded them.

    `test_FIBR0216_zero_amount_row_degrades_instead_of_aborting_the_statement`
    above calls `_parse_family_a` DIRECTLY, which is why it passed for the whole
    life of this defect: it proves the family parser produces the error and says
    nothing about whether the public boundary returns it. This is that leg.

    The row-number assertions are not decoration (INV-2, and § 6's third failure
    mode): if `parse_transaction` were one day changed to accept zero amounts,
    the waived-fee line would become a draft and the errors comparison would go
    green against an empty list — `[1, 3]` is what notices.

    The span / closing / amount assertions are INV-3: propagating errors changes
    nothing else the parse returns. The 22-fixture corpus cannot pin that — none
    of those fixtures carries a RowError, so they pass identically either side of
    the fix (§ 11)."""
    r = _parse("family_a_zero_fee.pdf")

    assert [(e.row_number, str(e.reason)) for e in r.errors] == [
        (2, "amount must be non-zero")
    ], "the printed 0.00 line is reported, not silently dropped"
    assert [d.row_number for d in r.drafts] == [1, 3], (
        "the errored row is in neither channel twice, and is not a draft"
    )
    # INV-3 — the same drafts, span and closing as before the change.
    assert [d.amount_minor for d in r.drafts] == [-10000, 25000]
    assert r.period_start == "2026-05-01"
    assert r.period_end == "2026-05-31"
    assert r.closing_balance_minor == 115000


def test_FIBR0252_fixture_is_synthetic():
    """FIBR-0252 INV-6 — the committed fixture carries no real CUSTOMER or
    ACCOUNT data. Deliberately NOT "no real bank data": the detection marker
    `The Standard Bank of South Africa Limited (Reg. No. 1962/000738/06)` is a
    real published company registration number, it is REQUIRED for
    `detect_standard_bank` to fire at all (§ 4.2's ablation table), and every
    fixture in this suite carries it. Public corporate identity is not anybody's
    banking data — which is the line this invariant draws.

    A text-EXTRACTION leg, not a repo grep: the repo-wide corpus guard skips
    binary `.pdf` bytes, so for a committed PDF this is the ONLY check there is.

    An allow-list rather than a `FAKE`-prefix rule, which would be wrong on this
    very page — `SERVICE FEE WAIVED`, `BALANCE BROUGHT FORWARD` and `Balance at
    date of statement` carry no `FAKE`."""
    allowed = {_collapse(line) for line in _ZERO_FEE_PAGE}
    extracted = [
        _collapse(line)
        for line in _text("family_a_zero_fee.pdf").splitlines()
        if line.strip()
    ]

    assert extracted, "the fixture must have an extractable text layer at all"
    unexpected = [line for line in extracted if line not in allowed]
    assert not unexpected, (
        f"lines not in § 4.2's authored page: {unexpected} — the fixture was "
        "regenerated from something other than the recipe"
    )
    assert "PRESTIGE CURRENT ACCOUNT Account Number 00 000 000 0" in extracted, (
        "the account number must stay the suite's fake 00 000 000 0"
    )


def test_the_numbered_fixture_differs_only_in_its_fake_number():
    # The repo-wide corpus guard skips .pdf bytes, so the text layer is pinned here.
    expected = _text("family_a_current.pdf").replace("00 000 000 0", "11 111 111 1")
    assert _text("family_a_numbered.pdf") == expected


# --------------------------------------------------------------------------- #
# Bounds (INV-14)
# --------------------------------------------------------------------------- #
def test_INV14_row_cap_refuses(monkeypatch):
    monkeypatch.setattr("finbreak.importers.standard_bank._MAX_PDF_ROWS", 1)
    with pytest.raises(ValueError, match="too many transactions"):
        _parse("family_a_current.pdf")  # 3 drafts > 1


def test_INV14_page_cap_refuses(monkeypatch):
    monkeypatch.setattr("finbreak.importers.pdf_importer._MAX_PDF_PAGES", 1)
    with pytest.raises(ValueError, match="too many pages"):
        _parse("family_d_moneymarket.pdf")  # 2 pages > 1


# --------------------------------------------------------------------------- #
# Security (INV-12) — in-memory decrypt, no secret logged
# --------------------------------------------------------------------------- #
def test_INV12_encrypted_statement_decrypts_with_password():
    enc = _encrypt(_fx("family_a_current.pdf"), user="sentinel-pw-42")
    r = StandardBankImporter().parse(enc, 2, "sentinel-pw-42")
    assert r is not None and len(r.drafts) == 3


def test_INV12_wrong_password_raises_passworderror_without_leaking_secret(caplog):
    enc = _encrypt(_fx("family_a_current.pdf"), user="sentinel-pw-42")
    with caplog.at_level(logging.DEBUG, logger="finbreak"):
        with pytest.raises(pikepdf.PasswordError) as exc:
            StandardBankImporter().parse(enc, 2, "attempted-secret-99")
    # Assert on the ATTEMPTED password — the value that actually flows through
    # parse (the document's own "sentinel-pw-42" never reaches the code, so a
    # test that checked it would be vacuous — pdf_import INV-11 analogue).
    assert "attempted-secret-99" not in str(exc.value)
    assert not any("attempted-secret-99" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- #
# Wizard round-trip (INV-13, qtbot) — skips mapping like OFX
# --------------------------------------------------------------------------- #
@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


def _wizard(qtbot, service, acct):
    from finbreak.ui.import_wizard import ImportWizardWidget

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    return widget


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _patch_dialog(monkeypatch, responses):
    """Replace ``import_wizard.PasswordDialog`` with a scripted fake (the same
    pattern as tests/features/pdf_import). Each construction pops the next response
    dict (``password``/``remember``/``accept``); returns the account-name labels."""
    from finbreak.ui import import_wizard

    seq = iter(responses)
    shown: list[str] = []

    class _Fake(QDialog):
        """Real QDialog stand-in: auto-accepts (with the scripted password/remember)
        or rejects on show(), so the async _on_pdf_password slot runs through
        show_modal's real wiring (FIBR-0065 INV-5)."""

        def __init__(self, account_name, parent=None, retry=False):
            super().__init__(parent)
            self._r = next(seq)
            shown.append(account_name)

        def show(self):
            super().show()
            if self._r.get("accept", True):
                self.accept()
            else:
                self.reject()

        def password(self):
            return self._r.get("password", "")

        def remember(self):
            return self._r.get("remember", False)

    monkeypatch.setattr(import_wizard, "PasswordDialog", _Fake)
    return shown


def test_INV1_end_to_end_preview_result_pipeline(service):
    exponent = read_minor_unit_exponent(service.vault.connection)
    acct = _acct(service)
    result = StandardBankImporter().parse(_fx("family_a_current.pdf"), exponent)
    assert result is not None
    imp = ImportService(service.vault)
    preview = imp.preview_result(result, acct)
    assert preview.new_count == 3
    assert preview.period_start is not None and preview.period_end is not None
    imp.commit_import(preview, preview.period_start, preview.period_end, "stmt.pdf")
    # re-import the same statement -> all duplicate.
    reparsed = StandardBankImporter().parse(_fx("family_a_current.pdf"), exponent)
    assert reparsed is not None
    again = imp.preview_result(reparsed, acct)
    assert again.new_count == 0


def test_INV13_wizard_sb_pick_skips_mapping_lands_on_preview(qtbot, service, tmp_path):
    from finbreak.ui.import_wizard import _STEP_PREVIEW

    acct = _acct(service)
    path = _write(tmp_path, "current.pdf", _fx("family_a_current.pdf"))
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == _STEP_PREVIEW, "SB skips the map step"
    assert widget._import_button.isEnabled()
    widget._import_button.click()
    from finbreak.repositories.transactions import TransactionRepository

    assert TransactionRepository(service.vault.connection).count_for_account(acct) == 3


def test_INV13_wizard_reimport_adds_zero(qtbot, service, tmp_path):
    from finbreak.repositories.transactions import TransactionRepository

    acct, conn = _acct(service), service.vault.connection
    path = _write(tmp_path, "current.pdf", _fx("family_a_current.pdf"))
    w = _wizard(qtbot, service, acct)
    w._select_file(str(path))
    wait_for_pdf_read(qtbot, w)
    w._import_button.click()  # first import
    assert TransactionRepository(conn).count_for_account(acct) == 3
    w2 = _wizard(qtbot, service, acct)
    w2._select_file(str(path))
    import_again(w2)  # the same file again: FIBR-0088's question first
    wait_for_pdf_read(qtbot, w2)
    assert w2._preview.new_count == 0
    w2._import_button.click()
    assert TransactionRepository(conn).count_for_account(acct) == 3, "no new rows"


def test_INV13_wizard_encrypted_sb_prompts_then_previews(
    qtbot, service, tmp_path, monkeypatch
):
    # A locked SB statement: the wizard's `_try_decrypt` password state machine prompts,
    # decrypts in memory, THEN the SB reader parses and lands on preview — proving
    # the FIBR-0050 decrypt-once seam composes with the SB branch (not just the
    # generic PDF path the FIBR-0009 suite covers).
    from finbreak.ui.import_wizard import _STEP_PREVIEW

    acct = _acct(service)
    enc = _encrypt(_fx("family_a_current.pdf"), user="sentinel-pw-42")
    path = _write(tmp_path, "locked.pdf", enc)
    shown = _patch_dialog(monkeypatch, [{"password": "sentinel-pw-42"}])
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert len(shown) == 1, "the locked SB statement prompted once"
    assert widget._stack.currentIndex() == _STEP_PREVIEW, "decrypted SB -> preview"
    assert widget._preview.new_count == 3


def test_INV13_wizard_sb_checksum_failure_shows_friendly_message(
    qtbot, service, tmp_path
):
    # A non-reconciling SB statement surfaces the all-or-nothing ValueError as a
    # shown message (never a crashed Qt slot), and stays on the pick step so nothing
    # is imported.
    from finbreak.ui.import_wizard import _STEP_PICK

    acct = _acct(service)
    path = _write(tmp_path, "bad.pdf", _fx("checksum_fail_a.pdf"))
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == _STEP_PICK, "checksum fail stays on pick"
    assert "didn't add up" in widget._error.text()


def test_FIBR0252_preview_shows_the_error_row(qtbot, service, tmp_path):
    """FIBR-0252 INV-5 — the single-file preview interleaves the errored row into
    the row table in file order and counts it in the summary.

    Everything downstream of `parse` was already wired for this and was being
    starved by the empty list: `_preview_from_result` carries the errors into
    `ImportPreview`, `_fill_preview_table` interleaves them by `row_number`, and
    `_apply_preview_counts` renders "· N error".

    Asserted as an ORDERED sequence of (row-number cell, status cell) pairs, so
    it locks both halves of the invariant. A mapping keyed on the row-number
    cell would read the same and check less: it cannot fail on a re-ordering,
    which is precisely what INV-5's "stops interleaving" breakage looks like.
    Dropping `_fill_preview_table`'s `entries.sort(...)` renders `1, 3, 2`, and
    a set-like assertion stays green through it."""
    acct = _acct(service)
    path = _write(tmp_path, "zero-fee.pdf", _fx("family_a_zero_fee.pdf"))
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)

    table = widget._preview_table
    assert table.rowCount() == 3, "two drafts plus the errored row, interleaved"
    rows = [
        (table.item(row, 0).text(), table.item(row, 4).text())
        for row in range(table.rowCount())
    ]
    assert rows == [("1", "OK"), ("2", "Error"), ("3", "OK")], (
        "the errored statement row must be shown as an Error row, interleaved "
        "into the drafts in file order"
    )
    assert widget._summary_label.text().endswith("· 1 error"), (
        f"summary read {widget._summary_label.text()!r} — the error must be counted"
    )


def test_INV13_wizard_corrupt_pdf_shows_message_not_crash(qtbot, service, tmp_path):
    # A corrupt file that passes the %PDF- sniff makes pikepdf.open raise PdfError
    # (NOT a ValueError/OSError) — the wizard must surface a shown message, never
    # crash the Qt slot (coding.md § 2).
    from finbreak.ui.import_wizard import _STEP_PICK

    acct = _acct(service)
    corrupt = b"%PDF-1.4\ngarbage not a real pdf trailer\n"
    path = _write(tmp_path, "corrupt.pdf", corrupt)
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))  # must not raise
    assert widget._stack.currentIndex() == _STEP_PICK, "stays on pick, no crash"
    # Assert the friendly message itself (FIBR-0064), not merely that it is non-empty
    # — so a regression to a raw exception string would fail here.
    assert "couldn't read this pdf" in widget._error.text().lower()


def test_parse_maps_pdf_parse_error_to_value_error(monkeypatch):
    """A PDF pikepdf can open but pdfplumber can't parse fails as a friendly
    ValueError, not an unhandled non-ValueError crash. (indie-review H-D)"""
    import pdfplumber
    from pdfplumber.utils.exceptions import PdfminerException

    import finbreak.importers.pdf_importer as pdf_mod

    monkeypatch.setattr(pdf_mod, "_normalise_to_plaintext", lambda raw, pw: raw)

    def boom(*args, **kwargs):
        raise PdfminerException("bad content stream")

    monkeypatch.setattr(pdfplumber, "open", boom)
    with pytest.raises(ValueError):
        StandardBankImporter().parse(b"whatever", 2)


def test_parse_period_bad_month_returns_none_not_keyerror():
    """A non-English (Afrikaans "Januarie") or garbled month name in the period
    line yields None, not a bare KeyError that would crash the wizard.
    (indie-review H1)"""
    from finbreak.importers.standard_bank import _parse_period

    assert _parse_period("Statement from 1 January 2026 to 31 January 2026") == (
        "2026-01-01",
        "2026-01-31",
    )
    assert _parse_period("Statement from 1 Januarie 2026 to 31 Januarie 2026") is None
    assert _parse_period("Statement from 1 Bogus 2026 to 2 Bogus 2026") is None


def test_FIBR0050_INV11_gate_is_signed_for_families_that_print_a_sign():
    """The completeness gate compares SIGNED endpoints, not magnitudes.

    INV-11 states the reconciliation as `opening + Σ(signed) == printed closing`.
    A magnitude comparison accepts a truncation whose loss flips the reconciled
    sign, which is reachable on any account that goes overdrawn:

        opening  R100.00
        rows     -50.00, -100.00   -> printed closing -50.00

    Drop the trailing -100.00 row (the multi-page truncation this gate exists to
    catch) and `reconciled` is +50.00 against a printed -50.00. Under `abs()`
    those are equal, the gate passes, and R100.00 of spending is silently absent
    from the import.

    Family B is exempt and stays on magnitudes: its running-balance column prints
    unsigned magnitudes while its CLOSING BALANCE row prints a sign, which is the
    same reason `_verify_row` passes `check_sign=False` for B alone.
    """
    truncated = [TransactionDraft(1, "2025-03-02", -5000, "Fake Debit")]
    for family in (Family.A, Family.D, Family.E):
        with pytest.raises(ValueError, match="didn't add up"):
            _verify_checksum(family, Decimal("100.00"), truncated, Decimal("-50.00"), 2)

    # The same statement, complete, still reconciles — the gate is not merely
    # refusing everything.
    whole = [
        TransactionDraft(1, "2025-03-02", -5000, "Fake Debit"),
        TransactionDraft(2, "2025-03-03", -10000, "Fake Debit Two"),
    ]
    _verify_checksum(Family.A, Decimal("100.00"), whole, Decimal("-50.00"), 2)

    # Family B keeps the magnitude endpoint match, in the owed frame
    # (`|opening - Σ| == |closing|`, FIBR-0467). Owed R100 and one +R150
    # repayment reconcile to -50, which matches a printed -50 on magnitude
    # alone; a signed check would refuse it. That is the documented exemption
    # (FIBR-0357, parked), not an oversight.
    overpaid = [TransactionDraft(1, "2025-03-02", 15000, "Fake Repayment")]
    _verify_checksum(Family.B, Decimal("100.00"), overpaid, Decimal("-50.00"), 2)


def test_FIBR0467_INV2_family_b_checksum_runs_in_the_owed_frame():
    """Family B's rows are the negated balance delta, so its gate is
    `|opening - Σ| == |closing|`. These are `family_b_homeloan.pdf`'s figures:
    owed 1,000.00, fee -50.00, repayment +300.00, closing printed -750.00."""
    whole = [
        TransactionDraft(1, "2025-03-02", -5000, "Fake Service Fee"),
        TransactionDraft(2, "2025-03-05", 30000, "Fake Repayment"),
    ]
    _verify_checksum(Family.B, Decimal("1000.00"), whole, Decimal("-750.00"), 2)

    with pytest.raises(ValueError, match="didn't add up"):
        _verify_checksum(Family.B, Decimal("1000.00"), whole[:1], Decimal("-750.00"), 2)


# FIBR-0389 B10: the gate above is exercised through `_verify_checksum` with
# hand-built drafts. These run whole statements through the public `parse`,
# replacing only the PDF's text layer, so family detection, the row parser and
# the closing-balance capture are all the real code. The text is synthetic,
# shaped on family_a_current.pdf and family_d_moneymarket.pdf.
_OVERDRAWN_A = [
    "Standard Bank",
    "BANK STATEMENT / TAX INVOICE",
    "PRESTIGE CURRENT ACCOUNT Account Number 00 000 000 0",
    "Statement from 1 May 2026 to 31 May 2026",
    "Details Service Fee Debits Credits Date Balance",
    "BALANCE BROUGHT FORWARD 05 01 100.00",
    "FAKE SHOP PURCHASE 50.00- 05 02 50.00",
    "FAKE SHOP PURCHASE TWO 100.00- 05 03 50.00-",
    "Balance at date of statement 50.00-",
    "The Standard Bank of South Africa Limited (Reg. No. 1962/000738/06)",
]
_OVERDRAWN_D = [
    "Standard Bank",
    "MoneyMarket Select",
    "Bank Statement / Tax Invoice",
    "Transaction details",
    "Date",
    "Transaction description Withdrawals Deposits Interest rate Balance",
    "ccyy mm dd",
    "2026 03 01 Balance brought forward R100.00",
    "2026 03 02 Fake withdrawal -R50.00 R50.00",
    "2026 03 03 Fake withdrawal two -R100.00 R50.00-",
    "Balance as at 3 March 2026 R50.00-",
    "The Standard Bank of South Africa Limited (Reg. No. 1962/000738/06)",
]


def _parse_text(monkeypatch, lines: list[str], *more_pages: list[str]):
    import pdfplumber

    import finbreak.importers.pdf_importer as pdf_mod

    def _page(text: str) -> SimpleNamespace:
        return SimpleNamespace(extract_text=lambda: text)

    class _Pdf:
        pages = [_page("\n".join(p)) for p in (lines, *more_pages)]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(pdf_mod, "_normalise_to_plaintext", lambda raw, pw: raw)
    monkeypatch.setattr(pdfplumber, "open", lambda *a, **k: _Pdf())
    return StandardBankImporter().parse(b"%PDF", 2)


@pytest.mark.parametrize("lines", [_OVERDRAWN_A, _OVERDRAWN_D], ids=["A", "D"])
def test_FIBR0389_a_truncated_overdrawn_statement_is_refused_through_parse(
    monkeypatch, lines
):
    whole = _parse_text(monkeypatch, lines)
    assert whole is not None, "precondition: detected as Standard Bank"
    assert [d.amount_minor for d in whole.drafts] == [-5000, -10000], (
        "the complete statement is the control: it must import both rows"
    )

    # Drop the last row, the multi-page truncation the gate exists for: the
    # reconciled balance is +50.00 against a printed -50.00.
    truncated = [line for line in lines if "TWO" not in line.upper()]
    with pytest.raises(ValueError, match="didn't add up"):
        _parse_text(monkeypatch, truncated)


@pytest.mark.parametrize(
    "call",
    [
        lambda sb: sb._capture_opening(["nothing here"], "en"),
        lambda sb: sb._cc_opening("no brought-forward line", "en"),
        lambda sb: sb._parse_amount("1.2.3", "en"),
        lambda sb: sb._dmy_iso("01 Xyz 26"),
    ],
    ids=["opening", "cc-opening", "amount", "date"],
)
def test_FIBR0405_every_refusal_points_at_the_csv_or_ofx_export(call):
    """D10: every refusal tells the user what to do instead. Four raised a
    bare message (FIBR-0405)."""
    from finbreak.importers import standard_bank as sb

    with pytest.raises(ValueError, match="try your bank's CSV or OFX export"):
        call(sb)


@pytest.mark.parametrize(
    ("fixture", "where", "make", "size"),
    [
        ("family_a_current.pdf", "table", lambda n: "1.00 01 02 " * n, 2_200),
        ("family_c_creditcard.pdf", "table", lambda n: "1 Jan 26 " * n, 6_600),
        (
            "family_c_creditcard.pdf",
            "next page",
            lambda n: "1 Jan 26 x " + "1" * n + "x",
            24_000,
        ),
    ],
    ids=["A-row-tails", "C-many-dates", "C-headerless-page"],
)
def test_FIBR0476_one_very_long_line_does_not_stall_the_import(
    monkeypatch, fixture, where, make, size
):
    """A crafted PDF can put one line of tens of thousands of characters on a
    page: pdfplumber returns one ``Tj`` of tiny glyphs as a single line. Family
    A's row pattern and Family C's amount-ending check retried from every
    character, so their time grew with the square of the line's length and one
    such line held the import for many seconds (FIBR-0476). Accepting or
    refusing the statement are both fine answers; only the time is under test,
    as growth: a line four times longer must not cost sixteen times as much."""
    text = _text(fixture).splitlines()
    family = detect_standard_bank("\n".join(text))
    assert family is not None, "precondition: the statement is detected"

    def cost(line: str) -> float:
        lines = list(text)
        pages = [lines]
        if where == "table":
            lines.insert(_table_region(lines, family).stop, line)
            assert line in lines[_table_region(lines, family)], (
                "precondition: the line sits inside the transaction table"
            )
        else:
            # A credit-card continuation page with no column header: the reader
            # scans every line of it for the first real row (FIBR-0112).
            pages.append([line])
            assert _table_region([line], family) == slice(0, 0), (
                "precondition: the page has no column header and no row"
            )
        best = float("inf")
        for _ in range(3):
            # CPU time, so other workers' load is not counted.
            started = time.process_time()
            try:
                _parse_text(monkeypatch, *pages)
            except ValueError:
                pass
            best = min(best, time.process_time() - started)
        return best

    short, long = cost(make(size // 4)), cost(make(size))
    assert long < 8 * max(short, 0.005), (
        f"a line 4x longer took {long / max(short, 0.005):.0f}x as long "
        f"({short:.3f}s -> {long:.3f}s)"
    )


def test_FIBR0501_family_d_reads_a_leading_minus_balance(monkeypatch):
    # FIBR-0501: INV-5 says Family D prints its sign LEADING ("-R4,200.00"),
    # but the row pattern's balance group took only "R…" with an optional
    # trailing "-", so a negative "-R50.00" balance refused the whole statement.
    # Run through the public parse so the closing check reads "-R50.00" too.
    lines = [line.replace("R50.00-", "-R50.00") for line in _OVERDRAWN_D]
    assert "2026 03 03 Fake withdrawal two -R100.00 -R50.00" in lines, "precondition"
    result = _parse_text(monkeypatch, lines)
    assert result is not None, "precondition: detected as Standard Bank"
    assert [d.amount_minor for d in result.drafts] == [-5000, -10000]
    assert result.closing_balance_minor == -5000
