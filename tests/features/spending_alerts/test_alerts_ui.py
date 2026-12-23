"""FIBR-0185 — the Home Alerts button + AlertsDialog (qtbot).

Supersedes the FIBR-0172 inline alerts card. The card's height varied with the
alert count, so the whole dashboard shifted whenever one appeared or was
dismissed; the alerts now sit behind a fixed-height button that carries the count
and opens a dialog. The FIBR-0172 dismiss contract (INV-18: calls
``AlertService.dismiss`` inside a ``VaultLockedError``-silent guard, then rebuilds
in place) is unchanged — it just lives in the dialog now.

The views read the app clock (``app_today`` in ``ui.home`` and
``ui.alerts_dialog``), so every test pins both to ``_TODAY`` and seeds relative to
it -- a fixture seeded from the real date drifts from the app clock across a
midnight. Offscreen Qt (conftest); no network, no real
financial data (testing.md § 6).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from PySide6 import QtGui
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QWidget

from conftest import _PW
from finbreak.errors import VaultLockedError
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.accounts import AccountService
from finbreak.services.alerts import AlertService
from finbreak.services.auth import AuthService
from finbreak.services.month_summary import MonthSummaryService
from finbreak.services.preferences import PreferencesService
from finbreak.services.recurring import RecurringService
from finbreak.services.reporting import ReportingService
from finbreak.services.transactions import read_minor_unit_exponent
from finbreak.ui.alerts_dialog import AlertsDialog

pytestmark = pytest.mark.features

_TODAY = date(2026, 3, 18)


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch) -> None:
    for module in ("finbreak.ui.home", "finbreak.ui.alerts_dialog"):
        monkeypatch.setattr(f"{module}.app_today", lambda: _TODAY)


@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


def _acct(svc: AuthService) -> int:
    return AccountService(svc.vault).list_accounts()[0].id


def _add(svc: AuthService, day: str, minor: int, desc: str) -> None:
    TransactionRepository(svc.vault.connection).add(_acct(svc), day, minor, desc)


def _home(svc: AuthService, alerts: AlertService):
    from finbreak.ui.home import HomeView

    return HomeView(
        ReportingService(svc.vault),
        AccountService(svc.vault),
        PreferencesService(svc.vault),
        RecurringService(svc.vault),
        alerts,
        MonthSummaryService(svc.vault),
    )


def _dialog(svc: AuthService, alerts: AlertService) -> AlertsDialog:
    return AlertsDialog(
        alerts,
        ReportingService(svc.vault).base_currency(),
        read_minor_unit_exponent(svc.vault.connection),
    )


def _seed_one_new_recurring(svc: AuthService) -> None:
    """Three monthly OUT charges ending today: a suggested OUT stream (occurrences 3)
    -> exactly one new-recurring alert, regardless of the date the test runs."""
    for offset in (60, 30, 0):
        _add(svc, (_TODAY - timedelta(days=offset)).isoformat(), -9_999, "Spotify")


def _dismiss_buttons(root) -> list[QPushButton]:
    return [
        b for b in root.findChildren(QPushButton) if b.objectName() == "alert_dismiss"
    ]


def _alerts_button(home) -> QPushButton:
    button = home.findChild(QPushButton, "alerts_button")
    assert button is not None
    return button


# --------------------------------------------------------------------------- #
# The Home button — the dashboard's whole alert surface
# --------------------------------------------------------------------------- #
def test_button_is_quiet_and_disabled_when_no_alerts(qtbot, service) -> None:
    # A lone transaction: the dashboard renders, but nothing raises an alert.
    _add(service, (_TODAY - timedelta(days=5)).isoformat(), -5_000, "One-off")
    home = _home(service, AlertService(service.vault))
    qtbot.addWidget(home)

    button = _alerts_button(home)
    assert button.text() == "Alerts"  # no count when there is nothing to count
    assert not button.isEnabled()


def test_button_carries_the_count_and_enables_when_alerts(qtbot, service) -> None:
    _seed_one_new_recurring(service)
    home = _home(service, AlertService(service.vault))
    qtbot.addWidget(home)

    button = _alerts_button(home)
    assert button.text() == "Alerts (1)"
    assert button.isEnabled()


def test_button_click_asks_the_shell_to_open_the_dialog(qtbot, service) -> None:
    _seed_one_new_recurring(service)
    home = _home(service, AlertService(service.vault))
    qtbot.addWidget(home)

    with qtbot.waitSignal(home.alerts_requested, timeout=30_000):
        _alerts_button(home).click()


def test_dashboard_no_longer_holds_an_inline_alerts_card(qtbot, service) -> None:
    """The regression this item exists for: nothing on the dashboard grows or
    shrinks with the alert count, so the layout below can't be shoved around."""
    _seed_one_new_recurring(service)
    home = _home(service, AlertService(service.vault))
    qtbot.addWidget(home)

    assert home.findChild(QWidget, "dashboard_alerts") is None
    assert _dismiss_buttons(home) == []


