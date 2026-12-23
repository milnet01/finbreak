"""FIBR-0013 D7 — ExportDialog: the INV-14 gating + account master-toggle state
machine + `options()` shape + pre-fill mapping.

Pure widget logic under the pytest-qt `qtbot`; the dialog holds no vault ref (it
is handed the account list + the pre-fill prefs), so no vault fixture is needed.
"""

import pytest
from PySide6.QtCore import QLocale
from PySide6.QtWidgets import QFormLayout, QGroupBox, QLabel, QLineEdit, QRadioButton

from finbreak.models import Account
from finbreak.services.pdf_export import ExportOptions
from finbreak.services.reporting import (
    MODE_CURRENT_MONTH,
    MODE_PREVIOUS_MONTH,
    MODE_SPECIFIC_MONTH,
    MODE_SPECIFIC_YEAR,
    MODE_YEAR_TO_DATE,
    ReportPrefs,
)
from finbreak.ui.export_dialog import MIN_EXPORT_PASSWORD_LEN, ExportDialog

pytestmark = pytest.mark.features

_A = Account(1, "Current", "current", "2026-01-01T00:00:00Z")
_B = Account(2, "Savings", "savings", "2026-01-01T00:00:00Z")
_PREFS = ReportPrefs(MODE_SPECIFIC_MONTH, year=2026, month=1)


def _dialog(qtbot, accounts=(_A, _B), selected=None, prefs=_PREFS):
    # An int is one account's id: the dashboard's single-account scope.
    scope = frozenset({selected}) if isinstance(selected, int) else selected
    d = ExportDialog(list(accounts), prefs, scope, base_currency="ZAR")
    qtbot.addWidget(d)
    return d


def _btn(d):
    return d._export_button()


def test_FIBR0336_month_picker_uses_the_locales_own_digits(qtbot):
    """coding.md § 5.2: numbers go through QLocale. Under a locale with its own
    digits the month labels must be in those digits, zero-padded with the
    locale's zero — not Western digits from an f-string."""
    previous = QLocale()
    QLocale.setDefault(QLocale("ar_EG"))
    try:
        d = _dialog(qtbot)
        picker = d._month_picker
        labels = [picker.itemText(i) for i in range(picker.count())]
    finally:
        QLocale.setDefault(previous)
    assert labels[0] == "٠١" and labels[-1] == "١٢", labels
    assert picker.itemData(0) == 1, "the stored value stays the plain int"


def test_the_period_list_matches_homes_and_every_stored_mode(qtbot, paths):
    """The dialog opens on Home's period, so both must offer the same modes, with
    the same labels, and between them every mode a vault can store."""
    from conftest import _PW
    from finbreak.services.accounts import AccountService
    from finbreak.services.alerts import AlertService
    from finbreak.services.auth import AuthService
    from finbreak.services.month_summary import MonthSummaryService
    from finbreak.services.preferences import _REPORT_MODES, PreferencesService
    from finbreak.services.recurring import RecurringService
    from finbreak.services.reporting import ReportingService
    from finbreak.ui.home import HomeView

    service = AuthService(*paths)
    service.first_run(bytearray(_PW), "ZAR")
    home = HomeView(
        ReportingService(service.vault),
        AccountService(service.vault),
        PreferencesService(service.vault),
        recurring=RecurringService(service.vault),
        alerts=AlertService(service.vault),
        month_summary=MonthSummaryService(service.vault),
    )
    qtbot.addWidget(home)

    def periods(combo):
        return [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]

    dialog = _dialog(qtbot)
    exported = periods(dialog._period_selector)
    assert exported == periods(home._period_selector)
    assert {mode for _label, mode in exported} == _REPORT_MODES
    service.lock()


