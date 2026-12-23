"""FIBR-0051 — app-shell UX redesign. Enforces tests/features/app_shell/spec.md.

The shell (`MainWindow(QMainWindow)`) + its dialogs are driven headless via the
pytest-qt `qtbot`. Happy paths run a real ~47 MiB Argon2id derivation on a worker
thread (the FIBR-0004 `qtbot.waitSignal` pattern); only INV-2f monkeypatches a
`DeriveWorker` stub to catch the mid-flight state the real derivation is too fast
to hold. Every vault lives under `tmp_path`; no network, no real data.
"""

import re
import sys
from decimal import Decimal
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import QEvent, QLocale, Qt, QThread
from PySide6.QtGui import QAction, QDesktopServices, QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QFormLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QToolBar,
    QWidget,
)

from conftest import _PW, _pump_deferred_delete
from finbreak.errors import VaultStateError
from finbreak.migrations import DEFAULT_ACCOUNT_NAME
from finbreak.repositories.accounts import AccountRepository
from finbreak.services.auth import AuthService
from finbreak.services.transactions import TransactionService
from finbreak.ui import main_window
from finbreak.ui._amount import format_amount
from finbreak.ui._worker import DeriveWorker
from finbreak.ui.export_dialog import ExportDialog
from finbreak.ui.first_run import FirstRunDialog
from finbreak.ui.import_wizard import ImportWizardWidget
from finbreak.ui.main_window import MainWindow, _wait_cursor
from finbreak.ui.manual_entry import ManualEntryDialog
from finbreak.ui.unlock import UnlockDialog

pytestmark = pytest.mark.features


@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    yield svc
    svc.lock()


def _page(window: MainWindow) -> QWidget:
    """The page the shell's stack shows now, failing if there is none."""
    stack = window.centralWidget()
    assert isinstance(stack, QStackedWidget)
    page = stack.currentWidget()
    assert page is not None
    return page


def _workspace(window: MainWindow) -> QTabWidget:
    """The unlocked shell's tabbed workspace, failing if it is anything else."""
    workspace = _page(window)
    assert isinstance(workspace, QTabWidget)
    return workspace


def _default_id(service: AuthService) -> int:
    accounts = AccountRepository(service.vault.connection).list_all()
    return next(a.id for a in accounts if a.name == DEFAULT_ACCOUNT_NAME)


def _unlocked_home_shell(qtbot, service) -> MainWindow:
    """A shell driven past routing to a live Home (test-setup note (a): a headless
    first_run leaves both files present, so __init__ routes to the locked shell;
    _enter_unlocked drives to Home exactly as a real unlock success does)."""
    service.first_run(bytearray(_PW), "ZAR")
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()
    return window


class _StubWorker(DeriveWorker):
    """A DeriveWorker whose start() never completes — holds the dialog in the
    'derivation in flight' state the real ~1–2 s Argon2id can't be caught in
    (INV-2f). failed() is forced by the test to drive the completion path."""

    def start(  # never runs; the derivation stays pending
        self, priority: QThread.Priority = QThread.Priority.InheritPriority
    ) -> None:
        pass


def test_FIBR0114_user_input_resets_idle_timer(qtbot, service, monkeypatch):
    # The shell must treat user activity as "still using the app": a key/mouse event
    # anywhere re-arms the idle-lock countdown via AuthService.notify_activity, so the
    # timeout is measured from the last interaction, not from unlock (FIBR-0114).
    window = _unlocked_home_shell(qtbot, service)
    calls: list[bool] = []
    monkeypatch.setattr(service, "notify_activity", lambda: calls.append(True))
    key = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(window, key)
    assert calls, "a user-input event must reset the idle-lock countdown"


# --------------------------------------------------------------------------- #
# INV-1 — chrome parts + canonical action set
# --------------------------------------------------------------------------- #
def test_INV1_chrome_parts_and_action_set(qtbot, service):
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)

    assert window.menuBar() is not None
    assert window.findChildren(QToolBar), "a toolbar exists"
    assert isinstance(window.centralWidget(), QStackedWidget)
    assert window.statusBar() is not None

    for name in (
        "action_manual_entry",
        "action_import",
        "action_settings",  # FIBR-0055: File → Settings…
        "action_export",  # FIBR-0013: File → Export report as PDF…
        "action_accounts",
        "action_categories",
        "action_lock",
        "action_quit",
        "action_home",
        # FIBR-0052: Statements nav + the vault-independent Window menu actions.
        "action_statements",
        "action_center_window",
        "action_reset_layout",
        "action_about",
        "action_check_updates",  # FIBR-0054: Help → Check for updates…
        "action_donate_github",
        "action_donate_patreon",
        "action_donate_paybru",
        "action_report_issue",  # FIBR-0156: top-level Report an Issue, right of Donate
    ):
        assert window.findChild(QAction, name) is not None, name


# --------------------------------------------------------------------------- #
# INV-2 — startup routing (window first, popup over it)
# --------------------------------------------------------------------------- #
def test_INV2a_first_run_happy_path(qtbot, service):
    window = MainWindow(service)
    qtbot.addWidget(window)

    assert _page(window).objectName() == "placeholder_welcome"
    assert isinstance(window._dialog, FirstRunDialog)
    assert not window._toolbar.isEnabled(), "chrome disabled until the vault exists"

    dlg = window._dialog
    dlg._password.setText(_PW.decode())
    dlg._confirm.setText(_PW.decode())
    with qtbot.waitSignal(dlg.completed, timeout=15000):
        dlg._submit.click()

    assert window._toolbar.isEnabled()
    workspace = _workspace(window)
    assert workspace.objectName() == "workspace"
    assert workspace.currentWidget().objectName() == "tab_home"


def test_INV2b_unlock_happy_path(qtbot, service):
    service.first_run(bytearray(_PW), "ZAR")
    TransactionService(service.vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "coffee"
    )
    service.lock()

    window = MainWindow(service)
    qtbot.addWidget(window)
    assert _page(window).objectName() == "placeholder_locked"
    assert isinstance(window._dialog, UnlockDialog)

    dlg = window._dialog
    dlg._password.setText("the wrong password")
    with qtbot.waitSignal(dlg.unlock_failed, timeout=15000):
        dlg._unlock_button.click()
    assert not window._toolbar.isEnabled()
    assert isinstance(window._dialog, UnlockDialog), "the dialog stays for a retry"

    # FIBR-0095: a wrong attempt now imposes a 1 s backoff (submit disabled + the
    # entry gate owes a delay). Clear it so this happy-path round-trip exercises the
    # unlock path, not the separately-tested throttle (tests/features/unlock_throttle).
    dlg._countdown.stop()
    dlg._throttle.reset()
    dlg._set_submit_enabled(True)

    dlg._password.setText(_PW.decode())
    with qtbot.waitSignal(dlg.unlocked, timeout=15000):
        dlg._unlock_button.click()
    assert window._toolbar.isEnabled()
    workspace = _workspace(window)
    assert workspace.objectName() == "workspace"
    assert workspace.currentWidget().objectName() == "tab_home"


def test_INV2c_mixed_pair_raises_at_construction(qtbot, paths):
    vault_path, sidecar_path = paths
    vault_path.write_bytes(b"partial vault, no sidecar")  # a mixed pair
    service = AuthService(vault_path, sidecar_path)
    with pytest.raises(VaultStateError):
        MainWindow(service)