def test_refresh_alerts_re_reads_the_count(qtbot, service) -> None:
    """What the shell calls after a dismiss inside the dialog."""
    _seed_one_new_recurring(service)
    alerts = AlertService(service.vault)
    home = _home(service, alerts)
    qtbot.addWidget(home)
    assert _alerts_button(home).text() == "Alerts (1)"

    alerts.dismiss("new_recurring:spotify")
    home.refresh_alerts()

    assert _alerts_button(home).text() == "Alerts"
    assert not _alerts_button(home).isEnabled()


def test_refresh_alerts_is_vault_locked_silent(qtbot, service, monkeypatch) -> None:
    _seed_one_new_recurring(service)
    alerts = AlertService(service.vault)
    home = _home(service, alerts)
    qtbot.addWidget(home)

    def boom(today: date) -> list:
        raise VaultLockedError("auto-lock fired mid-render")

    monkeypatch.setattr(alerts, "alerts", boom)
    home.refresh_alerts()  # must NOT raise — the dashboard is being torn down

    assert not _alerts_button(home).isEnabled()


# --------------------------------------------------------------------------- #
# The dialog — the FIBR-0172 rows + dismiss contract, rehomed
# --------------------------------------------------------------------------- #
def test_dialog_shows_one_row_per_alert(qtbot, service) -> None:
    _seed_one_new_recurring(service)
    dialog = _dialog(service, AlertService(service.vault))
    qtbot.addWidget(dialog)

    assert len(_dismiss_buttons(dialog)) == 1
    empty = dialog.findChild(QWidget, "alerts_empty")
    assert empty is not None and empty.isHidden()


def test_dialog_dismiss_calls_service_rebuilds_and_announces(
    qtbot, service, monkeypatch
) -> None:
    _seed_one_new_recurring(service)
    alerts = AlertService(service.vault)
    calls: list[str] = []
    real = alerts.dismiss

    def spy(key: str) -> None:
        calls.append(key)
        real(key)

    monkeypatch.setattr(alerts, "dismiss", spy)
    dialog = _dialog(service, alerts)
    qtbot.addWidget(dialog)

    buttons = _dismiss_buttons(dialog)
    assert len(buttons) == 1
    with qtbot.waitSignal(dialog.changed, timeout=30_000):
        buttons[0].click()

    assert calls == ["new_recurring:spotify"]
    # Rebuilt in place: the row is gone and the dialog says so rather than closing.
    assert _dismiss_buttons(dialog) == []
    empty = dialog.findChild(QWidget, "alerts_empty")
    assert empty is not None and not empty.isHidden()