@pytest.mark.parametrize(
    ("mode", "month_shown", "year_shown"),
    [
        (MODE_PREVIOUS_MONTH, False, False),
        (MODE_CURRENT_MONTH, False, False),
        (MODE_YEAR_TO_DATE, False, False),
        (MODE_SPECIFIC_YEAR, False, True),
        (MODE_SPECIFIC_MONTH, True, True),
    ],
)
def test_FIBR0393_a_hidden_picker_takes_its_label_with_it(
    qtbot, mode, month_shown, year_shown
):
    """D7: the Month and Year pickers appear only in the modes that use them. A
    hidden picker must not leave its "Month" / "Year" label standing alone beside
    nothing — the default Previous-month mode showed both bare labels."""
    d = _dialog(qtbot)
    selector = d._period_selector
    selector.setCurrentIndex(selector.findData(mode))
    form = d._month_picker.parentWidget().layout()
    assert isinstance(form, QFormLayout)
    for picker, shown in ((d._month_picker, month_shown), (d._year_picker, year_shown)):
        label = form.labelForField(picker)
        assert isinstance(label, QLabel)
        assert picker.isHidden() is not shown
        assert label.isHidden() is not shown, label.text()


# -- pre-fill --------------------------------------------------------------- #
def test_prefill_none_ticks_all_accounts(qtbot):
    d = _dialog(qtbot, selected=None)
    assert d._all_accounts_check.isChecked()
    assert d.options().account_ids is None


def test_prefill_specific_id_ticks_only_that_row(qtbot):
    d = _dialog(qtbot, selected=2)
    assert not d._all_accounts_check.isChecked()
    assert d.options().account_ids == frozenset({2})


def test_FIBR0217_dialog_offers_no_theme_choice(qtbot):
    """The Light/Dark radio pair is gone with the dark export (FIBR-0217).

    Asserted on the WIDGETS rather than on the options object: a dialog that
    still built the radios but stopped reading them would pass an options-only
    check while showing the user a control that does nothing.
    """
    d = _dialog(qtbot)
    assert not d.findChildren(QRadioButton)
    labels = [b.title() for b in d.findChildren(QGroupBox)]
    assert "Theme" not in labels


def test_sections_default_all_on(qtbot):
    o = _dialog(qtbot).options()
    assert o.include_summary and o.include_charts and o.include_transactions


def test_options_is_export_options(qtbot):
    assert isinstance(_dialog(qtbot).options(), ExportOptions)


# -- INV-14 gating ---------------------------------------------------------- #
def test_export_disabled_with_no_section(qtbot):
    d = _dialog(qtbot)
    d._summary_check.setChecked(False)
    d._charts_check.setChecked(False)
    d._transactions_check.setChecked(False)
    assert not _btn(d).isEnabled()
    assert _btn(d).toolTip()  # the one-line reason


def test_export_disabled_with_no_account(qtbot):
    d = _dialog(qtbot, selected=None)
    d._all_accounts_check.setChecked(False)  # enables + ticks all rows
    for chk in d._account_checks.values():
        chk.setChecked(False)  # untick every row
    assert not _btn(d).isEnabled()


def test_password_too_short_disables(qtbot):
    d = _dialog(qtbot)
    d._password.setText("a" * (MIN_EXPORT_PASSWORD_LEN - 1))
    d._confirm.setText("a" * (MIN_EXPORT_PASSWORD_LEN - 1))
    assert not _btn(d).isEnabled()


def test_password_mismatch_disables(qtbot):
    d = _dialog(qtbot)
    d._password.setText("longenough")
    d._confirm.setText("different!!")
    assert not _btn(d).isEnabled()


def test_valid_password_enables_and_is_verbatim(qtbot):
    d = _dialog(qtbot)
    d._password.setText("longenough")
    d._confirm.setText("longenough")
    assert _btn(d).isEnabled()
    assert d.options().password == "longenough"


def test_blank_password_wins_over_typed_confirm(qtbot):
    d = _dialog(qtbot)
    d._confirm.setText("ignored12")  # blank password field wins (INV-1/INV-14)
    assert _btn(d).isEnabled()
    assert d.options().password is None


def test_whitespace_password_of_min_length_is_allowed(qtbot):
    d = _dialog(qtbot)
    spaces = " " * MIN_EXPORT_PASSWORD_LEN
    d._password.setText(spaces)
    d._confirm.setText(spaces)
    assert _btn(d).isEnabled()
    assert d.options().password == spaces  # not stripped


# -- account master-toggle state machine ------------------------------------ #
def test_all_accounts_disables_rows(qtbot):
    d = _dialog(qtbot, selected=None)
    assert all(not chk.isEnabled() for chk in d._account_checks.values())