def test_INV2d_first_run_cancel_quits(qtbot, service, monkeypatch, paths):
    window = MainWindow(service)
    qtbot.addWidget(window)
    dlg = window._dialog
    assert isinstance(dlg, FirstRunDialog)

    # The app ends by CLOSING its only window, not by QApplication.quit(): quit()
    # skips closeEvent, so the update-worker drain and the geometry save never
    # ran, and a launch check still in flight aborted the process (full audit
    # 2026-09-27, row 29 -- the fix the Quit action already had).
    window.show()
    drained = []
    real_drain = window._drain_update_workers

    def _counting_drain():
        drained.append(1)
        return real_drain()

    monkeypatch.setattr(window, "_drain_update_workers", _counting_drain)
    dlg.reject()
    assert drained == [1], "dismissing first-run must run the window's close path"
    assert not window.isVisible(), "dismissing first-run closes the only window"
    assert QApplication.quitOnLastWindowClosed(), "so the app ends with it"
    vault_path, _ = paths
    assert not vault_path.exists(), "no vault was created"


def test_INV2e_unlock_cancel_leaves_locked_shell(qtbot, service, monkeypatch):
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)
    dlg = window._dialog
    assert isinstance(dlg, UnlockDialog)

    calls = []
    monkeypatch.setattr(QApplication, "quit", lambda *a: calls.append(1))
    dlg.reject()
    assert calls == [], "dismissing unlock does NOT quit"
    assert _page(window).objectName() == "placeholder_locked"
    assert window._dialog is None

    button = window.findChild(QPushButton, "button_unlock")
    assert button is not None
    button.click()
    assert isinstance(window._dialog, UnlockDialog), "Unlock button re-opens the dialog"


@pytest.mark.parametrize("kind", ["unlock", "first_run"])
def test_INV2f_no_cancel_during_derivation_crash(qtbot, service, monkeypatch, kind):
    if kind == "unlock":
        service.first_run(bytearray(_PW), "ZAR")
        service.lock()
        import finbreak.ui.unlock as unlock_module

        monkeypatch.setattr(unlock_module, "DeriveWorker", _StubWorker)
        unlock = UnlockDialog(service)
        dlg: UnlockDialog | FirstRunDialog = unlock
        dlg._password.setText(_PW.decode())
        submit = unlock._unlock_button
    else:
        import finbreak.ui.first_run as first_run_module

        monkeypatch.setattr(first_run_module, "DeriveWorker", _StubWorker)
        first_run = FirstRunDialog(service)
        dlg = first_run
        dlg._password.setText(_PW.decode())
        first_run._confirm.setText(_PW.decode())
        submit = first_run._submit
    qtbot.addWidget(dlg)

    submit.click()
    assert dlg._worker is not None, "a derivation is in flight"

    dlg.reject()
    dlg.close()
    assert shiboken6.isValid(dlg), "reject()/close is a no-op mid-derivation"
    assert dlg._worker is not None, "the worker is not torn down"
    assert not dlg._cancel.isEnabled(), "Cancel is disabled while deriving"

    dlg._worker.failed.emit(RuntimeError("boom"))
    assert dlg._worker is None
    assert dlg._cancel.isEnabled(), "Cancel re-enabled once the worker clears"


# --------------------------------------------------------------------------- #
# INV-3 — no transaction data while locked (security)
# --------------------------------------------------------------------------- #
def test_INV3_no_transaction_data_while_locked(qtbot, service):
    service.first_run(bytearray(_PW), "ZAR")
    TransactionService(service.vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "coffee"
    )
    service.lock()

    window = MainWindow(service)
    qtbot.addWidget(window)
    current = _page(window)
    assert current.objectName() == "placeholder_locked"
    # No data-bearing widget (the relocated transaction table) survives the lock.
    from finbreak.ui.transactions import TransactionsView

    assert not isinstance(current, TransactionsView)
    assert window._live is None, "no content widget holds decrypted rows while locked"


# --------------------------------------------------------------------------- #
# INV-4 — lock/auto-lock returns to the locked shell, window intact
# --------------------------------------------------------------------------- #
def test_INV4a_autolock_destroys_content_same_window(qtbot, service):
    # FIBR-0052 reshape: the destroyed object is now the whole tabbed workspace
    # (all four data tabs), not a single HomeView (INV-3).
    window = _unlocked_home_shell(qtbot, service)
    workspace = _workspace(window)
    assert workspace.objectName() == "workspace"

    service._on_idle_timeout()  # production entry: lock() then on_auto_lock()
    assert service._key is None, "auto-lock wipes the key"
    _pump_deferred_delete()

    assert not shiboken6.isValid(workspace), (
        "the workspace (decrypted rows) is destroyed"
    )
    assert _page(window).objectName() == "placeholder_locked"
    assert not window._toolbar.isEnabled()
    count = window.findChild(QLabel, "status_txn_count")
    assert count is not None
    assert count.isHidden(), "the transaction count is hidden while locked"
    assert isinstance(window._dialog, UnlockDialog), "the UnlockDialog re-opened"


def test_INV4c_autolock_empties_the_rows_before_the_deferred_delete(qtbot, service):
    """FIBR-0216 — the row above pumps the deferred-delete queue before asserting,
    which is precisely what a nested modal loop does NOT do.

    `deleteLater` posts a `DeferredDelete` event and Qt holds those until the event
    loop returns to the level the object was created at. So an auto-lock that fires
    while a nested loop is running — Help→About, a QFileDialog — leaves the
    workspace alive, with every decrypted row still in its item models, until the
    user dismisses that box. Unattended, which is the case auto-lock exists for.

    This asserts the wipe happens at LOCK time by deliberately NOT pumping: the
    tables are empty while the object is still valid."""
    from PySide6.QtWidgets import QTableView, QTableWidget

    def filled_tables(workspace):
        # The Transactions table is a QTableView over a model (FIBR-0097), so it
        # is named here; a bare findChildren(QTableView) would also catch the
        # date pickers' calendars, which always have rows.
        tables = [
            *workspace.findChildren(QTableWidget),
            workspace.findChild(QTableView, "transactions_table"),
        ]
        return [
            t.objectName() for t in tables if t is not None and t.model().rowCount() > 0
        ]

    window = _unlocked_home_shell(qtbot, service)
    TransactionService(service.vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "ZZSECRETMEMO"
    )
    workspace = _workspace(window)
    assert window._transactions_tab is not None
    window._transactions_tab.refresh()
    assert "transactions_table" in filled_tables(workspace), (
        "the fixture put rows on screen before the lock"
    )

    service._on_idle_timeout()  # no _pump_deferred_delete() — the whole point

    assert shiboken6.isValid(workspace), (
        "the widget is still alive — this is the deferred-delete window under test"
    )
    still_filled = filled_tables(workspace)
    assert not still_filled, f"decrypted rows survived the lock in: {still_filled}"


def test_INV4a_lock_drops_every_tab_reference(qtbot, service):
    """`_clear_live` must null EVERY cached tab reference, not eight of nine.

    The workspace is destroyed on lock, but the shell keeps a Python attribute per
    tab. `_forecast_tab` was missed when Forecast was appended to the list
    (FIBR-0171), so after a lock the shell still held the wrapper of a destroyed
    ForecastWidget — the one property INV-3/D5 exists to guarantee — and
    `_refresh_tab` guards only on `is not None`, never `shiboken6.isValid`, so any
    path reaching it between a lock and a rebuild reads a deleted object.

    Asserted over the attribute set rather than a hand-written list, so the next
    tab appended cannot reintroduce the same omission.
    """
    window = _unlocked_home_shell(qtbot, service)
    # Widget-valued `*_tab` attributes only — `_initial_tab` is the restored tab
    # INDEX, an int, and is meant to survive a lock.
    tab_attrs = [
        n
        for n in vars(window)
        if n.endswith("_tab") and isinstance(getattr(window, n), QWidget)
    ]
    assert len(tab_attrs) >= 9, f"expected the full tab set, found {tab_attrs}"
    assert "_forecast_tab" in tab_attrs

    service._on_idle_timeout()
    _pump_deferred_delete()

    still_held = [n for n in tab_attrs if getattr(window, n) is not None]
    assert not still_held, (
        f"these tab references survived the lock: {still_held} — a destroyed "
        "widget's wrapper must not be reachable from the locked shell"
    )