def test_FIBR0216_dismiss_buttons_are_individually_named(qtbot, service) -> None:
    """FIBR-0216 — the dismiss control was a bare `tr("✕")` with no accessible name,
    so a screen reader announced N identically-unnamed buttons (WCAG 4.1.2) and a
    translator got a glyph with no context to work from. The glyph is data now; the
    accessible name is the translated part and says WHICH alert it dismisses."""
    _seed_one_new_recurring(service)
    dialog = _dialog(service, AlertService(service.vault))
    qtbot.addWidget(dialog)

    (button,) = _dismiss_buttons(dialog)
    assert button.accessibleName(), "the dismiss control has an accessible name"
    assert "Spotify".lower() in button.accessibleName().lower(), (
        "and it identifies the alert it acts on, not just 'Dismiss'"
    )
    # The tooltip is escaped against Qt's rich-text guess (audit row 36), so compare
    # what it SHOWS rather than its source string.
    assert _as_qt_shows(button.toolTip(), Qt.TextFormat.AutoText) == (
        button.accessibleName()
    )


def test_FIBR0216_dismiss_computes_the_alert_set_once_not_twice(
    qtbot, service, monkeypatch
) -> None:
    """FIBR-0216 — a dismiss re-renders the dialog's rows (computing the alert set)
    and then Home's `refresh_alerts` computed the identical set again for its count:
    two full unfiltered transaction scans plus two recurring-detection passes per
    click. `changed` now carries the count the dialog already holds.

    Driven through the real shell: the second computation lived in the wiring
    from the dialog to Home, which a dialog built on its own never reaches. The
    count is taken on the class, because the shell builds its own services."""
    from finbreak.ui.main_window import MainWindow

    _seed_one_new_recurring(service)
    real = AlertService.alerts
    calls: list[object] = []

    def counting(self, today):
        calls.append(today)
        return real(self, today)

    monkeypatch.setattr(AlertService, "alerts", counting)
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()
    home = window._home_tab
    assert home is not None
    assert _alerts_button(home).text() == "Alerts (1)", "precondition: one alert"

    _alerts_button(home).click()  # the shell opens the dialog on alerts_requested
    dialog = window._dialog
    assert isinstance(dialog, AlertsDialog), "the shell opened the alerts dialog"

    calls.clear()  # ignore the build-time renders
    with qtbot.waitSignal(dialog.changed, timeout=30_000):
        _dismiss_buttons(dialog)[0].click()

    assert len(calls) == 1, (
        f"the alert set is computed once per dismiss, not {len(calls)}"
    )
    assert _alerts_button(home).text() == "Alerts", (
        "and Home takes the remaining count the dialog carried"
    )


def test_dialog_dismiss_is_vault_locked_silent(qtbot, service, monkeypatch) -> None:
    _seed_one_new_recurring(service)
    alerts = AlertService(service.vault)

    hits: list[str] = []

    def boom(key: str) -> None:
        hits.append(key)
        raise VaultLockedError("auto-lock fired mid-click")

    monkeypatch.setattr(alerts, "dismiss", boom)
    dialog = _dialog(service, alerts)
    qtbot.addWidget(dialog)

    buttons = _dismiss_buttons(dialog)
    assert len(buttons) == 1
    buttons[0].click()  # must NOT raise — the handler swallows VaultLockedError
    # A click that never reached the raiser would pass the row check below too.
    assert hits == ["new_recurring:spotify"], "the click reached the locked vault"
    # The dismiss failed, so the row is still present.
    assert len(_dismiss_buttons(dialog)) == 1


def test_FIBR0328_missed_payment_due_date_reads_in_the_users_format(qtbot, service):
    """A missed-payment alert names its due date in the user's date format
    (2026-08-31 audit, LOW/INFO).

    It is the only date this dialog shows, and it was a raw ISO string — so a
    user who had chosen a format saw it obeyed on the tabs and ignored on the
    one screen telling them they had missed a payment.

    ``_summary`` is pure, so the alert is constructed rather than detected: the
    detector cannot be asked for a specific due date, and the due date is the
    whole point.
    """
    from datetime import date

    from finbreak.models import AlertKind, SpendingAlert
    from finbreak.services.preferences import DateTimePrefs

    alert = SpendingAlert(
        kind=AlertKind.MISSED_DEBIT,
        key="missed:gym",
        label="Gym",
        amount_minor=19_900,
        baseline_minor=0,
        on=date(2026, 1, 5),
        currency="ZAR",
    )
    dialog = AlertsDialog(
        AlertService(service.vault),
        ReportingService(service.vault).base_currency(),
        read_minor_unit_exponent(service.vault.connection),
        prefs=DateTimePrefs("system", "dd/MM/yyyy", "system"),
    )
    qtbot.addWidget(dialog)

    summary = dialog._summary(alert)
    assert "05/01/2026" in summary, f"the due date ignored the preference: {summary!r}"
    assert "2026-01-05" not in summary, f"still showing a raw ISO date: {summary!r}"