def test_unticking_all_enables_and_pre_ticks_rows(qtbot):
    d = _dialog(qtbot, selected=None)
    d._all_accounts_check.setChecked(False)
    assert all(c.isEnabled() and c.isChecked() for c in d._account_checks.values())
    assert d.options().account_ids == frozenset({1, 2})  # a full set, not None


def test_reticking_every_row_stays_full_set_not_none(qtbot):
    d = _dialog(qtbot, selected=2)  # All off, only row 2 ticked
    for chk in d._account_checks.values():
        chk.setChecked(True)
    assert d.options().account_ids == frozenset({1, 2})  # only the master yields None


def test_show_toggle_unmasks_both_fields(qtbot):
    d = _dialog(qtbot)
    d._show_check.setChecked(True)
    assert d._password.echoMode() == QLineEdit.EchoMode.Normal
    assert d._confirm.echoMode() == QLineEdit.EchoMode.Normal
    d._show_check.setChecked(False)
    assert d._password.echoMode() == QLineEdit.EchoMode.Password


# -- period + helper text --------------------------------------------------- #
def test_options_prefs_come_from_the_selector(qtbot):
    d = _dialog(qtbot, prefs=ReportPrefs(MODE_SPECIFIC_YEAR, year=2025))
    prefs = d.options().prefs
    assert prefs.mode == MODE_SPECIFIC_YEAR
    assert prefs.year == 2025


def test_helper_text_mentions_blank_and_minimum(qtbot):
    d = _dialog(qtbot)  # hold a ref: a temporary is GC'd before `.text()` reads it
    text = d._helper.text().lower()
    assert "blank" in text
    assert str(MIN_EXPORT_PASSWORD_LEN) in text


# --------------------------------------------------------------------------- #
# FIBR-0087 INV-16 — the dialog never hands the service a mixed scope
# (docs/specs/FIBR-0087-per-account-currency.md)
# --------------------------------------------------------------------------- #
_USD = Account(3, "Offshore", "savings", "2026-01-01T00:00:00Z", currency="USD")
_ZAR = Account(1, "Current", "current", "2026-01-01T00:00:00Z", currency="ZAR")
_ZAR2 = Account(2, "Savings", "savings", "2026-01-01T00:00:00Z")  # NULL reads ZAR


def test_FIBR0087_INV16_refuses_two_currencies_accepts_one(qtbot):
    d = _dialog(qtbot, accounts=(_ZAR, _ZAR2, _USD), selected=None)
    # All accounts in a mixed vault would be a mixed scope.
    assert not _btn(d).isEnabled()
    assert _btn(d).toolTip() == "Choose accounts that share one currency."

    d._all_accounts_check.setChecked(False)
    d._account_checks[1].setChecked(True)
    d._account_checks[2].setChecked(True)
    d._account_checks[3].setChecked(False)
    assert _btn(d).isEnabled()  # two ZAR accounts, one stored as NULL
    assert d.options().account_ids == frozenset({1, 2})

    d._account_checks[3].setChecked(True)
    assert not _btn(d).isEnabled()
    assert _btn(d).toolTip() == "Choose accounts that share one currency."


def test_FIBR0087_INV16_usd_scope_starts_with_exactly_the_usd_accounts(qtbot):
    d = _dialog(qtbot, accounts=(_ZAR, _ZAR2, _USD), selected=frozenset({3}))
    assert not d._all_accounts_check.isChecked()
    ticked = {aid for aid, c in d._account_checks.items() if c.isChecked()}
    assert ticked == {3}
    assert _btn(d).isEnabled()


def test_FIBR0504_an_ampersand_in_an_account_name_is_shown(qtbot):
    """Qt reads a single "&" as a shortcut marker and does not draw it."""
    joint = Account(3, "Mine & Yours", "current", "2026-01-01T00:00:00Z")
    d = _dialog(qtbot, accounts=(joint,))
    check = d._account_checks[3]
    assert check.shortcut().isEmpty()
    assert check.text().replace("&&", "&") == "Mine & Yours"


def test_FIBR0504_an_ampersand_in_the_remember_box_is_shown(qtbot):
    from finbreak.ui.password_dialog import PasswordDialog

    dialog = PasswordDialog("Mine & Yours")
    qtbot.addWidget(dialog)
    assert dialog._remember.shortcut().isEmpty()
    assert "Mine && Yours" in dialog._remember.text()