def test_forecast_navigation_reports_its_own_destination(qtbot, service):
    """Opening a tab puts that tab's own name in the status bar, not another's."""
    window = _unlocked_home_shell(qtbot, service)
    window._tab_actions["forecast"].trigger()

    message = window.statusBar().currentMessage()
    assert message == "Forecast", (
        f"the Forecast action must report Forecast, got {message!r}"
    )


def test_FIBR0498_recurring_navigation_reports_its_destination(qtbot, service):
    """Recurring sets the status bar too, so it never keeps the previous word."""
    window = _unlocked_home_shell(qtbot, service)
    window._tab_actions["recurring"].trigger()

    message = window.statusBar().currentMessage()
    assert message == "Recurring", (
        f"the Recurring action must report Recurring, got {message!r}"
    )


def test_refresh_ignores_the_no_tab_index(qtbot, service, monkeypatch):
    """Qt reports index -1 once no tab is left; it must not reach the last tab."""
    window = _unlocked_home_shell(qtbot, service)
    refreshed: list[str] = []
    monkeypatch.setattr(
        type(window._forecast_tab), "refresh", lambda _self: refreshed.append("x")
    )
    window._refresh_tab(-1)
    assert refreshed == []


def test_wait_cursor_is_restored_after_an_exception(qtbot):
    """A fault nobody caught must not leave the app under a stuck wait cursor."""
    with pytest.raises(RuntimeError):
        with _wait_cursor():
            assert QApplication.overrideCursor() is not None
            raise RuntimeError
    assert QApplication.overrideCursor() is None