def _as_qt_shows(text: str, fmt) -> str:
    """The characters Qt actually puts on screen for ``text`` shown in ``fmt``.

    ``AutoText`` is what a QLabel defaults to and the ONLY mode a tooltip has: Qt
    guesses with ``mightBeRichText`` and, on a hit, renders the string as HTML."""
    if fmt is Qt.TextFormat.PlainText:
        return text
    # mightBeRichText lives on QtGui's Qt namespace, not QtCore's.
    rich = fmt is Qt.TextFormat.RichText or QtGui.Qt.mightBeRichText(text)
    doc = QtGui.QTextDocument()
    if rich:
        doc.setHtml(text)
    else:
        doc.setPlainText(text)
    return doc.toPlainText()


def test_FIBR0367_row36_bank_text_is_shown_as_typed_not_as_markup(
    qtbot, service, monkeypatch
) -> None:
    """2026-09-27 audit row 36 — an alert names a merchant taken from the bank's
    description text, and both the row's label and its Dismiss tooltip let Qt guess
    whether that text was markup. A description carrying ``<b>`` or ``<img src=…>``
    was drawn as formatting — and an image tag asks Qt to load a local file — so the
    user saw something other than what the bank sent. month_summary.py and
    forecast.py were fixed for the same class (FIBR-0327)."""
    from finbreak.models import AlertKind, SpendingAlert

    name = "<b>Gym</b><img src=x>"
    alert = SpendingAlert(
        kind=AlertKind.NEW_RECURRING,
        key="new_recurring:gym",
        label=name,
        amount_minor=19_900,
        baseline_minor=0,
        on=None,
        currency="ZAR",
    )
    alerts = AlertService(service.vault)
    monkeypatch.setattr(alerts, "alerts", lambda _today: [alert])
    dialog = _dialog(service, alerts)
    qtbot.addWidget(dialog)

    shown = [
        _as_qt_shows(label.text(), label.textFormat())
        for label in dialog.findChildren(QLabel)
        if name in label.text()
    ]
    assert shown, "the alert row's label carries the merchant name"
    for text in shown:
        assert name in text, f"the label drew the name as markup: {text!r}"

    (button,) = _dismiss_buttons(dialog)
    tip = _as_qt_shows(button.toolTip(), Qt.TextFormat.AutoText)
    assert name in tip, f"the tooltip drew the name as markup: {tip!r}"
    assert tip == button.accessibleName(), "hover and screen reader say the same"


def test_FIBR0397_dismiss_never_destroys_the_button_inside_its_own_click(
    qtbot, service
):
    """_render detached each old row with setParent(None), which hands it to
    Python; the row and its button were then freed at once - inside the clicked
    signal of that very button. Qt's rule is that a sender is freed later, from
    the event loop."""
    import shiboken6

    _seed_one_new_recurring(service)
    for offset in (60, 30, 0):  # a second stream, so two rows are rebuilt
        _add(service, (_TODAY - timedelta(days=offset)).isoformat(), -5_000, "Gym")
    dialog = _dialog(service, AlertService(service.vault))
    qtbot.addWidget(dialog)
    buttons = _dismiss_buttons(dialog)
    assert len(buttons) == 2, "precondition: two alert rows"
    button = buttons[0]  # the first row: a later row's pass must not free it

    button.click()

    assert shiboken6.isValid(button), "the button was destroyed inside its click"
    assert button not in _dismiss_buttons(dialog), "the old row has left the dialog"
    qtbot.waitUntil(lambda: not shiboken6.isValid(button), timeout=30_000)