def test_INV4b_autolock_closes_open_manual_dialog(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    window._action_manual_entry.trigger()
    manual = window._dialog
    assert isinstance(manual, ManualEntryDialog)

    service._on_idle_timeout()
    _pump_deferred_delete()

    assert not shiboken6.isValid(manual), "the entry dialog is destroyed on auto-lock"
    assert isinstance(window._dialog, UnlockDialog), "the re-opened dialog is Unlock"


# --------------------------------------------------------------------------- #
# INV-5 — FIBR-0004 key lifetime untouched
# --------------------------------------------------------------------------- #
def test_INV5_key_lifetime_untouched(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    assert service.on_auto_lock is not None, "the shell wires the auto-lock callback"
    assert service._key is not None

    window._action_lock.trigger()
    assert service._key is None, "a manual lock wipes the key"


# --------------------------------------------------------------------------- #
# INV-6 — content routing, done returns Home
# --------------------------------------------------------------------------- #
def test_INV6a_content_routing_switches_tabs_stable_instances(qtbot, service):
    # FIBR-0052 reshape (INV-2/INV-2a): the nav actions SWITCH the workspace's
    # current tab (never rebuild it); the tab widget instances are stable across
    # switches, unlike the old build-a-fresh-widget-then-done-returns-Home model.
    window = _unlocked_home_shell(qtbot, service)
    workspace = _workspace(window)
    assert workspace.objectName() == "workspace"

    for name in ("transactions", "accounts", "categories", "statements", "home"):
        window._tab_actions[name].trigger()
        assert workspace.currentWidget().objectName() == f"tab_{name}", name

    # INV-2a: re-triggering returns the SAME instance (a switch, not a rebuild).
    window._tab_actions["accounts"].trigger()
    first = workspace.currentWidget()
    window._tab_actions["home"].trigger()
    window._tab_actions["accounts"].trigger()
    assert workspace.currentWidget() is first, (
        "the Accounts tab is switched, not rebuilt"
    )


# --------------------------------------------------------------------------- #
# INV-7 — status bar narrates activity
# --------------------------------------------------------------------------- #
def test_INV7_status_bar_count_and_messages(qtbot, service):
    service.first_run(bytearray(_PW), "ZAR")
    TransactionService(service.vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "coffee"
    )
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()

    count = window.findChild(QLabel, "status_txn_count")
    assert count is not None
    assert not count.isHidden()
    assert count.text() == "1 transaction(s)"

    window._status("Working…")  # a transient message (a tr()-wrapped literal)
    assert window.statusBar().currentMessage() == "Working…"
    # When the transient expires (simulated by clearing it), the bar settles back
    # to the resting "Ready" rather than going blank (INV-7).
    window.statusBar().clearMessage()
    assert window.statusBar().currentMessage() == "Ready"

    window._action_lock.trigger()
    assert count.isHidden(), "the count is hidden while locked"


# --------------------------------------------------------------------------- #
# INV-8 — Donate hands funding pages to the OS browser (no app fetch)
# --------------------------------------------------------------------------- #
def test_INV8a_donate_opens_exact_urls(qtbot, service, monkeypatch):
    window = _unlocked_home_shell(qtbot, service)
    calls = []

    def _record_open(url):
        calls.append(url.toString())
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", _record_open)

    window._action_donate_github.trigger()
    window._action_donate_patreon.trigger()
    window._action_donate_paybru.trigger()

    assert calls == [
        main_window.DONATE_GITHUB,
        main_window.DONATE_PATREON,
        main_window.DONATE_PAYBRU,
    ]


def test_INV8a_funding_yml_in_sync():
    funding = Path(__file__).resolve().parents[3] / ".github" / "FUNDING.yml"
    values = {}
    for raw in funding.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        # The real file uses YAML flow-sequences: strip [ ] brackets and quotes.
        value = value.strip().strip("[]").strip().strip('"').strip("'")
        values[key.strip()] = value

    assert (
        main_window.DONATE_GITHUB == f"https://github.com/sponsors/{values['github']}"
    )
    assert main_window.DONATE_PATREON == f"https://www.patreon.com/{values['patreon']}"
    assert main_window.DONATE_PAYBRU == values["custom"]


# --------------------------------------------------------------------------- #
# INV-8b — Report an Issue hands the issue page to the OS browser (no app fetch)
# --------------------------------------------------------------------------- #
def test_INV8b_report_issue_opens_url(qtbot, service, monkeypatch):
    window = _unlocked_home_shell(qtbot, service)
    calls = []

    def _record_open(url):
        calls.append(url.toString())
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", _record_open)

    window._action_report_issue.trigger()

    assert calls == [main_window.REPORT_ISSUE_URL]
    assert (
        main_window.REPORT_ISSUE_URL
        == "https://github.com/milnet01/finbreak/issues/new"
    )


# --------------------------------------------------------------------------- #
# INV-9 — manual-entry round-trip
# --------------------------------------------------------------------------- #
def test_INV9_manual_entry_roundtrip_from_home(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    txn = TransactionService(service.vault)
    before = len(txn.list_transactions())

    window._action_manual_entry.trigger()
    dlg = window._dialog
    assert isinstance(dlg, ManualEntryDialog)
    dlg._amount.setText("-12.34")
    dlg._description.setText("coffee")
    with qtbot.waitSignal(dlg.committed):
        dlg._add_button.click()

    assert len(txn.list_transactions()) == before + 1
    workspace = _workspace(window)
    assert workspace.currentWidget().objectName() == "tab_transactions", (
        "committing lands on the Transactions tab so the new row is visible (D11)"
    )


def test_INV9_manual_entry_roundtrip_from_non_home(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    workspace = _workspace(window)
    window._tab_actions["accounts"].trigger()
    assert workspace.currentWidget().objectName() == "tab_accounts"

    window._action_manual_entry.trigger()
    dlg = window._dialog
    assert isinstance(dlg, ManualEntryDialog)
    dlg._amount.setText("100.00")
    dlg._description.setText("salary")
    with qtbot.waitSignal(dlg.committed):
        dlg._add_button.click()

    assert workspace.currentWidget().objectName() == "tab_transactions", (
        "committing from any tab lands on Transactions so the new row is visible (D11)"
    )


def test_FIBR0049_amount_and_description_carry_a_visible_hint(qtbot, service):
    # A non-technical tester could not tell what Amount and Description wanted.
    # The hint is on screen, not only a placeholder that vanishes on typing, and a
    # screen reader hears it with the field.
    window = _unlocked_home_shell(qtbot, service)
    window._action_manual_entry.trigger()
    dlg = window._dialog
    assert isinstance(dlg, ManualEntryDialog)
    form = dlg.findChild(QFormLayout)
    assert form is not None

    fields: list[tuple[QWidget, tuple[str, ...]]] = [
        (dlg._amount, ("Money in", "Money out", "minus")),
        (dlg._description, ("What it was for",)),
    ]
    for field, words in fields:
        position = form.getWidgetPosition(field)
        assert isinstance(position, tuple)  # the stub types it as plain object
        row = position[0]
        hint_item = form.itemAt(row + 1, QFormLayout.ItemRole.FieldRole)
        assert hint_item is not None
        hint = hint_item.widget()
        assert isinstance(hint, QLabel) and hint.isVisible(), field.objectName()
        assert all(w in hint.text() for w in words), hint.text()
        assert field.accessibleDescription() == hint.text()
        assert form.itemAt(row + 1, QFormLayout.ItemRole.LabelRole) is None, (
            "an empty label beside the hint is a blank a screen reader announces"
        )


def _chrome_actions(window: MainWindow) -> list[QAction]:
    # Read off the real toolbar and File/View menus rather than a copy of the
    # production list, so a new navigation action is covered without anyone
    # remembering to add it here (FIBR-0072 review). Lock and Quit are the two
    # that are meant to end an import.
    actions = (
        window._toolbar.actions()
        + window._menu_file.actions()
        + window._menu_view.actions()
    )
    keep = {window._action_lock, window._action_quit}
    unique = dict.fromkeys(a for a in actions if not a.isSeparator() and a not in keep)
    return list(unique)


def test_FIBR0072_navigating_away_cannot_discard_an_open_import(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    window._action_import.trigger()
    wizard = window._live
    assert isinstance(wizard, ImportWizardWidget)

    for action in _chrome_actions(window):
        action.trigger()
        window._teardown_dialog()  # an action that opens a dialog closes it again
        assert window._live is wizard, (
            f"{action.objectName()} discarded the import in progress"
        )
    assert window._action_lock.isEnabled(), "Lock stays reachable mid-import"

    wizard.done.emit()  # what the wizard's Cancel and finish both send

    for action in _chrome_actions(window):
        assert action.isEnabled(), f"{action.objectName()} stayed off after import"


def test_FIBR0072_a_lock_mid_import_does_not_leave_navigation_off(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    window._action_import.trigger()

    window._action_lock.trigger()
    assert service.unlock(bytearray(_PW))  # what the unlock dialog's worker does
    window._enter_unlocked()

    for action in _chrome_actions(window):
        assert action.isEnabled(), f"{action.objectName()} stayed off after unlock"


def test_FIBR0072_a_late_done_after_auto_lock_keeps_the_locked_chrome_off(
    qtbot, service
):
    # The wizard can still emit `done` after an auto-lock destroyed it: a warning
    # it opened was showing, and its deferred delete has not run yet. What keeps
    # the chrome off is the lock's wipe blocking the wizard's signals
    # (`_clear_decrypted_rows`); this pins that against the FIBR-0072 re-enable.
    window = _unlocked_home_shell(qtbot, service)
    window._action_import.trigger()
    wizard = window._live
    assert isinstance(wizard, ImportWizardWidget)

    service._on_idle_timeout()
    assert shiboken6.isValid(wizard), "precondition: the delete is still pending"
    wizard.done.emit()

    for action in (
        window._action_import,
        window._action_manual_entry,
        window._action_export,
        window._action_settings,
    ):
        assert not action.isEnabled(), f"{action.objectName()} is live while locked"


def test_INV9_manual_entry_cancel_and_invalid(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    txn = TransactionService(service.vault)
    before = len(txn.list_transactions())

    window._action_manual_entry.trigger()
    dlg = window._dialog
    assert isinstance(dlg, ManualEntryDialog)
    dlg._amount.setText("not-a-number")
    dlg._description.setText("x")
    dlg._add_button.click()
    assert dlg._error.text() != "", "an invalid amount shows an in-dialog error"
    assert len(txn.list_transactions()) == before, "nothing was inserted"
    assert window._dialog is dlg, "the dialog stays open"

    dlg.reject()  # Cancel
    assert window._dialog is None
    assert len(txn.list_transactions()) == before, "Cancel inserts nothing"


# The Home empty/data page toggle moved to the dashboard suite when Home became
# the dashboard (FIBR-0012): tests/features/dashboard/test_dashboard.py
# (test_INV7_empty_vault_shows_getting_started + _with_data_shows_dashboard).


# --------------------------------------------------------------------------- #
# INV-10 — every new widget is translation- and RTL-ready
# --------------------------------------------------------------------------- #
def test_INV10_no_fixed_geometry_in_new_ui():
    import finbreak.ui as ui_pkg

    ui_dir = Path(ui_pkg.__file__).parent
    pattern = re.compile(r"\.(setGeometry|move|resize)\(\s*\d")
    offenders = []
    for py in sorted(ui_dir.glob("*.py")):
        for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{py.name}:{lineno}")
    assert not offenders, f"fixed-geometry calls found: {offenders}"


def test_INV10_format_amount_localised(qtbot):
    from PySide6.QtCore import QLocale

    # format_amount renders via the DEFAULT QLocale, so pin the C locale (a "."
    # decimal separator) for a hermetic assertion — else a comma-decimal system
    # locale (e.g. de_DE → "12,34") would false-fail on the "." below.
    previous = QLocale()
    QLocale.setDefault(QLocale.c())
    try:
        rendered = format_amount(Decimal("-12.34"), "ZAR")
        assert "12.34" in rendered, "the amount renders via QLocale with 2 decimals"
    finally:
        QLocale.setDefault(previous)


# --------------------------------------------------------------------------- #
# FIBR-0105 — amount display: negative sign style (INV-3) + colour (INV-4/1)
# --------------------------------------------------------------------------- #
def test_FIBR0105_format_amount_sign_styles_are_locale_independent(qtbot):
    # Hermetic under any locale (incl. the CI C locale): the sign notation is
    # built by the formatter, not delegated to QLocale's negative pattern (INV-3).
    previous = QLocale()
    QLocale.setDefault(QLocale.c())
    try:
        minus = format_amount(Decimal("-25000"), "ZAR", "minus")
        assert minus.startswith("-") and "(" not in minus and ")" not in minus

        brackets = format_amount(Decimal("-25000"), "ZAR", "brackets")
        assert "(" in brackets and ")" in brackets and not brackets.startswith("-")

        # Positives and zero (incl. -0.00, which is not < 0) are bare under both.
        for style in ("minus", "brackets"):
            for value in (Decimal("69"), Decimal("0.00"), Decimal("-0.00")):
                bare = format_amount(value, "ZAR", style)
                assert not bare.startswith("-")
                assert "(" not in bare and ")" not in bare
    finally:
        QLocale.setDefault(previous)


def test_FIBR0105_format_amount_defaults_to_minus(qtbot):
    # The 2-arg default keeps the existing caller valid AND is the minus style.
    previous = QLocale()
    QLocale.setDefault(QLocale.c())
    try:
        assert format_amount(Decimal("-5"), "ZAR").startswith("-")
    finally:
        QLocale.setDefault(previous)


# --------------------------------------------------------------------------- #
# FIBR-0153 — symbol (not ISO code) + one space in the Amount string
# --------------------------------------------------------------------------- #
@pytest.fixture
def en_us_locale():
    """Pin the default locale: `_format_amount` writes the digits it gives."""
    previous = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))
    yield
    QLocale.setDefault(previous)


def test_FIBR0153_INV1_symbol_not_code(qtbot, en_us_locale):
    """INV-1: a formatted amount begins with the display symbol (R for ZAR), never
    the ISO code."""
    rendered = format_amount(Decimal("1234.49"), "ZAR")
    assert rendered.startswith("R"), rendered
    assert "ZAR" not in rendered, rendered


def test_FIBR0153_INV2_exactly_one_space(qtbot, en_us_locale):
    """INV-2: exactly one U+0020 between the symbol and the first magnitude digit."""
    rendered = format_amount(Decimal("1234.49"), "ZAR")
    assert re.match(r"^R 1", rendered), rendered
    assert not re.match(r"^R  1", rendered), rendered
    assert not re.match(r"^R1", rendered), rendered


def test_FIBR0153_INV3_magnitude_locale_grouped_no_iso_code(qtbot):
    """INV-3: pinned en_US → exact grouping, no ISO code; en_ZA robustness leg."""
    previous = QLocale()
    # (a) en_US (a non-C locale, so an ISO-code leak would actually show).
    QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))
    try:
        assert format_amount(Decimal("1234.49"), "ZAR") == "R 1,234.49"
        assert format_amount(Decimal("1234.00"), "ZAR") == "R 1,234.00"
        rendered = format_amount(Decimal("1234.49"), "ZAR")
        assert "ZAR" not in rendered and "USD" not in rendered, rendered
    finally:
        QLocale.setDefault(previous)

    # (b) en_ZA robustness: still starts "R ", carries no ISO code (digits/separators
    # are locale-dependent by design — nbsp-grouped — so we do NOT assert them).
    previous = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.SouthAfrica))
    try:
        rendered = format_amount(Decimal("1234.49"), "ZAR")
        assert rendered.startswith("R "), rendered
        assert "ZAR" not in rendered and "USD" not in rendered, rendered
    finally:
        QLocale.setDefault(previous)


def test_FIBR0153_INV4_sign_wraps_whole_body(qtbot):
    """INV-4: minus → -R …; brackets → (R …) — symbol inside the sign wrap."""
    previous = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))
    try:
        assert format_amount(Decimal("-1234.49"), "ZAR", "minus") == "-R 1,234.49"
        assert format_amount(Decimal("-1234.49"), "ZAR", "brackets") == "(R 1,234.49)"
    finally:
        QLocale.setDefault(previous)


def test_FIBR0153_INV5_unknown_code_degrades(qtbot, en_us_locale):
    """INV-5: an unmapped code falls back to the code itself, no crash."""
    rendered = format_amount(Decimal("1"), "XYZ")
    assert rendered.startswith("XYZ "), rendered


def test_FIBR0153_INV8_symbol_map_matches_exponent_map(qtbot):
    """INV-8: the symbol map and the supported-currency exponent map cover the
    exact same set of currencies (single home)."""
    from finbreak.services.currency import CURRENCY_EXPONENTS, CURRENCY_SYMBOLS

    assert set(CURRENCY_SYMBOLS) == set(CURRENCY_EXPONENTS)


# The Amount-column colour/direction rendering tests moved with the transaction
# table to the Transactions tab (FIBR-0012): see
# tests/features/transactions_tab/test_transactions_tab.py. The pure
# format_amount tests above stay here (the shared formatter is shell-wide).


# --------------------------------------------------------------------------- #
# FIBR-0037 — branded application/window icon
# --------------------------------------------------------------------------- #
def test_FIBR0037_app_icon_renders(qtbot):
    from PySide6.QtCore import QSize

    from finbreak.ui import icons
    from finbreak.ui.icons import app_icon

    # The raster app icon travels as package data in ui/icons/ beside the glyphs.
    assert icons._APP_ICON.is_file()
    # A non-null rendered pixmap proves the PNG actually loads (a broken/absent
    # file yields a null pixmap even though QIcon(path) is non-null).
    pixmap = app_icon().pixmap(QSize(64, 64))
    assert not pixmap.isNull() and not pixmap.size().isEmpty()


def test_FIBR0118_app_icon_has_transparent_corners(qtbot):
    """The app icon's corners are transparent (rounded tile), not a hard square, so
    the About box / taskbar don't show a solid block. A corner pixel must be fully
    transparent while the centre stays opaque."""
    from finbreak.ui.icons import app_icon

    image = app_icon().pixmap(512, 512).toImage()
    assert image.pixelColor(0, 0).alpha() == 0, "top-left corner must be transparent"
    assert image.pixelColor(511, 511).alpha() == 0, "corner must be transparent"
    assert image.pixelColor(256, 256).alpha() == 255, "centre must stay opaque"


def test_FIBR0116_toolbar_icon_muted_at_rest_vibrant_on_hover(qtbot):
    """A toolbar glyph renders a muted colour at rest (QIcon Normal) and a distinct
    vibrant colour on hover (QIcon Active) — the two pixmaps must differ."""
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    from finbreak.ui.icons import toolbar_icon

    ic = toolbar_icon("home")
    normal = ic.pixmap(QSize(32, 32), QIcon.Mode.Normal).toImage()
    active = ic.pixmap(QSize(32, 32), QIcon.Mode.Active).toImage()
    assert not normal.isNull() and not active.isNull()
    assert normal != active, "hover (Active) must differ from rest (Normal)"


def test_FIBR0116_colours_are_theme_aware_and_hover_is_more_saturated():
    """The rest/hover colours differ by theme, and the hover colour is more
    saturated than the rest colour (the 'pop' on mouse-over)."""
    from finbreak.ui.icons import _muted_vibrant

    dark_muted, dark_vibrant = _muted_vibrant(210, dark=True)
    light_muted, _ = _muted_vibrant(210, dark=False)
    assert dark_muted.name() != light_muted.name()  # tuned per theme
    assert dark_vibrant.saturationF() > dark_muted.saturationF()  # hover pops


def test_FIBR0116_unmapped_glyph_falls_back_to_neutral(qtbot, monkeypatch):
    """A glyph with no mapped hue returns the plain neutral icon, not a crash.

    Every shipped glyph has a hue, so the test takes one away. The mapped render
    must differ from the neutral one first, or the equality below proves nothing.
    """
    from PySide6.QtCore import QSize

    from finbreak.ui import icons

    def image(ic):
        return ic.pixmap(QSize(24, 24)).toImage()

    neutral = image(icons.icon("lock"))
    assert not neutral.isNull()
    assert image(icons.toolbar_icon("lock")) != neutral, "control: mapped is tinted"

    monkeypatch.delitem(icons._ICON_HUES, "lock")
    assert image(icons.toolbar_icon("lock")) == neutral, (
        "an unmapped glyph must render exactly as the neutral icon"
    )


def test_rules_toolbar_action_has_a_rendering_icon(qtbot, service):
    """The Rules action sits on the toolbar (text-under-icon), so it needs a
    glyph like its neighbours — it shipped text-only (no icon_name, no rules.svg),
    surfaced dogfooding v0.1.0. A non-null rendered pixmap proves the SVG loads."""
    from PySide6.QtCore import QSize

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)

    action = window.findChild(QAction, "action_rules")
    assert action is not None
    assert not action.icon().pixmap(QSize(24, 24)).isNull(), "Rules needs an icon"


def test_transactions_toolbar_action_has_a_rendering_icon(qtbot, service):
    """The Transactions action (FIBR-0012) sits on the toolbar, so it needs a glyph
    (ui/icons/transactions.svg). A non-null rendered pixmap proves the SVG loads."""
    from PySide6.QtCore import QSize

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)

    action = window.findChild(QAction, "action_transactions")
    assert action is not None
    assert not action.icon().pixmap(QSize(24, 24)).isNull(), (
        "Transactions needs an icon"
    )


def test_statements_toolbar_action_has_an_icon_and_sits_on_the_toolbar(qtbot, service):
    """Statements shipped text-only AND absent from the toolbar — it was reachable
    only from the (iconless) View menu, surfaced dogfooding. It needs a glyph
    (ui/icons/statements.svg) and a toolbar button like its neighbours (FIBR-0136)."""
    from PySide6.QtCore import QSize

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)

    action = window.findChild(QAction, "action_statements")
    assert action is not None
    assert not action.icon().pixmap(QSize(24, 24)).isNull(), "Statements needs an icon"
    assert action in window._toolbar.actions(), "Statements must be on the toolbar"


# --------------------------------------------------------------------------- #
# FIBR-0013 — Export report as PDF (menu + toolbar entry, save flow)
# --------------------------------------------------------------------------- #
def test_FIBR0013_export_action_on_menu_toolbar_and_vault_gated(qtbot, service):
    from PySide6.QtCore import QSize

    window = _unlocked_home_shell(qtbot, service)
    export = window._action_export
    assert export in window._menu_file.actions()
    assert export in window._toolbar.actions()
    assert export.shortcut().isEmpty()  # no accelerator to bypass a disabled action
    assert not export.icon().pixmap(QSize(24, 24)).isNull()  # export.svg renders
    window._action_lock.trigger()  # locking disables the vault-dependent chrome
    # The ACTION is what must go dead (FIBR-0216). File itself stays openable now,
    # because Quit lives in it and a greyed-out menu cannot be opened at all.
    assert not export.isEnabled()
    assert not window._toolbar.isEnabled()


def test_FIBR0216_quit_stays_reachable_while_locked(qtbot, service):
    """FIBR-0216 — the whole File menu was disabled on lock, and Quit lives in it. A
    greyed-out menu cannot be opened at all, so on the app's DEFAULT startup surface
    — the locked screen — there was no menu route to exit, and no Ctrl+Q either (a
    grep for setShortcut/QKeySequence across the app returned nothing).

    Quit needs no vault. It stays enabled, File stays openable, and Quit now carries
    the platform's standard Quit sequence as an application-wide shortcut."""
    window = _unlocked_home_shell(qtbot, service)
    window._action_lock.trigger()

    assert window._menu_file.isEnabled(), "File can still be opened while locked"
    assert window._action_quit.isEnabled(), "and Quit inside it is live"
    assert not window._action_quit.shortcut().isEmpty(), "Quit has an accelerator"
    assert (
        window._action_quit.shortcutContext() is Qt.ShortcutContext.ApplicationShortcut
    ), "it fires from the locked screen, which holds no focused workspace"
    # Everything that DOES need a vault is still dead.
    for action in (
        window._action_manual_entry,
        window._action_import,
        window._action_settings,
        window._action_export,
        window._action_lock,
    ):
        assert not action.isEnabled(), action.objectName()


@pytest.mark.parametrize("screen", ["first_run", "unlock"])
def test_FIBR0431_ctrl_q_quits_from_the_modal_start_screens(
    qtbot, service, monkeypatch, screen
):
    """FIBR-0431 — Ctrl+Q did nothing on the locked and first-run screens. Qt
    refuses an application shortcut while a modal dialog is active unless the
    shortcut's widget sits inside it, and the Quit action's only widget was its
    menu. The key must reach the window's close path (layout save, worker
    drain), as File > Quit does."""
    if screen == "unlock":
        service.first_run(bytearray(_PW), "ZAR")
        service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)
    window.show()
    dialog = window._dialog
    assert isinstance(dialog, FirstRunDialog if screen == "first_run" else UnlockDialog)
    qtbot.waitUntil(dialog.isVisible)
    with qtbot.waitActive(dialog):  # an application shortcut needs an active window
        dialog.activateWindow()
    drained = []
    real_drain = window._drain_update_workers

    def _counting_drain():
        drained.append(1)
        return real_drain()

    monkeypatch.setattr(window, "_drain_update_workers", _counting_drain)

    try:
        qtbot.keyClick(dialog, Qt.Key.Key_Q, Qt.KeyboardModifier.ControlModifier)
    finally:
        qtbot.mouseClick(window, Qt.MouseButton.LeftButton)  # release Ctrl

    assert drained == [1], "Ctrl+Q must run the window's close path"
    assert not window.isVisible(), "and the window closed"
    assert window._dialog is None, "with the modal dialog torn down first"


@pytest.mark.parametrize("screen", ["first_run", "unlock"])
def test_FIBR0498_quit_mid_derivation_keeps_the_dialog(
    qtbot, service, monkeypatch, screen
):
    """Quit (Ctrl+Q, File > Quit) while a start dialog derives its key must not
    delete the dialog and the running DeriveWorker it parents. It is a no-op,
    like the dialog's other dismissal routes (FIBR-0051 INV-2f)."""
    import finbreak.ui.first_run as first_run_module
    import finbreak.ui.unlock as unlock_module

    if screen == "unlock":
        service.first_run(bytearray(_PW), "ZAR")
        service.lock()
        monkeypatch.setattr(unlock_module, "DeriveWorker", _StubWorker)
    else:
        monkeypatch.setattr(first_run_module, "DeriveWorker", _StubWorker)
    window = MainWindow(service)
    qtbot.addWidget(window)
    window.show()
    dialog = window._dialog
    if isinstance(dialog, FirstRunDialog):
        dialog._password.setText(_PW.decode())
        dialog._confirm.setText(_PW.decode())
        dialog._submit.click()
    else:
        assert isinstance(dialog, UnlockDialog)
        dialog._password.setText(_PW.decode())
        dialog._unlock_button.click()
    worker = dialog._worker
    assert worker is not None, "precondition: a derivation is in flight"

    window._action_quit.trigger()
    _pump_deferred_delete()

    assert shiboken6.isValid(dialog), "the dialog survived Quit mid-derivation"
    assert window._dialog is dialog, "and still holds the dialog slot"
    assert window.isVisible(), "the window stays open until the derivation ends"
    worker.failed.emit(RuntimeError("boom"))  # end the stub's pending state


def test_FIBR0013_open_export_opens_a_prefilled_dialog(qtbot, service):
    window = _unlocked_home_shell(qtbot, service)
    window._action_export.trigger()
    dialog = window._dialog
    assert isinstance(dialog, ExportDialog)
    # Home defaults to All accounts (selected id None) ⇒ All-accounts ticked (D7).
    assert dialog._all_accounts_check.isChecked()


def test_FIBR0013_export_writes_a_pdf_via_the_shell(
    qtbot, service, tmp_path, monkeypatch
):
    import pikepdf

    window = _unlocked_home_shell(qtbot, service)
    out = tmp_path / "report.pdf"
    monkeypatch.setattr(
        main_window.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out), "PDF files (*.pdf)")),
    )
    window._action_export.trigger()
    dialog = window._dialog
    assert isinstance(dialog, ExportDialog)
    dialog.export_requested.emit()  # as if Export… were clicked
    with pikepdf.open(str(out)) as doc:  # a real, valid PDF landed at the path
        assert len(doc.pages) >= 1
    assert window._dialog is None  # success tears the dialog down


def test_FIBR0013_cancel_save_is_a_noop(qtbot, service, tmp_path, monkeypatch):
    window = _unlocked_home_shell(qtbot, service)
    monkeypatch.setattr(
        main_window.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: ("", "")),  # user cancelled the save dialog
    )
    window._action_export.trigger()
    dialog = window._dialog
    assert isinstance(dialog, ExportDialog)
    dialog.export_requested.emit()
    assert not list(tmp_path.glob("*.pdf"))  # no report written
    assert window._dialog is dialog  # the export dialog stays open (D9)


def test_FIBR0013_export_failure_shows_message_and_keeps_dialog(
    qtbot, service, tmp_path, monkeypatch
):
    from finbreak.services import pdf_export

    window = _unlocked_home_shell(qtbot, service)
    out = tmp_path / "report.pdf"
    monkeypatch.setattr(
        main_window.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out), "PDF files (*.pdf)")),
    )

    def _boom(self, options, path, today=None):
        raise OSError("disk full")

    monkeypatch.setattr(pdf_export.PdfExportService, "export", _boom)
    warnings: list[object] = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(a)),
    )
    window._action_export.trigger()
    dialog = window._dialog
    assert isinstance(dialog, ExportDialog)
    dialog.export_requested.emit()
    assert warnings  # a friendly message was shown (INV-12)
    assert not out.exists()  # no partial file
    assert window._dialog is dialog  # dialog stays open to retry


def test_FIBR0394_an_auto_lock_inside_the_save_picker_ends_the_export(
    qtbot, service, tmp_path, monkeypatch
):
    """The save picker runs a nested event loop, so the idle auto-lock can fire
    inside it. When the picker returns, the export must stop quietly — not run
    against the locked vault and tell the user to "choose another location" over
    the lock screen."""
    window = _unlocked_home_shell(qtbot, service)
    out = tmp_path / "report.pdf"

    def _locks_while_open(*a, **k):
        window._lock()  # the idle timer fires while the picker is up
        return str(out), "PDF files (*.pdf)"

    monkeypatch.setattr(
        main_window.QFileDialog, "getSaveFileName", staticmethod(_locks_while_open)
    )
    warnings: list[object] = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(a)),
    )
    window._action_export.trigger()
    assert isinstance(window._dialog, ExportDialog)
    window._dialog.export_requested.emit()

    assert warnings == [], "no save error over the lock screen"
    assert not out.exists()
    assert isinstance(window._dialog, UnlockDialog)


def test_FIBR0394_unlock_returns_to_the_tab_used_before_the_lock(qtbot, service):
    """The last-used tab is saved on every switch, but it was read only once,
    at launch: lock and unlock in one session and you landed on the launch-time
    tab instead of the one you were using."""
    window = _unlocked_home_shell(qtbot, service)
    assert window._workspace is not None
    window._workspace.setCurrentIndex(3)  # the user moves to another tab
    window._lock()
    assert service.unlock(bytearray(_PW))  # what the unlock dialog's worker does
    window._enter_unlocked()
    assert window._workspace is not None
    assert window._workspace.currentIndex() == 3


def test_about_text_shows_version(qtbot, service):
    """The About box states the running version so a user can tell which build
    they're on (surfaced dogfooding v0.1.0 — the About box showed no version)."""
    from finbreak import __version__

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)

    text = window._about_text()
    assert __version__ in text, f"About text {text!r} omits version {__version__}"
    assert "finbreak" in text


def test_FIBR0390_a_real_startup_failure_reaches_the_user(
    qapp, monkeypatch, app_run_isolation
):
    """Audit delivery C4. The test below hands the hook an exception by hand,
    so it cannot see whether ``run()`` installs it before the thing that fails.
    Here ``run()`` itself fails -- building the main window raises -- and the
    exception is handed to ``sys.excepthook`` exactly as the interpreter does
    when it leaves ``__main__`` uncaught. The dialog must name the fault."""
    from unittest.mock import MagicMock

    from PySide6.QtWidgets import QApplication

    from finbreak import app as app_mod

    def _broken(*a, **k):
        raise PermissionError("the vault dir is read-only")

    shown: list[str] = []
    chained: list[type] = []
    # The hook run() installs chains to this one, standing in for the console
    # traceback -- and for pytest-qt's capture, which would fail the test.
    monkeypatch.setattr(sys, "excepthook", lambda t, *_: chained.append(t))
    stub_service = MagicMock()
    monkeypatch.setattr(app_mod, "MainWindow", _broken)
    monkeypatch.setattr(app_mod, "AuthService", lambda *a, **k: stub_service)
    monkeypatch.setattr(app_mod, "install_log_file", lambda _d: None)
    monkeypatch.setattr(
        app_mod.single_instance, "another_instance_is_running", lambda _n: False
    )
    monkeypatch.setattr(
        app_mod.QMessageBox,
        "critical",
        staticmethod(lambda _p, _t, text, *a, **k: shown.append(text)),
    )

    with pytest.raises(PermissionError) as raised:
        app_mod.run([])
    app = QApplication.instance()
    assert app is not None
    app.aboutToQuit.disconnect(stub_service.on_about_to_quit)
    sys.excepthook(raised.type, raised.value, raised.tb)

    assert chained == [PermissionError], "the console traceback still runs"
    assert len(shown) == 1, f"dialogs shown: {shown}"
    assert "PermissionError: the vault dir is read-only" in shown[0]


def test_FIBR0327_an_unhandled_startup_error_is_shown_not_swallowed(qapp, monkeypatch):
    """FIBR-0327 — ``run()`` caught only ``VaultStateError``.

    A windowed build has no console — PyInstaller's ``--noconsole`` on Windows,
    and the AppImage launched from a menu — so the default hook wrote a traceback
    to a stderr nobody sees. Any other startup failure produced an app that does
    nothing at all when double-clicked, with nothing the user could report.

    Asserted on both halves: the dialog appears, carrying enough to report; and
    the previous hook still runs, so a console launch keeps its traceback.
    """
    from PySide6.QtWidgets import QMessageBox

    from finbreak.app import _install_excepthook

    shown: list[tuple[str, str]] = []
    chained: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "critical",
        staticmethod(lambda _parent, title, text, *a, **k: shown.append((title, text))),
    )

    previous = sys.excepthook
    sys.excepthook = lambda *args: chained.append("previous ran")
    try:
        _install_excepthook()
        sys.excepthook(RuntimeError, RuntimeError("the vault dir is read-only"), None)
    finally:
        sys.excepthook = previous

    assert chained == ["previous ran"], (
        "the installed hook must chain, so a run WITH a console keeps its traceback"
    )
    assert len(shown) == 1, (
        "FIBR-0327: an unhandled error must reach the user. Without this the "
        f"windowed build exits silently.\n  dialogs shown: {shown}"
    )
    title, text = shown[0]
    assert title == "finbreak"
    assert "RuntimeError" in text and "the vault dir is read-only" in text, (
        "the dialog must name the fault, or the user has nothing to report.\n"
        f"  actual: {text!r}"
    )
    # A batch import's stop re-raises here after showing its report, and the
    # app carries on (FIBR-0472), so the dialog must not say it cannot.
    assert "cannot continue" not in text, text


def test_FIBR0327_a_broken_dialog_does_not_replace_the_fault_it_reports(
    qapp, monkeypatch
):
    """The hook's own failure is swallowed deliberately: raising out of an
    exception handler would hide the original fault behind a second one."""
    from PySide6.QtWidgets import QMessageBox

    from finbreak.app import _install_excepthook

    def explode(*_args, **_kwargs):
        raise RuntimeError("no display")

    monkeypatch.setattr(QMessageBox, "critical", staticmethod(explode))

    previous = sys.excepthook
    seen: list[str] = []
    sys.excepthook = lambda *args: seen.append("previous ran")
    try:
        _install_excepthook()
        sys.excepthook(ValueError, ValueError("boom"), None)  # must not raise
    finally:
        sys.excepthook = previous

    assert seen == ["previous ran"]


def test_FIBR0327_run_installs_the_hook_before_anything_can_fail(
    qapp, monkeypatch, app_run_isolation
):
    """The hook is worth nothing if ``run()`` stops calling it, and a fix that
    goes inert looks exactly like a fix that works.

    Driven through the real ``run()``, short-circuited at the single-instance
    guard — which sits after the install, so returning there proves the install
    already happened.
    """
    from finbreak import app as app_mod
    from finbreak import single_instance

    monkeypatch.setattr(single_instance, "another_instance_is_running", lambda _n: True)
    previous = sys.excepthook
    try:
        assert app_mod.run([]) == 0, "a second launch stands down"
        assert sys.excepthook is not previous, (
            "FIBR-0327: run() must install the excepthook before anything that "
            "can fail, or a windowed build still exits silently"
        )
    finally:
        sys.excepthook = previous


def test_INV4c_autolock_empties_the_parallel_row_lists_too(qtbot, service):
    """FIBR-0322 — the model clear above takes the deferred delete out of the
    picture for the ITEM MODELS, and the `_table_state` tagging design obliges
    each tab to keep a parallel Python list beside them. `AccountsWidget`'s
    holds `Account` objects including the raw account number, and those lived
    on until `deleteLater` actually ran — the deferral the sibling leg exists
    to neutralise.

    Asserted over whatever tabs keep such a list rather than a hand-written
    four, so a tab added later cannot quietly reopen it. Same posture as the
    tab-reference leg below.
    """
    window = _unlocked_home_shell(qtbot, service)
    TransactionService(service.vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "ZZSECRETMEMO"
    )
    workspace = _workspace(window)
    assert window._transactions_tab is not None and window._accounts_tab is not None
    window._transactions_tab.refresh()
    window._accounts_tab.refresh()

    def parallel_lists(root):
        # `_master` as well as `_rows`: TransactionsView derives the visible
        # `_rows` from an unfiltered `_master`, so it holds every decrypted
        # transaction whether or not a filter is showing it. The finding named
        # only `_rows`; clearing that half alone leaves the larger one.
        found = {}
        for widget in [root, *root.findChildren(QWidget)]:
            for attr in ("_rows", "_master"):
                rows = getattr(widget, attr, None)
                if isinstance(rows, list):
                    name = widget.objectName() or type(widget).__name__
                    found[f"{name}.{attr}"] = rows
        return found

    filled = {name: rows for name, rows in parallel_lists(workspace).items() if rows}
    assert filled, (
        "precondition: at least one tab must hold a parallel row list before "
        "the lock, or this leg asserts nothing."
    )

    service._on_idle_timeout()  # no _pump_deferred_delete() — the whole point

    assert shiboken6.isValid(workspace), (
        "the widget is still alive — this is the deferred-delete window under test"
    )
    survived = {
        name: len(rows) for name, rows in parallel_lists(workspace).items() if rows
    }
    assert not survived, (
        "decrypted rows survived the lock in a tab's parallel Python list, "
        "where the item-model clear does not reach them.\n"
        f"  actual:   {survived}"
    )


def test_the_lock_time_wipe_reaches_the_widget_it_is_handed(qtbot, service):
    """FIBR-0322 — the sweep must clear the ROOT it is given, not only that
    root's children. Today `_live` is always the workspace container, which
    keeps no rows itself, so nothing else measures this; before the FIBR-0052
    reshape `_live` was a single HomeView, and a tab handed in directly is the
    shape this breadth is for.
    """
    window = _unlocked_home_shell(qtbot, service)
    tab = window._accounts_tab
    assert tab is not None
    tab.refresh()
    assert tab._rows, "precondition: the tab must hold rows before the wipe"

    main_window._clear_decrypted_rows(tab)

    assert tab._rows == [], (
        "the wipe skipped the widget it was handed and cleared only its "
        "children.\n"
        f"  actual:   {len(tab._rows)} rows still held"
    )


def test_FIBR0392_a_worker_thread_error_shows_its_dialog_on_the_gui_thread(
    qapp, qtbot, monkeypatch
):
    """Full audit 2026-09-27 (FIBR-0392, code lane 12): PySide6 routes an
    exception raised in a QThread's run() to sys.excepthook ON THAT THREAD
    (measured 2026-09-29), and the hook built its QMessageBox there -- a widget
    off the GUI thread, which Qt does not allow. The dialog is now posted to the
    application's thread."""
    import threading

    from PySide6.QtCore import QThread
    from PySide6.QtWidgets import QMessageBox

    from finbreak.app import _install_excepthook

    on_main: list[bool] = []
    monkeypatch.setattr(
        QMessageBox,
        "critical",
        staticmethod(
            lambda *a, **k: on_main.append(
                threading.current_thread() is threading.main_thread()
            )
        ),
    )

    class _Failing(QThread):
        def run(self) -> None:
            raise RuntimeError("a worker fault")

    previous = sys.excepthook
    sys.excepthook = lambda *args: None
    try:
        _install_excepthook()
        worker = _Failing()
        worker.start()
        assert worker.wait(5000)
        qtbot.waitUntil(lambda: bool(on_main), timeout=30_000)
    finally:
        sys.excepthook = previous
    assert on_main == [True], f"the dialog was built off the GUI thread: {on_main}"


@pytest.mark.parametrize("screen", ["first_run", "unlock"])
def test_FIBR0546_closing_the_window_mid_derivation_keeps_it_open(
    qtbot, service, monkeypatch, screen
):
    """Closing the main window while a start dialog derives its key must be
    refused, as Quit is: the close would end the app with the derived key
    still queued for a dialog that never wipes it, and with the running
    DeriveWorker still parented to that dialog (INV-3, FIBR-0051 INV-2f)."""
    import finbreak.ui.first_run as first_run_module
    import finbreak.ui.unlock as unlock_module

    if screen == "unlock":
        service.first_run(bytearray(_PW), "ZAR")
        service.lock()
        monkeypatch.setattr(unlock_module, "DeriveWorker", _StubWorker)
    else:
        monkeypatch.setattr(first_run_module, "DeriveWorker", _StubWorker)
    window = MainWindow(service)
    qtbot.addWidget(window)
    window.show()
    dialog = window._dialog
    if isinstance(dialog, FirstRunDialog):
        dialog._password.setText(_PW.decode())
        dialog._confirm.setText(_PW.decode())
        dialog._submit.click()
    else:
        assert isinstance(dialog, UnlockDialog)
        dialog._password.setText(_PW.decode())
        dialog._unlock_button.click()
    worker = dialog._worker
    assert worker is not None, "precondition: a derivation is in flight"

    assert window.close() is False, "the window closed mid-derivation"
    assert window.isVisible(), "and stays on screen"
    assert window._dialog is dialog, "with the dialog still in its slot"
    worker.failed.emit(RuntimeError("boom"))  # end the stub's pending state
