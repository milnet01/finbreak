"""MainWindow — the QMainWindow app shell + its state machine (FIBR-0051 D1/D2,
reshaped into a tabbed workspace by FIBR-0052 D1).

The top-level window: a menubar (File · View · Window · Help · Donate), an icon
toolbar, a central ``QStackedWidget`` content area, and a status bar. First-run
and unlock are non-blocking application-modal dialogs shown *over* the window;
manual entry is a modal dialog. When unlocked, the content slot holds a single
**workspace** ``QTabWidget`` (Home · Transactions · Statements · Accounts ·
Categories · Rules · Transfers · Recurring · Forecast as persistent tabs), built
once per session and **destroyed on lock** so no decrypted rows survive (INV-3).
An import temporarily replaces the workspace with the wizard (also destroyed on
lock), rebuilding the workspace on ``done``. Window size/position/state + the
last-active tab are persisted to a plain INI **outside** the vault
(``paths.window_settings_path``, INV-5), restored before unlock. On
Wayland the compositor owns placement, so only the size is restored (via a
resize the compositor honours) and Center window is driven through KWin's D-Bus
API on KDE (disabled on other Wayland compositors, which expose no placement
API); everything works fully on X11 / Windows / macOS (FIBR-0060). A ``Window``
menu (Center / Reset) needs no vault and stays enabled while locked.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pikepdf
import shiboken6
from PySide6.QtCharts import QChartView
from PySide6.QtCore import (
    QByteArray,
    QCoreApplication,
    QDeadlineTimer,
    QEvent,
    QObject,
    QSettings,
    QSize,
    QStringListModel,
    Qt,
    QThread,
    QTimer,
    QUrl,
)
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QGuiApplication,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenuBar,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QStatusBar,
    QTableWidget,
    QTabWidget,
    QTextEdit,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)
from sqlcipher3.dbapi2 import DatabaseError

from finbreak import __version__, paths
from finbreak.crypto import fsync_dir
from finbreak.datetime_format import set_app_timezone
from finbreak.datetime_format import today as app_today
from finbreak.errors import (
    BackupDamagedError,
    BackupDestinationError,
    BackupError,
    BackupMemoryError,
    BackupStorageError,
    BackupWriteError,
    InterruptedRestoreError,
    UpdateDownloadError,
    UpdateError,
    UpdateVerificationError,
    VaultLockedError,
    VaultStateError,
)
from finbreak.models import NegativeStyle
from finbreak.services.accounts import AccountService
from finbreak.services.alerts import AlertService
from finbreak.services.auth import (
    DATETIME_SYSTEM,
    AmountPrefs,
    AuthService,
    DateTimePrefs,
)
from finbreak.services.backup import BackupService
from finbreak.services.categorization import CategorizationService
from finbreak.services.month_summary import MonthSummaryService
from finbreak.services.password_hint import HintPolicyError
from finbreak.services.pdf_export import PdfExportService, period_filename_slug
from finbreak.services.recovery_code import generate_code
from finbreak.services.recurring import RecurringService
from finbreak.services.reporting import ReportingService
from finbreak.services.transactions import (
    TransactionService,
    read_minor_unit_exponent,
)
from finbreak.services.update import UpdateInfo, UpdateService
from finbreak.services.update_installer import Installer, detect_installer
from finbreak.ui._clipboard import ClipboardAutoClear
from finbreak.ui._password_hint import (
    clear_hint,
    read_hint,
    validate_hint_with_recovery,
    write_hint,
)
from finbreak.ui._table_state import reset_columns
from finbreak.ui._unlock_throttle import (
    CHECK_FAULTS,
    UnlockThrottle,
    check_fault_message,
    refused_message,
)
from finbreak.ui._update_worker import DownloadWorker, UpdateCheckWorker
from finbreak.ui._worker import detach
from finbreak.ui.accounts import AccountsWidget
from finbreak.ui.alerts_dialog import AlertsDialog
from finbreak.ui.backup_export import BackupExportDialog
from finbreak.ui.backup_restore import BackupRestoreDialog
from finbreak.ui.backup_verify import BackupVerifyDialog
from finbreak.ui.categories import CategoriesWidget
from finbreak.ui.export_dialog import ExportDialog
from finbreak.ui.first_run import FirstRunDialog
from finbreak.ui.forecast import ForecastWidget
from finbreak.ui.home import HomeView
from finbreak.ui.icons import toolbar_icon
from finbreak.ui.import_wizard import ImportWizardWidget
from finbreak.ui.language import (
    LanguageController,
    load_language_pref,
    save_language_pref,
)
from finbreak.ui.manual_entry import ManualEntryDialog
from finbreak.ui.recovery_key import (
    NewMasterPasswordDialog,
    build_add_or_replace_offer,
    build_recovery_offer,
    remove_recovery_key,
)
from finbreak.ui.recurring import RecurringWidget
from finbreak.ui.rules import RulesWidget
from finbreak.ui.set_hint import SetHintDialog
from finbreak.ui.settings import SettingsDialog
from finbreak.ui.start_over import StartOverDialog
from finbreak.ui.statements import StatementsWidget
from finbreak.ui.theme import ThemeController, polish_item_views
from finbreak.ui.transactions import TransactionsView
from finbreak.ui.transfers import TransfersWidget
from finbreak.ui.unlock import UnlockDialog
from finbreak.ui.update_dialog import UpdateDialog
from finbreak.ui.user_text import user_text
from finbreak.vault import (
    JOURNAL_SUFFIXES,
    old_copy_sets,
    restore_assembly_dirs,
    set_aside,
)

# The three .github/FUNDING.yml donate URLs (D6/INV-8). Kept in sync with that
# file by hand — the INV-8a test reads FUNDING.yml and fails on any drift.
DONATE_GITHUB = "https://github.com/sponsors/milnet01"
DONATE_PATREON = "https://www.patreon.com/AntsProjectsHub"
DONATE_PAYBRU = "https://paybru.co.za/tip/ants-projects-hub"

# Report an Issue opens the public repo's new-issue form in the OS browser
# (FIBR-0156). Like Donate, this is a user-initiated egress via _open_url, not an
# app network call (security-model INV-8) — no vault data leaves the machine.
REPORT_ISSUE_URL = "https://github.com/milnet01/finbreak/issues/new"

log = logging.getLogger(__name__)

_STATUS_TIMEOUT_MS = 4000
# How long a quit waits for an in-flight update worker before detaching it. Short
# enough that closing the window still feels immediate; a worker that outlasts it
# is unparented rather than destroyed, so it cannot abort the process (FIBR-0204).
_WORKER_DRAIN_MS = 1500


# The workspace tab order (FIBR-0052 INV-1; Transactions inserted 2nd by FIBR-0012).
# Fixed; the navigation actions and the import-done landing key on these indices.
_TAB_HOME = 0
_TAB_TRANSACTIONS = 1
_TAB_STATEMENTS = 2
_TAB_ACCOUNTS = 3
_TAB_CATEGORIES = 4
_TAB_RULES = 5
_TAB_TRANSFERS = 6
_TAB_RECURRING = 7
_TAB_FORECAST = 8

# User-input event types that count as activity for the idle-lock reset (FIBR-0114).
_ACTIVITY_EVENTS = frozenset(
    {
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseMove,
        QEvent.Type.KeyPress,
        QEvent.Type.Wheel,
    }
)

# The fallback window size when no geometry is saved, and the size Reset restores
# to (INV-6/INV-6b) — the one numeric window default this shell pins.
_DEFAULT_WINDOW_SIZE = QSize(1000, 700)

# QSettings keys in the window INI (INV-5).
_KEY_GEOMETRY = "geometry"
_KEY_STATE = "window_state"
_KEY_SIZE = "window_size"  # size alone, for the Wayland resize-only path (FIBR-0060)
_KEY_LAST_TAB = "last_tab"
# What start-up recovery did, until a vault is opened (FIBR-0580).
_KEY_RECOVERY = "recovery_notice"
_PUT_BACK = "put_back"
_FINISHED = "finished"


def _is_wayland() -> bool:
    """True when running under a Wayland compositor (FIBR-0060). Wayland owns
    window placement: an app cannot set or restore its own POSITION — ``move()``
    and ``restoreGeometry``'s position are no-ops — and a size restored via
    ``restoreGeometry`` before the first map is unreliable. So on Wayland we
    restore only the size (via ``resize()``, which the compositor honours) and
    centre via the compositor's own API. A module function so tests can
    monkeypatch it to exercise both platform branches."""
    return QGuiApplication.platformName().startswith("wayland")


def _restore_blob(restore: Callable[[QByteArray], bool], value: object) -> bool:
    """Hand one persisted ``QByteArray`` to its ``restoreGeometry``/``restoreState``
    and report whether it was actually applied (FIBR-0210).

    A value read back from the INI is only a byte blob when the INI is intact. A
    damaged file yields ``None`` (key gone), ``''``/a plain string (value truncated
    or hand-edited), which raises TypeError inside Qt — from ``__init__``, where an
    exception makes the app unlaunchable. A well-formed blob Qt cannot decode
    (a version it does not know) returns False instead, and is equally not a restore.
    Both answer False here so the caller can fall back to the default."""
    if not isinstance(value, (QByteArray, bytes, bytearray)):
        return False
    return bool(restore(QByteArray(value)))


def _clear_decrypted_rows(widget: QWidget) -> None:
    """Empty every table/tree under ``widget`` before it is handed to
    ``deleteLater`` (FIBR-0216).

    ``deleteLater`` posts a ``DeferredDelete`` event, and Qt holds those until the
    event loop returns to the level the object was created at — so an auto-lock that
    fires while a NESTED modal loop is running (Help→About, a QFileDialog) defers the
    workspace's destruction until the user dismisses that box. The widget is already
    removed from the stack and invisible, but every decrypted row is still sitting in
    its item models, for exactly as long as the machine is unattended: the case
    auto-lock exists for.

    Clearing the models makes the wipe happen at lock time rather than at destruction
    time, so the deferral no longer decides how long the data lives.

    The item models are only half of it. ``_table_state``'s tagging design obliges
    each tab to keep a PARALLEL Python list beside its table, and
    ``AccountsWidget``'s holds ``Account`` objects including the raw account number
    — so clearing the models alone left those alive for exactly as long
    (FIBR-0322). A tab that keeps one offers ``clear_rows``; asked for by duck
    type, so this stays out of the tabs' imports and a tab added later is covered
    by writing the method rather than by editing a list here.

    Tables were not the only place decrypted values sat: account names in combo
    boxes, figures in labels, category and account names in chart slices
    (FIBR-0367 audit row 30), and recorded bank names in a text box's
    suggestion list (FIBR-0283). Every such widget is emptied too. The widget is
    about to be deleted, so its signals are blocked first: nothing reacts to
    the emptying by reading a vault that is already locked."""
    children = widget.findChildren(QWidget)
    for child in (widget, *children):
        child.blockSignals(True)
    for child in children:
        if isinstance(child, QTableWidget):
            child.setRowCount(0)
        elif isinstance(
            child,
            (QTreeWidget, QComboBox, QLabel, QLineEdit, QPlainTextEdit, QTextEdit),
        ):
            child.clear()
            # A suggestion list (the Bank box's, FIBR-0283) lives in the
            # completer's model, which is not a widget and so is not reached
            # above.
            completer = child.completer() if isinstance(child, QLineEdit) else None
            model = completer.model() if completer is not None else None
            if isinstance(model, QStringListModel):
                model.setStringList([])
        elif isinstance(child, QChartView):
            chart = child.chart()
            chart.removeAllSeries()
            for axis in chart.axes():
                chart.removeAxis(axis)
            chart.setTitle("")
    for child in (widget, *children):
        clear_rows = getattr(child, "clear_rows", None)
        if callable(clear_rows):
            clear_rows()


def _in_flatpak() -> bool:
    """True when running inside a Flatpak sandbox. Flatpak drops a
    ``/.flatpak-info`` marker into every sandbox, so its presence is the canonical
    probe — a sibling monkeypatchable seam to ``_is_wayland`` (FIBR-0159 INV-8).
    The sandbox's session-bus proxy auto-allows only ``org.freedesktop.portal.*``;
    the KWin window-centering call (``org.kde.KWin``, FIBR-0060) is not reachable,
    and finbreak's finance-app sandbox deliberately does not widen the D-Bus
    surface to reach it (FIBR-0159 § 3.5 / INV-2)."""
    return os.path.exists("/.flatpak-info")


def _kde_wayland() -> bool:
    """True on a KDE Plasma Wayland session — the one Wayland compositor finbreak
    can centre a window on, via KWin's scripting D-Bus API (FIBR-0060). Other
    Wayland compositors expose no app-usable placement API, so Center window is
    disabled there rather than silently doing nothing. Under Flatpak the
    ``org.kde.KWin`` name is outside the sandbox's portal-only bus proxy
    (FIBR-0159 § 3.5), so this returns False there too — the single chokepoint that
    both ``_center_supported()`` (the menu gate) and ``_center_window()`` (the
    Reset-Layout path) consult, disabling the unreachable call at one seam."""
    if _in_flatpak():
        return False
    return _is_wayland() and "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()


def _center_supported() -> bool:
    """Whether Center window can actually place the window: always on X11 /
    Windows / macOS (``move()`` works), and on KDE Wayland (via KWin)."""
    return (not _is_wayland()) or _kde_wayland()


# A KWin script that centres *our* window — matched by PID — in its work area.
# The one way to position a window on Wayland, where the compositor owns placement
# (FIBR-0060; technique from the SystemManager project). Verified on Plasma 6; the
# windowList/clientList branch also handles Plasma 5's enumeration. Best-effort, so
# an API mismatch on an older KWin simply leaves the window where it is.
_KWIN_CENTER_JS = """\
var wins = workspace.windowList ? workspace.windowList() : workspace.clientList();
for (var i = 0; i < wins.length; i++) {
    var c = wins[i];
    if (c.pid === __PID__) {
        var area = workspace.clientArea(workspace.PlacementArea, c);
        c.frameGeometry = {
            x: area.x + Math.round((area.width - c.frameGeometry.width) / 2),
            y: area.y + Math.round((area.height - c.frameGeometry.height) / 2),
            width: c.frameGeometry.width,
            height: c.frameGeometry.height
        };
        break;
    }
}
"""


def broken_vault_text(exc: VaultStateError) -> str:
    """What to tell the user when the vault files on disk do not make a vault
    and finbreak must close; shared by ``app.run`` and the window's restore."""
    if not isinstance(exc, InterruptedRestoreError):
        return QCoreApplication.translate(
            "App",
            "finbreak found only part of a vault:\n{error}\n\n"
            "Do not delete anything: the files may still hold your data. Start "
            "finbreak again. If this message comes back, copy finbreak's data "
            "folder somewhere safe before you remove any of its files.",
        ).format(error=exc)
    return QCoreApplication.translate(
        "App",
        "finbreak was interrupted while restoring a backup, and could not "
        "put your previous data back.\n\n"
        "Your previous data is safe. It is kept in this folder:\n{folder}\n\n"
        "Leave every file in that folder alone: do not delete, move or rename "
        "any of them. If the folder is read-only or the disk is full, fix that "
        "and start finbreak again: it will finish putting your data back by "
        "itself.",
    ).format(folder=exc.directory)


class MainWindow(QMainWindow):
    def __init__(
        self,
        service: AuthService,
        parent: QWidget | None = None,
        *,
        update_service: UpdateService | None = None,
        installer: Installer | None = None,
        theme_controller: ThemeController | None = None,
        language_controller: LanguageController | None = None,
    ):
        super().__init__(parent)
        self._service = service
        # The live language switch (FIBR-0017). Optional like the theme: with
        # None, Settings shows no picker and nothing is ever rebuilt.
        self._language = language_controller
        # Every action _make_action built, deleted when a switch rebuilds them.
        self._chrome_actions: list[QAction] = []
        # The app-wide theme controller (FIBR-0127 D10). Optional: with None the
        # shell shows no theme picker, wires no re-tint, and skips polish_item_views,
        # so every existing MainWindow(service) construction is untouched.
        self._theme = theme_controller
        # name -> icon-bearing action, populated by _make_action, iterated by
        # _retint_toolbar_icons on a theme change (INV-10). Initialised BEFORE
        # _build_chrome (which populates it).
        self._icon_actions: dict[str, QAction] = {}
        # The opt-in updater (FIBR-0054). Resolve the installer ONCE and hand the
        # same instance to the service + use it for apply (D6/Deliverable 9). Tests
        # inject a fake service + installer; production builds the real pair.
        if update_service is None:
            installer = detect_installer()
            update_service = UpdateService(paths.window_settings_path(), installer)
        self._installer = installer
        self._update_service = update_service
        self._pending_update: UpdateInfo | None = None  # a found offer, held (D15)
        # First-run's freshly generated recovery code, held for the § 4.5 step 8
        # display in _enter_unlocked. Session state only, cleared on show.
        self._pending_recovery_code: str | None = None
        # First-run's warning that the display prefs were not written, held for
        # _enter_unlocked like the code above and consumed on show.
        self._pending_prefs_warning: str | None = None
        # D5's offer, owed once after a recovery unlock. Consumed on read like
        # the pending code above, so it cannot fire on a later ordinary unlock.
        self._regeneration_offer_owed: bool = False
        self._offered_update: UpdateInfo | None = None  # the one currently prompted
        self._unlocked = False  # gates the pending offer (D15)
        self._manual_check_worker: UpdateCheckWorker | None = None  # Help→Check
        # Whether that check was started unlocked: a lock AFTER the click silences
        # its answer, a check started on the locked screen still answers (FIBR-0394).
        self._manual_check_started_unlocked = True
        self._download_worker: DownloadWorker | None = None
        self._closing = False  # set by closeEvent: no update result may act (FIBR-0574)
        self._dialog: QDialog | None = None  # the current modal dialog, if any
        self._live: QWidget | None = None  # the current content widget, if any
        self._workspace: QTabWidget | None = None  # the tabbed workspace, when live
        self._home_tab: HomeView | None = None
        self._transactions_tab: TransactionsView | None = None
        self._statements_tab: StatementsWidget | None = None
        self._accounts_tab: AccountsWidget | None = None
        self._categories_tab: CategoriesWidget | None = None
        self._rules_tab: RulesWidget | None = None
        self._transfers_tab: TransfersWidget | None = None
        self._recurring_tab: RecurringWidget | None = None
        self._forecast_tab: ForecastWidget | None = None
        # The transactions list's copy guard, owned by the SHELL rather than by the
        # tab it serves (FIBR-0316; the FIBR-0310 R1 rule at its third site). Its
        # clear timer must outlive the workspace, because `_clear_live` destroys
        # the whole workspace on every lock and rebuild — and a copy made inside
        # the clear window is exactly what a lock must not strand on the
        # clipboard. Built once, here, so a rebuild reuses it instead of leaving
        # a guard and a timer behind per unlock (FIBR-0313 L9).
        self._txn_clipboard = ClipboardAutoClear(
            QGuiApplication.clipboard(),
            seconds_provider=self._service.clipboard_clear_seconds,
            parent=self,
        )
        # The display prefs, read once post-unlock (the vault is locked here) and
        # passed to the display tabs (FIBR-0083 D7). All-"system" until then.
        self._prefs = DateTimePrefs(DATETIME_SYSTEM, DATETIME_SYSTEM, DATETIME_SYSTEM)
        # The app clock follows the pinned zone (FIBR-0327). Set wherever
        # `self._prefs` is assigned — here (no vault open yet, so the system
        # zone), on unlock, and again when Settings saves.
        set_app_timezone(self._prefs.timezone)
        # The amount-display prefs, likewise read once post-unlock (FIBR-0105).
        # The friendly default (minus + colour on) applies until then.
        self._amount_prefs = AmountPrefs(NegativeStyle.MINUS, True)
        self.setWindowTitle(self.tr("finbreak"))

        # Recover from a restore interrupted mid-install BEFORE routing: a crash
        # between the two install renames leaves a mixed live pair while the
        # original sits in *.old copies — recover it so the app never dead-ends on
        # the mixed-state error (FIBR-0014 D4/INV-5).
        # What it did, for the unlock screen to say: the password that opens the
        # vault may not be the one the user expects (FIBR-0580).
        # Kept in the INI too: a user whose password is refused may well restart.
        self._recovery = str(self._settings().value(_KEY_RECOVERY) or "")
        self._reconcile_interrupted_restore()

        # Read routing FIRST — a mixed vault/sidecar pair raises VaultStateError
        # here and propagates to run()'s guard; the window is never shown (INV-2c).
        state = service.state()

        self._build_chrome()
        # Re-tint the toolbar glyphs on every theme change (delivers FIBR-0116's live
        # re-tint, INV-10). Connected AFTER _build_chrome so _icon_actions is
        # populated; only when a controller is present (D10).
        if self._theme is not None:
            self._theme.themeChanged.connect(self._retint_toolbar_icons)
            self._theme.themeChanged.connect(self._redraw_charts)
        if self._language is not None:
            self._language.languageChanged.connect(self._on_language_changed)
        self._build_content()
        self._build_status_bar()

        # Geometry loads BEFORE any unlock — it must apply to the first-shown,
        # still-locked window (INV-5). The last-tab index is applied later, when
        # the workspace is built (it is meaningless while locked).
        self._initial_tab = self._restore_geometry()

        # An idle auto-lock wipes the key + closes the vault; route back to the
        # locked shell so the next action can't hit a closed connection (INV-4).
        service.on_auto_lock = self._lock

        # Treat user input anywhere in the app as activity that resets the idle-lock
        # countdown, so the timeout is measured from the last interaction rather than
        # from unlock (FIBR-0114). notify_activity() no-ops while locked.
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        if state == "first_run":
            self._show_first_run()
        else:
            self._show_unlock()

        # Arm the opt-in update check once the event loop is up (the window is
        # shown, still locked). Gated inside on support + the opt-in flag (D7).
        QTimer.singleShot(0, self, self._maybe_check_for_update)

    # --- chrome ------------------------------------------------------------- #
    def _build_chrome(self) -> None:
        self._action_home = self._make_action(
            "action_home", self.tr("Home"), "home", self._show_home
        )
        self._action_transactions = self._make_action(
            "action_transactions",
            self.tr("Transactions"),
            "transactions",
            self._open_transactions,
        )
        self._action_statements = self._make_action(
            "action_statements",
            self.tr("Statements"),
            "statements",
            self._open_statements,
        )
        self._action_manual_entry = self._make_action(
            "action_manual_entry",
            self.tr("Manual entry"),
            "manual_entry",
            self._open_manual_entry,
        )
        self._action_import = self._make_action(
            "action_import", self.tr("Import statement"), "import", self._open_import
        )
        self._action_settings = self._make_action(
            "action_settings", self.tr("Settings…"), None, self._open_settings
        )
        self._action_export = self._make_action(
            "action_export",
            self.tr("Export report as PDF…"),
            "export",
            self._open_export,
        )
        self._action_accounts = self._make_action(
            "action_accounts", self.tr("Accounts"), "accounts", self._open_accounts
        )
        self._action_categories = self._make_action(
            "action_categories",
            self.tr("Categories"),
            "categories",
            self._open_categories,
        )
        self._action_rules = self._make_action(
            "action_rules", self.tr("Rules"), "rules", self._open_rules
        )
        self._action_transfers = self._make_action(
            "action_transfers", self.tr("Transfers"), "transfers", self._open_transfers
        )
        self._action_recurring = self._make_action(
            "action_recurring", self.tr("Recurring"), "recurring", self._open_recurring
        )
        self._action_forecast = self._make_action(
            "action_forecast", self.tr("Forecast"), "forecast", self._open_forecast
        )
        self._action_lock = self._make_action(
            "action_lock", self.tr("Lock"), "lock", self._lock
        )
        # self.close(), NOT QApplication.quit(). quit() exits the event loop
        # without delivering a QCloseEvent, so neither the FIBR-0204 worker drain
        # nor the FIBR-0052 D7 geometry save in closeEvent ran — on the app's own
        # Quit command and its only keyboard shortcut. close() is Qt's idiom for
        # a File->Exit item; quitOnLastWindowClosed (default true) still exits.
        self._action_quit = self._make_action(
            "action_quit", self.tr("Quit"), None, self._quit
        )
        # The app's first keyboard shortcut (FIBR-0216): Ctrl+Q, so exiting never
        # depends on finding a menu. `ApplicationShortcut` so it works when the
        # window holds no focused workspace. That is not enough on the locked and
        # first-run screens: they are modal dialogs, and Qt refuses an application
        # shortcut whose widget sits outside the active modal, so each of those
        # dialogs carries this action too (FIBR-0431).
        #
        # Spelled out rather than taken from StandardKey.Quit, which resolves
        # through the platform's binding scheme and only gives Ctrl+Q under the
        # KDE and Gnome schemes — the fallback scheme gives the `Exit` hardware
        # key (FIBR-0337 H2/L8). The portable spelling maps Ctrl to Command on
        # macOS, which is that platform's standard.
        self._action_quit.setShortcut(QKeySequence("Ctrl+Q"))
        self._action_quit.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._action_center_window = self._make_action(
            "action_center_window", self.tr("Center window"), None, self._center_window
        )
        if not _center_supported():
            # A Wayland compositor with no app-usable placement API (i.e. not KDE):
            # grey the action out with an explaining tooltip rather than offer a
            # button that silently does nothing (FIBR-0060).
            self._action_center_window.setEnabled(False)
            self._action_center_window.setToolTip(
                self.tr("Your desktop positions windows automatically here.")
            )
        self._action_reset_layout = self._make_action(
            "action_reset_layout", self.tr("Reset layout"), None, self._reset_layout
        )
        self._action_check_updates = self._make_action(
            "action_check_updates",
            self.tr("Check for updates…"),
            None,
            self._check_for_updates_now,
        )
        self._action_about = self._make_action(
            "action_about", self.tr("About finbreak"), None, self._show_about
        )
        self._action_donate_github = self._make_action(
            "action_donate_github",
            self.tr("GitHub Sponsors"),
            None,
            lambda: self._open_url(DONATE_GITHUB),
        )
        self._action_donate_patreon = self._make_action(
            "action_donate_patreon",
            self.tr("Patreon"),
            None,
            lambda: self._open_url(DONATE_PATREON),
        )
        self._action_donate_paybru = self._make_action(
            "action_donate_paybru",
            self.tr("PayBru"),
            None,
            lambda: self._open_url(DONATE_PAYBRU),
        )
        self._action_report_issue = self._make_action(
            "action_report_issue",
            self.tr("Report an Issue"),
            None,
            lambda: self._open_url(REPORT_ISSUE_URL),
        )

        menu = self.menuBar()
        self._menu_file = menu.addMenu(self.tr("File"))
        self._menu_file.addAction(self._action_manual_entry)
        self._menu_file.addAction(self._action_import)
        self._menu_file.addAction(self._action_settings)
        self._menu_file.addAction(self._action_export)  # FIBR-0013, after Settings…
        self._menu_file.addSeparator()
        self._menu_file.addAction(self._action_lock)
        self._menu_file.addAction(self._action_quit)

        self._menu_view = menu.addMenu(self.tr("View"))
        self._menu_view.addAction(self._action_home)
        self._menu_view.addAction(self._action_transactions)
        self._menu_view.addAction(self._action_statements)
        self._menu_view.addAction(self._action_accounts)
        self._menu_view.addAction(self._action_categories)
        self._menu_view.addAction(self._action_rules)
        self._menu_view.addAction(self._action_transfers)
        self._menu_view.addAction(self._action_recurring)
        self._menu_view.addAction(self._action_forecast)

        # Window: geometry actions that need no vault, so they stay enabled while
        # locked (INV-6/INV-6c) — never touched by _set_vault_chrome_enabled.
        self._menu_window = menu.addMenu(self.tr("Window"))
        # Show the disabled-Center tooltip on Wayland (FIBR-0060).
        self._menu_window.setToolTipsVisible(True)
        self._menu_window.addAction(self._action_center_window)
        self._menu_window.addAction(self._action_reset_layout)

        menu_help = menu.addMenu(self.tr("Help"))
        menu_help.addAction(self._action_check_updates)
        menu_help.addSeparator()
        menu_help.addAction(self._action_about)

        menu_donate = menu.addMenu(self.tr("Donate"))
        menu_donate.addAction(self._action_donate_github)
        menu_donate.addAction(self._action_donate_patreon)
        menu_donate.addAction(self._action_donate_paybru)

        # A single top-level clickable item to the right of Donate (FIBR-0156) —
        # one click opens the issue form, no submenu.
        menu.addAction(self._action_report_issue)

        # An action on both the menu and the toolbar is a SINGLE QAction instance
        # added to both (one objectName, no duplicate key). Home leads the toolbar.
        self._toolbar = self.addToolBar(self.tr("Main"))
        # objectName is required by saveState/restoreState (INV-5) — without it Qt
        # warns and cannot restore the toolbar's position.
        self._toolbar.setObjectName("main_toolbar")
        self._toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        for action in (
            self._action_home,
            self._action_transactions,
            self._action_statements,  # FIBR-0136 — matches the workspace tab order
            self._action_manual_entry,
            self._action_import,
            self._action_accounts,
            self._action_categories,
            self._action_rules,
            self._action_transfers,
            self._action_recurring,
            self._action_forecast,  # FIBR-0171 — after Recurring (tab order)
            self._action_export,  # FIBR-0013, before Lock (Lock stays last)
            self._action_lock,
        ):
            self._toolbar.addAction(action)

    def _make_action(
        self,
        object_name: str,
        text: str,
        icon_name: str | None,
        handler: Callable[[], object],
    ) -> QAction:
        action = QAction(text, self)
        action.setObjectName(object_name)
        self._chrome_actions.append(action)
        if icon_name is not None:
            # Coloured, hover-brightening, theme-aware glyph on the toolbar + menus
            # (FIBR-0116): muted at rest, vibrant under the cursor.
            action.setIcon(toolbar_icon(icon_name))
            # Record it so a theme change can re-tint the glyph (INV-10). Only
            # icon-bearing actions — action_settings etc. (icon_name None) are skipped.
            self._icon_actions[icon_name] = action
        # triggered emits a `checked` bool; drop it — every handler is zero-arg.
        action.triggered.connect(lambda *_, h=handler: h())
        return action

    def _retint_toolbar_icons(self) -> None:
        """Re-render each icon-bearing action's glyph for the now-current theme
        (INV-10). ``toolbar_icon`` re-reads the live palette's light/dark, so the
        glyphs never show stale-theme tones after a live theme switch."""
        for name, action in self._icon_actions.items():
            action.setIcon(toolbar_icon(name))

    def _redraw_charts(self) -> None:
        """Redraw the charts on show, which take their label colour from the
        palette as they are drawn (FIBR-0573). A hidden tab redraws when shown."""
        if self._workspace is None or not shiboken6.isValid(self._workspace):
            return
        index = self._workspace.currentIndex()
        if index not in (_TAB_HOME, _TAB_FORECAST):
            return
        try:
            self._refresh_tab(index)
        except VaultLockedError:
            return  # an auto-lock got in first; unlock rebuilds the workspace

    # --- content + status --------------------------------------------------- #
    def _build_content(self) -> None:
        self._content = QStackedWidget()
        self._build_placeholders()
        self.setCentralWidget(self._content)

    def _build_placeholders(self) -> None:
        self._placeholder_welcome = self._make_placeholder(
            "placeholder_welcome",
            self.tr("Welcome to finbreak — creating your vault…"),
            unlock_button=False,
        )
        self._placeholder_locked = self._make_placeholder(
            "placeholder_locked", self.tr("finbreak is locked."), unlock_button=True
        )
        self._content.addWidget(self._placeholder_welcome)
        self._content.addWidget(self._placeholder_locked)

    def _make_placeholder(
        self, object_name: str, text: str, *, unlock_button: bool
    ) -> QWidget:
        page = QWidget()
        page.setObjectName(object_name)
        layout = QVBoxLayout(page)
        layout.addStretch()
        layout.addWidget(QLabel(text))
        if unlock_button:
            button = QPushButton(self.tr("Unlock"))
            button.setObjectName("button_unlock")
            button.clicked.connect(lambda *_: self._show_unlock())
            layout.addWidget(button)
        layout.addStretch()
        return page

    def _build_status_bar(self) -> None:
        self._count = QLabel()
        self._count.setObjectName("status_txn_count")
        self._count.setVisible(False)  # transaction metadata — hidden until unlocked
        self.statusBar().addPermanentWidget(self._count)
        # A transient showMessage(text, timeout) clears to EMPTY when it expires,
        # not back to a resting message — so restore "Ready" whenever the message
        # area empties (INV-7 "auto-clearing back to a resting Ready").
        self.statusBar().messageChanged.connect(self._on_status_message_changed)
        self.statusBar().showMessage(self.tr("Ready"))

    def _on_status_message_changed(self, text: str) -> None:
        if not text:  # a transient message just expired — settle back to Ready
            self.statusBar().showMessage(self.tr("Ready"))

    def _status(self, text: str) -> None:
        # Callers pass an already-tr()-wrapped literal; do NOT re-wrap here —
        # self.tr(variable) can't be extracted by lupdate (D8/INV-10).
        self.statusBar().showMessage(text, _STATUS_TIMEOUT_MS)

    # --- state machine ------------------------------------------------------ #
    def _show_first_run(self) -> None:
        self._content.setCurrentWidget(self._placeholder_welcome)
        self._set_vault_chrome_enabled(False)
        dialog = FirstRunDialog(self._service, self)
        dialog.recovery_code_ready.connect(self._hold_recovery_code)
        dialog.prefs_not_saved.connect(self._hold_prefs_warning)
        dialog.completed.connect(self._enter_unlocked)
        dialog.restore_requested.connect(self._open_restore)
        dialog.rejected.connect(self._on_first_run_rejected)
        dialog.addAction(self._action_quit)  # Ctrl+Q through the modal (FIBR-0431)
        self._open_dialog(dialog)

    def _show_unlock(self) -> None:
        # The locked shell — from a fresh startup, the Unlock button, or a lock.
        self._clear_live()
        self._content.setCurrentWidget(self._placeholder_locked)
        self._set_vault_chrome_enabled(False)
        self._count.setVisible(False)
        self._open_unlock_dialog()

    def _open_unlock_dialog(self) -> None:
        dialog = UnlockDialog(self._service, self, notice=self._recovery_notice())
        dialog.unlocked.connect(self._enter_unlocked)
        dialog.recovery_unlocked.connect(self._on_recovery_unlocked)
        dialog.restore_requested.connect(self._open_restore)
        dialog.start_over_requested.connect(self._on_start_over)
        dialog.rejected.connect(self._teardown_dialog)  # cancel: stay locked
        dialog.addAction(self._action_quit)  # Ctrl+Q through the modal (FIBR-0431)
        self._open_dialog(dialog)

    def _on_recovery_unlocked(self) -> None:
        """§ 4.6 step 4 / D6 — a recovery unlock never reaches the main window
        until a new master password is set.

        The vault IS open at this point; what is withheld is the workspace. The
        dialog cannot be dismissed, so the only way past it is a working
        credential — which is the whole point: a user arriving by this route has,
        by construction, no password that works.
        """
        # D5 — the code that just opened this vault may be the one the user
        # thinks is exposed, and this is the moment they know it. The offer is
        # made after D6's forced password, not before: it is declinable, and a
        # decline must not leave them without a working credential.
        self._regeneration_offer_owed = True
        self._set_recovery("")  # a vault is open, though its password is still owed
        self._teardown_dialog()
        dialog = NewMasterPasswordDialog(self._service, self)
        dialog.accepted.connect(self._enter_unlocked)
        self._open_dialog(dialog)

    def _enter_unlocked(self) -> None:
        self._unlocked = True  # set BEFORE the pending-offer call at the end (D15)
        self._set_recovery("")  # said; the next lock is an ordinary one
        self._teardown_dialog()
        self._set_vault_chrome_enabled(True)
        workspace = self._build_workspace()
        index = max(_TAB_HOME, min(self._initial_tab, workspace.count() - 1))
        workspace.setCurrentIndex(index)
        if self._home_tab is not None:
            self._refresh_count(self._home_tab.transaction_count())
        self._status(self.tr("Unlocked"))
        warning, self._pending_prefs_warning = self._pending_prefs_warning, None
        if warning:
            # No timeout: the recovery display opens next and holds the user's
            # attention, so a transient message would expire unread.
            self.statusBar().showMessage(warning)
        failure = self._service.consume_migration_failure()
        if failure == "damaged":  # FIBR-0588
            QMessageBox.warning(
                self,
                self.tr("Vault upgrade"),
                self.tr(
                    "finbreak could not finish upgrading how your vault is "
                    "protected, because part of the vault file is damaged. Nothing "
                    "was changed and your vault opened as before, but some of your "
                    "data may be missing. If you have a backup, restore it."
                ),
            )
        elif failure == "machine":
            # FIBR-0019 § 6: the upgrade to the recovery-key format did not
            # happen, and a log line alone told the user nothing (FIBR-0402).
            QMessageBox.warning(
                self,
                self.tr("Vault upgrade"),
                self.tr(
                    "finbreak could not finish upgrading how your vault is "
                    "protected, so nothing was changed and your vault opened as "
                    "before. It will try again the next time you unlock. This can "
                    "happen when the disk is nearly full or the computer is short "
                    "of memory: free some space and close other programs first."
                ),
            )
        # § 4.5 step 8, and D7's offer to a vault that just converted — one
        # site, because they are the same display on the same terms. It takes
        # the single dialog slot BEFORE the held update offer is considered, so
        # two app-modals cannot collide; D15's own guard does the rest.
        if self._show_recovery_offer():
            return
        # Show a held update offer now that we're unlocked + idle — after the
        # teardown + workspace build, so it never tears down the prompt it opens.
        self._maybe_show_pending_offer()

    def _lock(self) -> None:
        self._unlocked = False  # a held offer must wait for the next unlock (D15)
        # A lock during D6's forced reset abandons the recovery unlock that owed
        # D5's offer; the next unlock may be an ordinary one (FIBR-0498).
        self._regeneration_offer_owed = False
        # (1) close any open modal dialog so no post-lock write can fire (INV-4b).
        self._teardown_dialog()
        # (2) close the vault + wipe the key (idempotent after an auto-lock lock()).
        self._service.lock()
        # A download whose prompt (1) closed would only be dropped (INV-9).
        download = self._download_worker
        if download is not None and shiboken6.isValid(download):
            download.requestInterruption()
        # (3) destroy the workspace (or the import wizard); show 🔒 Locked (INV-3).
        self._clear_live()
        self._content.setCurrentWidget(self._placeholder_locked)
        # (4) disable the vault-dependent chrome + hide the count (INV-7).
        self._set_vault_chrome_enabled(False)
        self._count.setVisible(False)
        self._status(self.tr("Vault locked"))
        # (5) re-open the UnlockDialog — window intact.
        self._open_unlock_dialog()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        # Application-wide input events reset the idle-lock countdown (FIBR-0114); the
        # service call no-ops while locked. Never consume the event — always defer to
        # the base filter so normal delivery is unaffected.
        if event.type() in _ACTIVITY_EVENTS:
            self._service.notify_activity()
        return super().eventFilter(obj, event)

    # --- workspace ---------------------------------------------------------- #
    def _build_workspace(self) -> QTabWidget:
        """Build the nine-tab workspace once and install it as the live content,
        returning it. Each tab page self-refreshes on construction; navigation
        switches the current index (D1), never rebuilds a tab."""
        workspace = QTabWidget()
        workspace.setObjectName("workspace")

        # Read the stored display prefs once, before building the tabs (D7). The
        # "system" sentinels are kept verbatim (expanded only at display time).
        self._prefs = self._service.datetime_prefs()
        self._amount_prefs = self._service.amount_prefs()
        set_app_timezone(self._prefs.timezone)

        # Home is now the dashboard (FIBR-0012 D6): reporting aggregates, the account
        # list, and the AuthService (for the persisted report-period prefs).
        # amount_prefs passes by keyword: FIBR-0143 inserts the required `recurring`
        # arg before it, so a positional pass would silently bind to `recurring`.
        self._home_tab = HomeView(
            ReportingService(self._service.vault),
            AccountService(self._service.vault),
            self._service,
            RecurringService(self._service.vault),
            AlertService(self._service.vault),
            MonthSummaryService(self._service.vault),
            amount_prefs=self._amount_prefs,
        )
        self._home_tab.setObjectName("tab_home")
        self._home_tab.add_account_requested.connect(self._action_accounts.trigger)
        self._home_tab.import_requested.connect(self._action_import.trigger)
        self._home_tab.add_transaction_requested.connect(
            self._action_manual_entry.trigger
        )
        self._home_tab.alerts_requested.connect(self._open_alerts)

        # The relocated transaction table + filters (FIBR-0012 D7); sets
        # tab_transactions.
        self._transactions_tab = TransactionsView(
            TransactionService(self._service.vault),
            CategorizationService(self._service.vault),
            self._prefs,
            self._amount_prefs,
            clipboard=self._txn_clipboard,
        )

        self._statements_tab = StatementsWidget(
            self._service, self._prefs
        )  # sets tab_statements
        self._statements_tab.changed.connect(self._on_statement_changed)
        self._statements_tab.reassigned.connect(self._on_statement_reassigned)

        self._accounts_tab = AccountsWidget(self._service, show_done=False)
        self._accounts_tab.setObjectName("tab_accounts")

        self._categories_tab = CategoriesWidget(self._service, show_done=False)
        self._categories_tab.setObjectName("tab_categories")

        self._rules_tab = RulesWidget(self._service)  # sets tab_rules

        # sets tab_transfers
        self._transfers_tab = TransfersWidget(self._service, self._prefs)

        # sets tab_recurring
        self._recurring_tab = RecurringWidget(self._service, self._prefs)

        # sets tab_forecast
        self._forecast_tab = ForecastWidget(self._service, self._prefs)

        workspace.addTab(self._home_tab, self.tr("Home"))
        workspace.addTab(self._transactions_tab, self.tr("Transactions"))
        workspace.addTab(self._statements_tab, self.tr("Statements"))
        workspace.addTab(self._accounts_tab, self.tr("Accounts"))
        workspace.addTab(self._categories_tab, self.tr("Categories"))
        workspace.addTab(self._rules_tab, self.tr("Rules"))
        workspace.addTab(self._transfers_tab, self.tr("Transfers"))
        workspace.addTab(self._recurring_tab, self.tr("Recurring"))
        workspace.addTab(self._forecast_tab, self.tr("Forecast"))

        # Connect AFTER the tabs are added, so building fires no spurious refresh.
        workspace.currentChanged.connect(self._on_tab_changed)
        self._workspace = workspace
        # Enable alternating row stripes on every grid view so the theme's
        # alternate-background-color renders (INV-11) — only when themed (D10), so
        # the controller-less default path leaves alternatingRowColors untouched.
        if self._theme is not None:
            polish_item_views(workspace)
        self._set_live(workspace)
        return workspace

    def _ensure_workspace(self) -> QTabWidget:
        """The live workspace, rebuilt if it is absent (e.g. after an import
        replaced it with the wizard)."""
        if (
            self._workspace is not None
            and shiboken6.isValid(self._workspace)
            and self._live is self._workspace
        ):
            return self._workspace
        return self._build_workspace()

    def _on_tab_changed(self, index: int) -> None:
        self._save_geometry()  # persist the last tab so it survives a crash (D7)
        # ...and remember it for the next unlock in this session, which builds a
        # fresh workspace: the launch-time value would send a lock and unlock back
        # to whichever tab the app opened on (FIBR-0394).
        self._initial_tab = index
        self._refresh_tab(index)

    def _refresh_tab(self, index: int) -> None:
        # The activated tab re-reads the vault (D4), so a change made elsewhere is
        # reflected when its tab is next shown — no need to wire every mutation.
        if index == _TAB_HOME and self._home_tab is not None:
            self._home_tab.refresh()
            self._refresh_count(self._home_tab.transaction_count())
        elif index == _TAB_TRANSACTIONS and self._transactions_tab is not None:
            self._transactions_tab.refresh()
        elif index == _TAB_STATEMENTS and self._statements_tab is not None:
            self._statements_tab.refresh()
        elif index == _TAB_ACCOUNTS and self._accounts_tab is not None:
            self._accounts_tab._refresh()
        elif index == _TAB_CATEGORIES and self._categories_tab is not None:
            self._categories_tab._refresh()
        elif index == _TAB_RULES and self._rules_tab is not None:
            self._rules_tab._refresh()
        elif index == _TAB_TRANSFERS and self._transfers_tab is not None:
            self._transfers_tab._refresh()
        elif index == _TAB_RECURRING and self._recurring_tab is not None:
            self._recurring_tab.refresh()
        elif index == _TAB_FORECAST and self._forecast_tab is not None:
            self._forecast_tab.refresh()

    def _refresh_count(self, count: int) -> None:
        self._count.setText(self.tr("%n transaction(s)", "", count))
        self._count.setVisible(True)

    def _on_first_run_rejected(self) -> None:
        self._teardown_dialog()
        # No vault can be created, so nothing to show. close(), NOT
        # QApplication.quit(), for the reason the Quit action gives: quit() skips
        # closeEvent, so the update-worker drain never ran and a launch check
        # still in flight aborted the process (full audit 2026-09-27, row 29).
        self.close()

    def _quit(self) -> None:
        """File > Quit and Ctrl+Q. A modal start dialog is torn down first, as
        first-run's own dismissal does, so the window can close with nothing
        holding it; then ``close()`` for the reason above (FIBR-0431).

        Mid-derivation it is a no-op, like the dialog's other dismissal routes:
        the teardown would delete the running DeriveWorker it parents, which
        aborts the process (FIBR-0051 INV-2f, FIBR-0498)."""
        if self._start_dialog_is_deriving():
            return
        self._teardown_dialog()
        self.close()

    def _start_dialog_is_deriving(self) -> bool:
        dialog = self._dialog
        return (
            isinstance(dialog, (FirstRunDialog, UnlockDialog)) and dialog.is_deriving()
        )

    # --- content actions ---------------------------------------------------- #
    def _show_home(self) -> None:
        workspace = self._ensure_workspace()
        # A real tab change refreshes Home through _on_tab_changed; refreshing here
        # as well ran the dashboard's whole-vault reads twice per click.
        if workspace.currentIndex() == _TAB_HOME:
            self._refresh_tab(_TAB_HOME)
        else:
            workspace.setCurrentIndex(_TAB_HOME)

    def _open_transactions(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_TRANSACTIONS)
        self._status(self.tr("Transactions"))

    def _open_statements(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_STATEMENTS)
        self._status(self.tr("Statements"))

    def _open_accounts(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_ACCOUNTS)
        self._status(self.tr("Accounts"))

    def _open_categories(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_CATEGORIES)
        self._status(self.tr("Categories"))

    def _open_rules(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_RULES)
        self._status(self.tr("Rules"))

    def _open_transfers(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_TRANSFERS)
        self._status(self.tr("Transfers"))

    def _open_recurring(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_RECURRING)
        self._status(self.tr("Recurring"))

    def _open_forecast(self) -> None:
        self._ensure_workspace().setCurrentIndex(_TAB_FORECAST)
        self._status(self.tr("Forecast"))

    def _open_manual_entry(self) -> None:
        dialog = ManualEntryDialog(self._service, self)
        dialog.committed.connect(self._on_manual_committed)
        dialog.rejected.connect(self._teardown_dialog)  # cancel: no navigation
        self._open_dialog(dialog, defer=False)

    def _on_manual_committed(self) -> None:
        # Land on Transactions so the just-added row is visible (FIBR-0012 D11), and
        # refresh the live count from Home's ReportingService (decoupled from tab
        # nav, so an add from any tab keeps the status bar current, INV-14).
        self._teardown_dialog()
        self._status(self.tr("Added transaction"))
        workspace = self._ensure_workspace()
        if self._home_tab is not None:
            self._refresh_count(self._home_tab.transaction_count())
        # Only an unchanged index needs the explicit refresh: a tab change runs
        # _on_tab_changed, which refreshes Transactions itself.
        if workspace.currentIndex() == _TAB_TRANSACTIONS:
            self._refresh_tab(_TAB_TRANSACTIONS)
        else:
            workspace.setCurrentIndex(_TAB_TRANSACTIONS)

    def _open_alerts(self) -> None:
        """The spending alerts, behind Home's Alerts button (FIBR-0185). Reachable
        only from the unlocked dashboard; the dialog is handed the currency + minor
        unit so it formats amounts exactly as the old inline card did. Each dismiss
        re-counts Home's button behind the dialog."""
        vault = self._service.vault
        # Only the dashboard scope's currency is listed (FIBR-0087 § 4.6).
        currency = (
            self._home_tab.scope_currency()
            if self._home_tab is not None
            else TransactionService(vault).base_currency()
        )
        dialog = AlertsDialog(
            AlertService(vault),
            currency,
            read_minor_unit_exponent(vault.connection),
            self,
            prefs=self._prefs,
        )
        dialog.changed.connect(self._on_alerts_changed)
        dialog.rejected.connect(self._teardown_dialog)  # Close: nothing to apply
        self._open_dialog(dialog, defer=False)

    def _on_alerts_changed(self, open_count: int) -> None:
        # The dialog just re-rendered its rows, so it already knows the count —
        # take it rather than making Home recompute the whole alert set a second
        # time per dismiss (FIBR-0216).
        if self._home_tab is not None:
            self._home_tab.set_alert_count(open_count)

    def _open_settings(self) -> None:
        # Vault-dependent (File menu is disabled while locked, INV-6). The shell
        # reads the currency and hands it to the dialog, which holds no vault ref.
        currency = TransactionService(self._service.vault).base_currency()
        dialog = SettingsDialog(
            self._service,
            currency,
            self,
            update_enabled=self._update_service.is_enabled(),
            update_supported=self._update_supported(),
            library_enabled=CategorizationService(
                self._service.vault
            ).library_enabled(),
            theme_controller=self._theme,
            language_controller=self._language,
        )
        dialog.saved.connect(self._on_settings_saved)
        dialog.export_backup_requested.connect(self._open_backup_export)
        dialog.verify_backup_requested.connect(self._open_backup_verify)
        dialog.set_hint_requested.connect(self._open_set_hint)
        dialog.recovery_key_change_requested.connect(self._on_change_recovery_key)
        dialog.recovery_key_remove_requested.connect(self._on_remove_recovery_key)
        dialog.rejected.connect(self._teardown_dialog)  # cancel: no change
        self._open_dialog(dialog, defer=False)

    def _reopen_settings_if_idle(self) -> None:
        """Put Settings back after a § 4.7 flow that tore it down and opened nothing.

        Both recovery handlers tear Settings down first, because the single
        ``_dialog`` slot holds one app-modal at a time (FIBR-0307 finding 10).
        Every sibling flow then REPLACES it — but these two can resolve without
        opening anything: Cancel at the master-password gate, or either way out
        of the remove confirmation. Settings just vanished, leaving the user on
        the main window having asked for a preferences change (FIBR-0310 R2).

        Not the Add / Replace success path, which is deliberate rather than
        missed: there the slot is full — the user is being shown a recovery code
        they get once — and putting Settings behind it would be a second modal
        this convention exists to forbid.

        Guarded twice because both guards fire. An idle auto-lock during the
        blocking gate clears ``_unlocked`` AND puts the UnlockDialog in the
        slot, and ``_open_settings`` reads the vault, so re-opening would both
        overwrite that dialog and raise.
        """
        if self._unlocked and self._dialog is None:
            self._open_settings()

    def _open_export(self) -> None:
        # Vault-dependent (File menu disabled while locked, INV-11). The dialog
        # holds no vault ref — it is handed the account list + Home's pre-fill.
        if self._home_tab is None:  # only reachable unlocked, but keep it total
            return
        accounts = AccountService(self._service.vault).list_accounts()
        dialog = ExportDialog(
            accounts,
            self._home_tab.current_prefs(),
            self._home_tab.scope_account_ids(),
            self,
            base_currency=TransactionService(self._service.vault).base_currency(),
        )
        dialog.export_requested.connect(self._on_export_requested)
        dialog.rejected.connect(self._teardown_dialog)  # Cancel: no export
        self._open_dialog(dialog, defer=False)

    def _on_export_requested(self) -> None:
        # Ask where to save, then render+write under a wait cursor. The export
        # dialog stays open throughout (it never accept()s), so a cancelled save or
        # a failed write leaves the user on the dialog to retry (D9/INV-12).

        dialog = self._dialog
        if not isinstance(dialog, ExportDialog):
            return
        options = dialog.options()
        # ONE read of the app clock, shared by the filename and the render. The
        # filename read it and the render did not, so the contents fell back to
        # the OS clock in the service's own default — the MACHINE's zone — and a
        # pinned zone on a different calendar day put a January report in a file
        # named February (FIBR-0013 INV-7: the period resolves exactly as
        # Home's, and Home reads this clock). Read once rather than twice: two
        # reads can straddle midnight, which is the same split in miniature.
        # Spelled without naming the OS call, because the FIBR-0327 guard in
        # tests/features/datetime_display/ greps these modules by line.
        today = app_today()
        default_name = (
            f"finbreak-report-{period_filename_slug(options.prefs, today)}.pdf"
        )
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Export report as PDF"),
            default_name,
            self.tr("PDF files (*.pdf)"),
        )
        if not path:
            return  # Cancelled the save dialog — a clean no-op (dialog stays open).
        if self._locked_during_picker(dialog):
            return
        failure = ""  # shown once the wait cursor is gone (FIBR-0572)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            PdfExportService(self._service.vault).export(options, path, today)
        except (VaultLockedError, OSError, pikepdf.PdfError):
            # The INV-12 failure set: a vault auto-lock mid-export, an unwritable
            # path / disk-full (OSError), or a pikepdf encryption error. export()
            # left no partial/unencrypted file; keep the dialog open so the user can
            # retry or pick another location. Anything else is a genuine bug and is
            # left to propagate (coding.md § 2) rather than mis-reported as a save
            # error.
            failure = self.tr(
                "Sorry, the report couldn't be saved there. Please choose "
                "another location and try again."
            )
        finally:
            # `finally`, not a restore on each of the three exits (FIBR-0216). The
            # two enumerated paths each had one and the "genuine bug propagates"
            # path had none — so exactly the case that leaves the app wedged under a
            # wait cursor was the one not covered. Both backup handlers already got
            # this right; this one is now their shape.
            QApplication.restoreOverrideCursor()
        if failure:
            QMessageBox.warning(self, self.tr("Export failed"), failure)
            return  # the dialog stays open to retry
        self._teardown_dialog()
        self._status(self.tr("Report exported"))

    def _locked_during_picker(self, dialog: QDialog) -> bool:
        """True when the idle auto-lock fired inside the save picker's nested
        event loop: ``_lock`` tore ``dialog`` down and the vault is locked, so
        the export must stop rather than fail and warn over the lock screen
        (FIBR-0394). The synchronous export after it cannot be interrupted."""
        return not self._unlocked or self._dialog is not dialog

    # --- encrypted backup export / restore (FIBR-0014) ---------------------- #
    def _open_backup_export(self) -> None:
        # Reached from the Settings "Export backup…" button (INV-8). Tear down the
        # Settings dialog FIRST — the single _dialog slot holds one app-modal at a
        # time; leaving Settings shown would trap input over the new dialog.
        self._teardown_dialog()
        dialog = BackupExportDialog(self)
        dialog.export_requested.connect(self._on_backup_export_requested)
        dialog.rejected.connect(self._teardown_dialog)
        self._open_dialog(dialog, defer=False)

    def _on_backup_export_requested(self) -> None:
        # Ask where to save, then export SYNCHRONOUSLY on the main thread under a
        # wait cursor (INV-9): the blocked event loop means the auto-lock timer
        # cannot fire mid-export. The dialog stays open on cancel/failure to retry.

        dialog = self._dialog
        if not isinstance(dialog, BackupExportDialog):
            return
        default_name = f"finbreak-backup-{app_today().isoformat()}.fbk"
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Save encrypted backup"),
            default_name,
            self.tr("finbreak backups (*.fbk)"),
        )
        if not path:
            return  # cancelled the save dialog — clean no-op, dialog stays open
        if self._locked_during_picker(dialog):
            return
        failure = ""  # shown once the wait cursor is gone (FIBR-0572)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            BackupService(self._service.vault, self._service).export_backup(
                Path(path), dialog.password()
            )
        except BackupDestinationError:
            # The picked file IS the vault (or beside it, owned by the open
            # connection); writing there would destroy what is being backed up.
            failure = self.tr(
                "That file is the vault itself, so finbreak won't write a "
                "backup over it. Please choose another name or folder."
            )
        except BackupMemoryError:
            failure = self.tr(
                "Saving a backup needs more memory than this computer has "
                "free. Close some other programs, then try again."
            )
        except BackupError:
            # Apart from the two refusals above, export raises BackupError
            # from one place — the INV-14 size refusal; every other raise in
            # backup.py is on the restore/verify side — so this message can name
            # the condition. It deliberately is
            # NOT the generic copy below: no other location makes an over-cap
            # vault fit, so "choose another location" would send the user round a
            # loop that cannot succeed.
            failure = self.tr(
                "Sorry, this vault is too large to back up. finbreak won't "
                "write a backup it wouldn't be able to restore."
            )
        except (VaultLockedError, OSError, ValueError, DatabaseError):
            # A vault auto-lock mid-export (VaultLockedError), an unwritable path /
            # disk-full (OSError), or a SQLCipher engine error while sqlcipher_export
            # writes the intermediate DB (DatabaseError — an OperationalError isn't an
            # OSError). export_backup left no partial .fbk; keep the dialog open.
            failure = self.tr(
                "Sorry, the backup couldn't be saved there. Please choose "
                "another location and try again."
            )
        finally:
            # Restore on EVERY path — success, the caught set, or an uncaught bug —
            # so a stuck wait cursor never survives the export.
            QApplication.restoreOverrideCursor()
        if failure:
            QMessageBox.warning(self, self.tr("Backup failed"), failure)
            return  # the dialog stays open to retry
        self._teardown_dialog()
        self._status(self.tr("Backup saved"))

    def _open_backup_verify(self) -> None:
        # Reached from the Settings "Verify backup…" button (FIBR-0033 D5). Tear
        # down Settings FIRST — the single _dialog slot holds one app-modal at a
        # time — then open the verify dialog, mirroring _open_backup_export.
        self._teardown_dialog()
        dialog = BackupVerifyDialog(self)
        dialog.verify_requested.connect(self._on_backup_verify_requested)
        dialog.rejected.connect(self._teardown_dialog)
        self._open_dialog(dialog, defer=False)

    def _on_backup_verify_requested(self) -> None:
        # Verify SYNCHRONOUSLY under a wait cursor (D7), mirroring export's one-shot
        # UX. Unlike export/restore it needs no auto-lock protection — verify works
        # on a separate temp Vault and never touches the live vault (D3). The
        # expected "bad backup" outcomes come back as a VerifyResult, not an
        # exception (D4), so there is no warn/catch here; the answer is rendered in
        # the same dialog, which stays open for another try.
        dialog = self._dialog
        if not isinstance(dialog, BackupVerifyDialog):
            return
        source = dialog.source_path()
        if source is None:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = BackupService(self._service.vault, self._service).verify_backup(
                source, dialog.backup_password()
            )
        finally:
            # Restore on every path (incl. an unexpected bug that propagates) so a
            # stuck wait cursor never survives the verify.
            QApplication.restoreOverrideCursor()
        dialog.show_result(result)

    # --- optional password hint (FIBR-0029) -------------------------------- #
    def _open_set_hint(self) -> None:
        # Reached from the Settings "Set password hint…" button (§ 3.2). Tear down
        # Settings FIRST (one app-modal per _dialog slot), mirroring the backup
        # flows; pre-fill the current hint so "set" and "edit" are one flow.
        self._teardown_dialog()
        dialog = SetHintDialog(read_hint(), self)
        dialog.save_requested.connect(self._on_set_hint_requested)
        dialog.rejected.connect(self._teardown_dialog)
        self._open_dialog(dialog, defer=False)

    def _hold_recovery_code(self, code: str) -> None:
        """Take first-run's freshly generated code, for the offer below.

        Session state and nothing more: it is shown once, on the next line of
        ``_enter_unlocked``, and cleared whether or not the user keeps it.
        """
        self._pending_recovery_code = code

    def _hold_prefs_warning(self, warning: str) -> None:
        """Take first-run's already-translated prefs warning for _enter_unlocked."""
        self._pending_prefs_warning = warning

    def _show_recovery_offer(self) -> bool:
        """§ 4.5 step 8 — show the one-time display if one is owed.

        Owed in three cases, and they get the same dialog: first-run has just
        handed over a code; this unlock converted a vault to the envelope (D2),
        which is offered one on the same terms (D7); or a recovery unlock has
        just completed and D5 offers a replacement. After the migration rather
        than before, so a declined offer or a closed window costs nothing
        already done.

        All three are consumed on read, so none can fire twice. The third is
        the only one over an EXISTING slot: ``add_recovery_key`` is Replace as
        well as Add, and declining writes nothing, which is what makes D5's
        "does not impose it" true rather than merely intended.
        """
        code = self._pending_recovery_code
        self._pending_recovery_code = None
        regeneration_owed = self._regeneration_offer_owed
        self._regeneration_offer_owed = False
        if code is None and self._service.consume_migration_notice():
            code = generate_code()
        if code is None and regeneration_owed:
            code = generate_code()
        if code is None:
            return False
        dialog = build_recovery_offer(self._service, code, self)
        # The code is consumed above and never re-offered, so an idle auto-lock
        # tearing this dialog down mid-transcription destroys it: the user is
        # left believing they hold a working credential. Copying 28 characters
        # onto paper generates no input events, so notify_activity never fires
        # and the default 10-minute timer runs out while the user is plainly
        # present. Held for as long as the dialog is up, re-armed from finished
        # so an abnormal close still restores it.
        self._service.suspend_idle_lock()
        dialog.finished.connect(lambda _r: self._service.resume_idle_lock())
        dialog.finished.connect(self._teardown_dialog)
        self._open_dialog(dialog, defer=False)
        return True

    def _on_change_recovery_key(self) -> None:
        """§ 4.7 Add / Replace, driven from Settings.

        The shell owns it for the same reason it owns the hint: the
        master-password gate and the re-wrap are AuthService work, and Settings
        holding a reference to either would put key material in a preferences
        dialog.

        Tear Settings down FIRST, mirroring the backup and hint flows: the
        single ``_dialog`` slot holds one app-modal at a time, and
        ``_open_dialog`` below overwrites it. Leaving Settings shown left it
        UNTRACKED — an idle auto-lock could no longer close it, a Save from it
        was dropped by ``_on_settings_saved``'s isinstance guard, and it went
        on showing the recovery state it was built with (FIBR-0307 finding 10).
        """
        self._teardown_dialog()
        dialog = build_add_or_replace_offer(self._service, self)
        if dialog is None:
            self._reopen_settings_if_idle()  # Cancel at the password gate
            return
        dialog.saved.connect(lambda: self._status(self.tr("Recovery code saved")))
        # The same one-time display `_show_recovery_offer` protects — this route
        # ends in the same `build_recovery_offer` — so it needs the same hold:
        # transcribing the code generates no input events, and the countdown
        # runs out while the user is plainly present. Worse here, because the
        # user came to REPLACE a code they believe is exposed: a teardown
        # mid-copy leaves the queued Keep failing closed and silent, so they
        # hold a code that was never written while the old one stays live
        # (FIBR-0337 M6).
        self._service.suspend_idle_lock()
        dialog.finished.connect(lambda _r: self._service.resume_idle_lock())
        dialog.finished.connect(self._teardown_dialog)
        self._open_dialog(dialog, defer=False)

    def _on_remove_recovery_key(self) -> None:
        # Same teardown, for a second reason: the confirmation below is
        # blocking, and afterwards Settings would still be offering to remove a
        # code that is gone (FIBR-0307 finding 10).
        self._teardown_dialog()
        if remove_recovery_key(self._service, self):
            self._status(self.tr("Recovery code removed"))
        # Nothing takes the slot on either branch, so Settings has to come back
        # itself — and on the removed branch it comes back rebuilt, showing the
        # state the teardown comment above complains about it not showing.
        self._reopen_settings_if_idle()

    def _on_set_hint_requested(self) -> None:
        # Verify the current password (authorizes the change), enforce the hint
        # policy, then write / clear — all synchronous (§ 3.2). The KDF bytearray is
        # wiped in a finally (INV-8); the plaintext pw_str the UI already produced is
        # immutable and falls out of scope for GC (§ 3.4, an acknowledged residual).
        dialog = self._dialog
        if not isinstance(dialog, SetHintDialog):
            return
        hint = dialog.hint()
        pw_str = dialog.password()
        pw_bytes = bytearray(pw_str.encode("utf-8"))
        try:
            # Under the unlock backoff: the same password, checked inside an
            # unlocked session (FIBR-0497).
            try:
                result = UnlockThrottle().check(
                    lambda: self._service.verify_password(pw_bytes),
                    lambda: datetime.now(UTC),
                )
            except CHECK_FAULTS as exc:
                log.warning("the password check could not run", exc_info=True)
                dialog.show_error(check_fault_message(exc))
                return
            if result.refused_for:
                dialog.show_error(refused_message(result.refused_for))
                return
            if not result.passed:
                dialog.show_error(self.tr("That password is not correct."))
                return
            try:
                # The recovery-code leg too (FIBR-0019 INV-11): a hint may
                # contain neither the master password nor the recovery code, and
                # the trial-unwrap that decides the second lives in the hint
                # pair's I/O half, because the policy module stays pure.
                validate_hint_with_recovery(hint, pw_str)
            except HintPolicyError as exc:
                dialog.show_error(user_text(exc))
                return
            if hint.strip():
                write_hint(hint)
            else:
                clear_hint()  # a blank field clears the hint (INV-7)
        finally:
            pw_bytes[:] = bytes(len(pw_bytes))  # wipe the KDF buffer (INV-8)
        self._teardown_dialog()
        self._status(self.tr("Password hint saved"))

    def _on_start_over(self) -> None:
        # Destructive "start over" from the unlock screen (FIBR-0030). Two gates,
        # either cancel aborts with zero filesystem change.
        # Step 1 — irreversible warning; explicit buttons + a Cancel default so a
        # stray Enter cannot proceed (deliberately unlike statements.py's Yes-default
        # question, whose delete is reversible).
        choice = QMessageBox.warning(
            self,
            self.tr("Start over?"),
            self.tr(
                "This permanently erases your vault and everything in it. "
                "It cannot be undone, and the data cannot be recovered "
                "afterwards. Only do this if you have lost your password and "
                "have no backup."
            ),
            QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Yes,
            QMessageBox.StandardButton.Cancel,  # default = the safe choice
        )
        if choice != QMessageBox.StandardButton.Yes:
            return
        # Step 2 — type-DELETE gate; a child modal over the still-open UnlockDialog.
        # It lives outside the managed _dialog slot, so dispose it explicitly.
        dialog = StartOverDialog(self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if not accepted:
            return
        # Only reset_vault() is wrapped: a second concurrent instance holding the DB
        # open makes unlink raise OSError. Surface it and stay on unlock — do NOT
        # promise the vault is intact (a second-unlink failure leaves a mixed state).
        try:
            self._service.reset_vault()
        except OSError:
            QMessageBox.critical(
                self,
                self.tr("Start over failed"),
                self.tr(
                    "finbreak could not erase the vault, and part of it may "
                    "already be erased. Please try again."
                ),
            )
            return
        # Success only: clear the vault-coupled window.ini keys (the old vault's
        # throttle lockout + hint), then route to first-run.
        UnlockThrottle().reset()
        clear_hint()
        self._teardown_dialog()  # the child modal left UnlockDialog as the active slot
        self._route_pre_login()  # both files gone → state() == "first_run"

    def _open_restore(self) -> None:
        # Pre-login restore, reachable from first-run + unlock (INV-8). Tear down the
        # originating first-run/unlock dialog FIRST (one app-modal per _dialog slot);
        # hide()+deleteLater doesn't re-emit rejected, so first-run won't quit. On
        # cancel, route back to whichever pre-login surface the vault state calls for.
        self._teardown_dialog()
        dialog = BackupRestoreDialog(self)
        dialog.restore_requested.connect(self._on_restore_requested)
        dialog.rejected.connect(self._route_pre_login)
        self._open_dialog(dialog)

    def _reconcile_interrupted_restore(self) -> None:
        """If a restore crashed mid-install, recover the original vault from its
        ``*.old`` copies (FIBR-0014 D4/INV-5). A restore moves the existing pair
        aside to timestamped ``*.old`` and installs ``vault.db`` then the sidecar; a
        crash between those two renames leaves a **mixed** live pair. This acts ONLY
        on that exact signature — a mixed live state AND ``*.old`` copies present —
        which never occurs in normal operation, so a healthy or clean-first-run
        vault is untouched. With no copies at all, a crashed FIRST restore is
        finished instead (``_finish_crashed_first_restore``). The original is
        restored into place (the half-installed orphan set aside); the user lands on
        the unlock screen, whose 'Restore from a backup' affordance lets them retry if
        they were locked out."""
        vault_path = self._service.vault.vault_path
        sidecar_path = self._service.vault.sidecar_path
        sets = old_copy_sets(vault_path, sidecar_path)

        def _by_stamp(base: str) -> dict[str, Path]:
            return {
                stamp: path
                for stamp, paths in sets.items()
                for path in paths
                if path.name == f"{base}.{stamp}.old"
            }

        db_olds = _by_stamp(vault_path.name)
        sidecar_olds = _by_stamp(sidecar_path.name)
        # A crash between backup._install's two move-aside renames: the database
        # (and perhaps its journal) went aside under a stamp the sidecar never
        # got, and nothing was installed. There is no common stamp for this
        # restore, and recovering an OLDER complete pair would put a stale
        # sidecar over the live one (FIBR-0383). Checked first for that reason.
        if db_olds and not vault_path.exists() and sidecar_path.exists():
            newest = max(db_olds)
            if newest not in sidecar_olds:
                self._recover_original(newest, db_olds[newest], None)
                return
        # finbreak 1.1.0 put the database back before its sidecar. Stopped between
        # the two, it left the original live with only its sidecar still aside, and
        # an OLDER complete pair must not replace it (FIBR-0575).
        if sidecar_olds and vault_path.exists() and not sidecar_path.exists():
            newest = max(sidecar_olds)
            if newest not in db_olds:
                self._recover_original(newest, None, sidecar_olds[newest])
                return
        # A restore moves BOTH files aside under one stamp, so only a shared stamp is
        # a real original pair — pairing db[-1] with sidecar[-1] independently could
        # mismatch a db with an unrelated sidecar (wrong salt → un-openable).
        common = sorted(set(db_olds) & set(sidecar_olds))
        if not common:
            if not db_olds and not sidecar_olds:
                self._finish_crashed_first_restore()
            return  # no complete *.old pair — leave routing to state()
        # Three routes, and only the first is "leave it alone":
        #   "unlock"          -> a clean live pair; the *.old are safety leftovers.
        #   "first_run"       -> NEITHER live file present. Previously read as
        #                        healthy (state() returns "first_run" here too),
        #                        so a crash inside this function's own critical
        #                        section routed the user to CREATE A NEW VAULT
        #                        over a complete, recoverable *.old pair.
        #   VaultStateError   -> a mixed live pair; the original interrupted-
        #                        restore case.
        # The last two both recover below.
        try:
            if self._service.vault.presence_state() == "unlock":
                return
        except VaultStateError:
            pass
        stamp = common[-1]
        # Renamed, never deleted: a file lost since the restore leaves the same
        # mixed pair, and the live one may then be the user's current vault. A lone
        # newer copy goes too: it is a half-installed database, which the next start
        # would take for the original if this one stopped part-way.
        self._recover_original(
            stamp,
            db_olds[stamp],
            sidecar_olds[stamp],
            in_the_way=[
                vault_path,
                *(vault_path.with_name(vault_path.name + s) for s in JOURNAL_SUFFIXES),
                sidecar_path,
                *(p for newer in sets if newer > stamp for p in sets[newer]),
            ],
        )

    def _recover_original(
        self,
        stamp: str,
        old_db: Path | None,
        old_sidecar: Path | None,
        *,
        in_the_way: Sequence[Path] = (),
    ) -> None:
        """Move the vault a broken-off restore set aside under ``stamp`` back into
        place. A part that is None is live already.

        The part that makes the pair whole goes back last, once the rest is on disk,
        so every stopping point is a state the next start recovers (FIBR-0575). The
        journals travel with the database (FIBR-0313 H4)."""
        vault_path = self._service.vault.vault_path
        sidecar_path = self._service.vault.sidecar_path
        journals = [
            (
                vault_path.with_name(f"{vault_path.name}.{stamp}.old{suffix}"),
                vault_path.with_name(vault_path.name + suffix),
            )
            for suffix in JOURNAL_SUFFIXES
        ]
        database = [(old_db, vault_path)] if old_db is not None else []
        sidecar = [(old_sidecar, sidecar_path)] if old_sidecar is not None else []
        moves = [*sidecar, *journals, *database] if database else [*journals, *sidecar]
        # Guarded: this runs inside MainWindow.__init__, on a vault that is
        # mid-surgery, and a read-only or full data directory made an OSError here
        # the app's whole startup -- unlaunchable, with a traceback (FIBR-0327).
        try:
            set_aside(in_the_way)
            fsync_dir(vault_path.parent)
            for kept, live in moves:
                if kept.exists():
                    os.replace(kept, live)
                    # Each on disk before the next, or a power loss may keep a later
                    # one and lose an earlier (FIBR-0314).
                    fsync_dir(live.parent)
        except OSError:
            log.exception("could not recover the interrupted restore from %s", stamp)
            # Raised rather than falling through: state() would report the
            # mixed pair generically, or -- with neither live file present --
            # route to first-run over the kept copies. run() says what happened.
            raise InterruptedRestoreError(vault_path.parent) from None
        # The restore's own leftovers. Kept, their sidecar could later pass for a
        # crashed first restore's (``_finish_crashed_first_restore``).
        for folder in restore_assembly_dirs(vault_path):
            shutil.rmtree(folder, ignore_errors=True)
        self._set_recovery(_PUT_BACK)

    def _set_recovery(self, what: str) -> None:
        self._recovery = what
        settings = self._settings()
        if what:
            settings.setValue(_KEY_RECOVERY, what)
        else:
            settings.remove(_KEY_RECOVERY)

    def _recovery_notice(self) -> str:
        """What the unlock screen says about start-up recovery, or nothing."""
        if self._recovery == _PUT_BACK:
            # A finished restore whose vault later lost a file leaves the same
            # signs, so both causes are named.
            return self.tr(
                "A restore did not finish, or a vault file went missing, so finbreak "
                "put back the vault you had before the last restore. Unlock it with "
                "the master password you used for that vault, or restore your backup "
                "again.\n\nAny newer vault file it found is still in this folder:\n"
                "{folder}"
            ).format(folder=self._service.vault.vault_path.parent)
        if self._recovery == _FINISHED:
            return self.tr(
                "The last restore was cut short, and finbreak has now finished it. "
                "Unlock with the new master password you chose for that restore."
            )
        return ""

    def _finish_crashed_first_restore(self) -> None:
        """A first restore that crashed between its two installs left the restored
        database live and its sidecar in the assembly folder: put that in place too
        (FIBR-0014 D4 (ii), FIBR-0575).

        Any other lone database could be the user's own, so nothing is touched
        unless exactly one assembly folder holds a sidecar and no database. Nothing
        is deleted on the strength of that sign: a wrong match only fails to open."""
        vault_path = self._service.vault.vault_path
        sidecar_path = self._service.vault.sidecar_path
        if not vault_path.exists() or sidecar_path.exists():
            return
        assemblies = [
            folder
            for folder in restore_assembly_dirs(vault_path)
            if (folder / sidecar_path.name).exists()
            and not (folder / vault_path.name).exists()
        ]
        if len(assemblies) != 1:
            return
        try:
            os.replace(assemblies[0] / sidecar_path.name, sidecar_path)
        except OSError:
            log.exception("could not finish a crashed first restore")
            return  # nothing changed; state() reports the lone database
        fsync_dir(sidecar_path.parent)
        shutil.rmtree(assemblies[0], ignore_errors=True)
        self._set_recovery(_FINISHED)

    def _route_pre_login(self) -> None:
        """Return to the correct pre-login surface (first-run when no vault, unlock
        when one exists) — used when a restore is cancelled."""
        if self._service.state() == "first_run":
            self._show_first_run()
        else:
            self._show_unlock()

    def _on_restore_requested(self) -> None:
        # Restore SYNCHRONOUSLY under a wait cursor, then re-enter the unlocked shell
        # under the new master password (D5). A failed restore keeps the dialog open
        # and changes nothing on disk (INV-4). A finished one closes it before
        # anything else can fail: a second Restore press would prune the original
        # vault's `*.old` copy (FIBR-0566).
        dialog = self._dialog
        if not isinstance(dialog, BackupRestoreDialog):
            return
        source = dialog.source_path()
        if source is None:
            return
        backups = BackupService(self._service.vault, self._service)
        try:
            asks = backups.restore_would_delete_an_old_copy()
        except OSError:
            log.exception("could not list the older vault copies")
            QMessageBox.warning(
                self, self.tr("Restore failed"), self._data_folder_failure()
            )
            return
        if asks:
            # It may hold the only copy of the user's original data (FIBR-0576).
            choice = QMessageBox.warning(
                self,
                self.tr("Delete the older safety copy?"),
                self.tr(
                    "finbreak still has an older safety copy of your vault, kept from "
                    "an earlier restore or update. Restoring a backup now deletes it, "
                    "and it may be the only copy of that data.\n\n"
                    "To keep it, press Cancel and copy this folder somewhere safe "
                    "first:\n{folder}\n\n"
                    "Restore anyway, and delete the older safety copy?"
                ).format(folder=self._service.vault.vault_path.parent),
                QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Yes,
                QMessageBox.StandardButton.Cancel,  # default = the safe choice
            )
            if choice != QMessageBox.StandardButton.Yes:
                return  # nothing changed on disk; the dialog stays open
        new_master = dialog.new_master_password()
        stranded: VaultStateError | None = None
        failure = ""  # shown once the wait cursor is gone (FIBR-0572)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            backups.restore_backup(source, dialog.backup_password(), new_master)
        except VaultStateError as exc:  # broke off, and could not be undone
            stranded = exc
        except BackupStorageError:
            failure = self.tr(
                "There isn't enough free disk space to restore that backup. "
                "Free up some space, then try again."
            )
        except BackupMemoryError:
            failure = self.tr(
                "Restoring that backup needs more memory than this computer "
                "has free. Close some other programs, then try again."
            )
        except BackupWriteError:
            failure = self._data_folder_failure()
        except BackupDamagedError:
            failure = self.tr(
                "Part of that backup is damaged, so it was not restored and "
                "nothing has changed. Use a different backup."
            )
        except (BackupError, ValueError):
            failure = self.tr(
                "That backup couldn't be restored. Check the file and the "
                "backup password, then try again."
            )
        finally:
            QApplication.restoreOverrideCursor()  # every path — no stuck cursor
        if stranded is not None:
            # What a start in this state says and does. Any screen here would
            # offer a new vault, or a second restore, over the only copy of the
            # old one (FIBR-0570).
            self._closing = True  # no update answer may open over the message
            self._teardown_dialog()
            QMessageBox.critical(self, "finbreak", broken_vault_text(stranded))
            self.close()
            return
        if failure:
            QMessageBox.warning(self, self.tr("Restore failed"), failure)
            return  # on-disk vault unchanged; the dialog stays open to retry
        self._teardown_dialog()
        # The restore set a NEW master password (FIBR-0014 INV-3), so the
        # vault-coupled window.ini keys — the throttle lockout and the hint —
        # belong to a password that no longer opens it. Clear them, as Start over
        # does (FIBR-0394).
        UnlockThrottle().reset()
        clear_hint()
        self._set_recovery("")  # it spoke of the vault just replaced
        if self._unlock_restored(new_master):
            self._enter_unlocked()
            self._status(self.tr("Backup restored"))  # over its "Unlocked"
            return
        QMessageBox.warning(
            self,
            self.tr("Backup restored"),
            self.tr(
                "Your backup was restored, but finbreak couldn't open the vault "
                "yet. This can happen when the computer is short of memory. Close "
                "some other programs, then unlock with your new master password."
            ),
        )
        self._route_pre_login()

    def _data_folder_failure(self) -> str:
        return self.tr(
            "finbreak couldn't write to its data folder, so the backup was "
            "not restored. Check that the disk is working and that the folder "
            "isn't read-only, then try again."
        )

    def _unlock_restored(self, new_master: str) -> bool:
        """Open the vault a restore just installed; ``False``, logged, on any
        failure, so the caller always has its one message to show (FIBR-0566)."""
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            return self._service.unlock(bytearray(new_master, "utf-8"))
        except Exception:
            log.exception("the restored vault could not be opened")
            return False
        finally:
            QApplication.restoreOverrideCursor()

    def _on_settings_saved(self) -> None:
        # Persist the opt-in update flag from the checkbox (D5) — the dialog already
        # wrote everything the vault holds in _on_save.
        dialog = self._dialog
        language: str | None = None
        if isinstance(dialog, SettingsDialog):
            language = dialog.language()
            self._update_service.set_enabled(dialog.update_enabled())
        # Re-read the datetime prefs and push them to the open display tabs, so a
        # format/zone change takes effect live without a relaunch (FIBR-0083 D7).
        self._prefs = self._service.datetime_prefs()
        self._amount_prefs = self._service.amount_prefs()
        set_app_timezone(self._prefs.timezone)
        # Home is the dashboard now — it shows amounts (tiles) but no dates, so only
        # the amount prefs apply; the Transactions table shows both (FIBR-0012 D6/D7).
        if self._home_tab is not None:
            self._home_tab.set_amount_prefs(self._amount_prefs)
        if self._transactions_tab is not None:
            self._transactions_tab.set_datetime_prefs(self._prefs)
            self._transactions_tab.set_amount_prefs(self._amount_prefs)
        if self._statements_tab is not None:
            self._statements_tab.set_datetime_prefs(self._prefs)
        # These three showed raw ISO dates until FIBR-0328, so they were not in
        # this block either — a date preference that reaches four tabs and not
        # the other three is worse than one that reaches none.
        if self._transfers_tab is not None:
            self._transfers_tab.set_datetime_prefs(self._prefs)
        if self._recurring_tab is not None:
            self._recurring_tab.set_datetime_prefs(self._prefs)
        if self._forecast_tab is not None:
            self._forecast_tab.set_datetime_prefs(self._prefs)
        self._teardown_dialog()
        # After the teardown, so the rebuild finds no dialog open. Only on a
        # change: a rebuild costs the user their place (FIBR-0017 INV-8).
        if (
            self._language is not None
            and language is not None
            and language != load_language_pref()
        ):
            save_language_pref(language)
            self._language.apply(language)
        self._status(self.tr("Settings saved"))

    def _on_language_changed(self) -> None:
        """Build every string again in the new language (FIBR-0017 § 4.4).

        Qt never re-translates a widget that is already built, so the chrome,
        the placeholders and the live workspace are rebuilt rather than
        re-labelled; each screen keeps building its strings in ``__init__``.
        """
        self.setWindowTitle(self.tr("finbreak"))
        state = self.saveState()  # the toolbar's place, restored by objectName
        # A bar added to a window already shown stays hidden until shown, and
        # restoreState does not show it; so each new bar takes the old one's
        # visibility (the user can hide the toolbar).
        toolbar_shown = not self._toolbar.isHidden()
        menu_shown = not self.menuBar().isHidden()
        status_shown = not self.statusBar().isHidden()
        self.removeToolBar(self._toolbar)
        # Unparented now, not at deleteLater: restoreState matches toolbars by
        # objectName, and would otherwise place the old bar and leave the new
        # one at its default edge.
        self._toolbar.setParent(None)
        self._toolbar.deleteLater()
        for action in self._chrome_actions:
            action.deleteLater()
        self._chrome_actions = []
        self._icon_actions = {}
        self.setMenuBar(QMenuBar())  # Qt deletes the old bar and its menus
        self._build_chrome()
        self.restoreState(state)
        self._toolbar.setVisible(toolbar_shown)
        self.menuBar().setVisible(menu_shown)
        self.setStatusBar(QStatusBar())  # likewise
        self._build_status_bar()
        self.statusBar().setVisible(status_shown)
        self._rebuild_placeholders()
        if self._dialog is not None:
            # A start dialog carries Quit for Ctrl+Q (FIBR-0431); give it the new one.
            self._dialog.addAction(self._action_quit)
        if not self._unlocked:
            # Locked before the rebuild ran: build the locked state, not the
            # workspace the lock just cleared (spec § 6).
            self._set_vault_chrome_enabled(False)
            return
        self._set_vault_chrome_enabled(True)
        index = self._initial_tab
        if self._workspace is not None and shiboken6.isValid(self._workspace):
            index = self._workspace.currentIndex()
        self._clear_live()
        workspace = self._ensure_workspace()
        workspace.setCurrentIndex(index)
        if self._home_tab is not None:
            self._refresh_count(self._home_tab.transaction_count())

    def _rebuild_placeholders(self) -> None:
        old = (self._placeholder_welcome, self._placeholder_locked)
        current = self._content.currentWidget()
        self._build_placeholders()
        if current is old[0]:
            self._content.setCurrentWidget(self._placeholder_welcome)
        elif current is old[1]:
            self._content.setCurrentWidget(self._placeholder_locked)
        for page in old:
            self._content.removeWidget(page)
            page.deleteLater()

    # --- opt-in auto-update (FIBR-0054 D7/D15) ------------------------------ #
    def _update_supported(self) -> bool:
        """Whether self-update can run on this package: an installer exists AND
        says it can (FIBR-0054 D6/INV-7). Asked of the installer this window
        holds, never re-detected, so an injected one is the one consulted."""
        return self._installer is not None and self._installer.can_self_update()

    def _maybe_check_for_update(self) -> None:
        # Off a supported package (no installer), or opted out, the feature is inert
        # (INV-1/INV-7). One bounded check per launch, on a worker so the network
        # never blocks the UI.
        if not self._update_supported() or not self._update_service.is_enabled():
            return
        worker = UpdateCheckWorker(self._update_service, self)
        worker.found.connect(self._on_update_found)
        # none/failed: stay silent — proceed exactly as if up to date (INV-11).
        worker.none.connect(lambda: None)
        worker.failed.connect(lambda _exc: None)
        worker.finished.connect(worker.deleteLater)
        worker.start()  # its parent, this window, holds it; close drains it

    def _on_update_found(self, info: UpdateInfo) -> None:
        # Hold the offer; show it only once unlocked + idle (D15). The network
        # usually returns AFTER the user has unlocked, so this commonly shows now.
        self._pending_update = info
        self._maybe_show_pending_offer()

    def _maybe_show_pending_offer(self) -> None:
        info = self._pending_update
        # Only when we hold an offer, are unlocked, and no other dialog is up —
        # two app-modals cannot share the single self._dialog slot (D15). Nor
        # once closing: the prompt would keep the process running (FIBR-0574).
        if (
            info is None
            or self._closing
            or not self._unlocked
            or self._dialog is not None
        ):
            return
        self._pending_update = None  # shown at most once per launch (D15)
        self._offered_update = info
        dialog = UpdateDialog(__version__, info.version, info.notes, self)
        dialog.later.connect(self._on_update_later)
        dialog.skip.connect(self._on_update_skip)
        dialog.update_now.connect(self._on_update_now)
        self._open_dialog(dialog, defer=False)

    def _check_for_updates_now(self) -> None:
        # Help → Check for updates: an explicit, on-demand check that gives
        # feedback on EVERY outcome (unlike the silent startup check, INV-11).
        # The click is its own consent, so it runs even if the startup opt-in is
        # off (force=True). A found offer reuses the D15 prompt via
        # _on_update_found (we're unlocked + idle when the menu is used).
        if not self._update_supported():
            QMessageBox.information(
                self,
                self.tr("Check for updates"),
                self.tr(
                    "Automatic updates aren't available for this build of finbreak."
                ),
            )
            return
        # One check at a time: a second click would only ask again and report
        # the same answer twice.
        running = self._manual_check_worker
        if running is not None and shiboken6.isValid(running) and running.isRunning():
            return
        self._manual_check_started_unlocked = self._unlocked
        worker = UpdateCheckWorker(self._update_service, self, force=True)
        worker.found.connect(self._on_update_found)
        worker.none.connect(self._on_manual_check_up_to_date)
        worker.failed.connect(self._on_manual_check_error)
        worker.finished.connect(worker.deleteLater)
        self._manual_check_worker = worker
        worker.start()

    def _manual_check_unwanted(self) -> bool:
        """True when the window is closing (FIBR-0574), or when an idle auto-lock
        fired between the click and the reply, so the answer must not pop over
        the lock screen (FIBR-0216). A check started on the locked screen —
        reachable after Cancel on the unlock dialog, with Help still enabled —
        answers there, since it opened over that screen (FIBR-0394)."""
        return self._closing or (
            self._manual_check_started_unlocked and not self._unlocked
        )

    def _on_manual_check_up_to_date(self) -> None:
        if self._manual_check_unwanted():
            return
        QMessageBox.information(
            self,
            self.tr("Check for updates"),
            self.tr("You're on the latest version ({version}).").format(
                version=__version__
            ),
        )

    def _on_manual_check_error(self, exc: object) -> None:
        # Recorded, not discarded. This signal fires only on a genuine fault, and
        # the exception was dropped on the floor in a module that had no logger at
        # all -- so the one artefact that could explain a failing update check did
        # not exist (FIBR-0327).
        log.warning("manual update check failed: %s", exc)
        # Both manual-check results are silenced by a lock that fired after the
        # click. The check runs on a worker thread, so an idle auto-lock can fire
        # between the click and the reply — and these two were the only update
        # handlers with no guard, popping a box over the lock screen. The offer
        # path guards on `self._dialog is prompt`; these own no dialog of their
        # own, so they compare the lock flag `_lock` clears with its value at the
        # click (FIBR-0216, FIBR-0394).
        if self._manual_check_unwanted():
            return
        QMessageBox.warning(
            self,
            self.tr("Check for updates"),
            self.tr(
                "Couldn't check for updates. Check your internet connection and "
                "try again."
            ),
        )

    def _on_update_later(self) -> None:
        self._teardown_dialog()  # re-ask next launch; nothing persisted (INV-8)

    def _on_update_skip(self) -> None:
        if self._offered_update is not None:
            self._update_service.skip_version(self._offered_update.version)  # INV-8
        self._teardown_dialog()

    def _on_update_now(self) -> None:
        info = self._offered_update
        if info is None:
            return
        # The worker carries THIS prompt: if an auto-lock tears it down before the
        # download finishes, the stale result is dropped (INV-9), even when a
        # second download has its own prompt up by then (FIBR-0550). The dialog
        # is already in its busy state (it entered it on the click). Bound
        # methods, not lambdas, as _worker.start_job asks of every worker slot
        # (FIBR-0498).
        worker = DownloadWorker(self._update_service, info, self, prompt=self._dialog)
        worker.ready.connect(self._on_download_ready)
        worker.failed.connect(self._on_download_failed)
        worker.progress.connect(self._on_download_progress)
        worker.finished.connect(worker.deleteLater)
        self._download_worker = worker
        worker.start()

    def _download_prompt_live(self, prompt: QDialog | None) -> bool:
        """Whether *prompt*, the one a download started from, still holds the
        dialog slot. An auto-lock tears it down mid-download, and then the result
        is dropped (INV-9), as it is once the window is closing (FIBR-0574)."""
        return (
            not self._closing
            and self._dialog is prompt
            and prompt is not None
            and shiboken6.isValid(prompt)
        )

    def _on_download_progress(
        self, received: int, total: int, prompt: QDialog | None
    ) -> None:
        # Same guard as ready/failed: no bar to advance once the prompt is gone
        # (FIBR-0108).
        if self._download_prompt_live(prompt) and isinstance(prompt, UpdateDialog):
            prompt.set_progress(received, total)

    def set_single_instance_guard(self, guard: object | None) -> None:
        """Hand over the FIBR-0189 socket this process owns, so the update relaunch
        can release it. Set by the app entry point; ``None`` in tests and whenever
        the guard could not be taken."""
        self._instance_guard = guard

    def _release_for_relaunch(self) -> None:
        """Free the single-instance socket, THEN wipe the key (INV-6 ordering is
        preserved — the wipe still happens before the relaunch).

        The replacement process probes that socket as it starts. If this process
        were still holding it, the new instance would see a live owner, nudge it,
        and exit — so the update would appear to do nothing at all. That is the
        same shape as the 0.1.2→0.1.3 "closed but didn't reopen" bug, which is why
        the release is explicit here rather than left to process teardown:
        ``apply()`` ends in ``os._exit``, which runs no cleanup handlers.
        """
        guard = getattr(self, "_instance_guard", None)
        if guard is not None:
            guard.close()
        self._service.on_about_to_quit()

    def _on_download_ready(self, path: Path, prompt: QDialog | None) -> None:
        if self._download_prompt_live(prompt) and self._installer is not None:
            # Swap + relaunch; the key is wiped as this process commits to being
            # replaced and before the relaunch (INV-6) — in-process after os.replace
            # on Linux, before the detached swap helper on Windows. apply() does not
            # return.
            # apply() raises UpdateError on an ENOSPC / read-only-dir swap, or a
            # denied helper spawn on Windows. It runs on the GUI thread, so
            # _on_download_failed (which handles the WORKER's signal) never sees
            # it and the exception escaped a Qt slot. FIBR-0054 INV-11 and
            # FIBR-0131 INV-4 both promise an error dialog here.
            try:
                self._installer.apply(path, on_before_exec=self._release_for_relaunch)
            except UpdateError as exc:
                # A file that cannot be deleted must not cost the user the
                # message; a later start sweeps it up (FIBR-0550).
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)
                log.warning("update install failed: %s", exc)
                # Busy, the prompt ignores Esc and its buttons are off, so left
                # up it would lock the user out of the app (FIBR-0550).
                self._teardown_dialog()
                QMessageBox.warning(
                    self,
                    self.tr("Update"),
                    self._install_failure_text(exc),
                )
        else:
            # The prompt was torn down (auto-lock) — drop the verified temp so it
            # doesn't orphan next to the running binary (INV-9).
            with contextlib.suppress(OSError):
                Path(path).unlink(missing_ok=True)

    def _install_failure_text(self, exc: UpdateError) -> str:
        """Why the swap or the download's save failed, in translated words
        chosen by the OS error under the ``UpdateError``. Its own message is
        English — formatting it into a ``tr()`` sentence left half the dialog
        untranslated (FIBR-0394). The raw message goes to the log instead."""
        cause = exc.__cause__
        code = cause.errno if isinstance(cause, OSError) else None
        if code == errno.ENOSPC:
            return self.tr(
                "The update could not be installed because there isn't enough "
                "free disk space where finbreak is kept. finbreak is still on the "
                "current version."
            )
        if code in (errno.EACCES, errno.EPERM, errno.EROFS):
            return self.tr(
                "The update could not be installed because finbreak isn't allowed "
                "to replace its own file — the folder may be read-only or "
                "protected. finbreak is still on the current version."
            )
        return self.tr(
            "The update could not be installed, so finbreak is still on the "
            "current version."
        )

    def _on_download_failed(self, exc: object, prompt: QDialog | None) -> None:
        # Any verify/oversize/timeout/disk failure surfaces here and stays on the
        # current version (INV-11). Mirror _on_download_ready's guard: if an
        # auto-lock tore the busy prompt down mid-download (self._dialog is now
        # the re-opened UnlockDialog), stay silent — destroying that dialog and
        # popping a warning over the lock screen would be a jarring glitch, and
        # INV-11 already holds. Only close + explain when our prompt is still up.
        if not self._download_prompt_live(prompt):
            return
        self._teardown_dialog()
        # The service tells a dropped download from a bad signature; say which,
        # so a flaky connection reads as "try again" and a tampered file raises
        # the alarm (full audit 2026-09-27 row 38).
        if isinstance(exc, UpdateVerificationError):
            text = self.tr(
                "The downloaded update failed its security check and was deleted, "
                "so nothing was installed. The file may have been damaged or "
                "tampered with on the way. You are still on the current version."
            )
        elif isinstance(exc, UpdateDownloadError):
            text = self.tr(
                "The update did not download completely, so nothing was installed. "
                "This is usually a dropped or slow connection; try again later. "
                "You are still on the current version."
            )
        elif isinstance(exc, UpdateError):
            text = self._install_failure_text(exc)  # names a full disk (FIBR-0500)
        else:
            text = self.tr(
                "The update could not be installed. You are still on the "
                "current version."
            )
        QMessageBox.warning(self, self.tr("Update failed"), text)

    def _open_import(self) -> None:
        # Import wants the full content area — it REPLACES the workspace (via
        # _set_live, destroying it: fewer decrypted rows alive, INV-3) and rebuilds
        # it on done (D5). A lock while importing destroys the wizard (it is live).
        widget = ImportWizardWidget(
            self._service,
            amount_prefs=self._amount_prefs,
            datetime_prefs=self._prefs,
        )
        widget.done.connect(self._on_import_done)
        self._set_live(widget)
        self._set_workspace_actions_enabled(False)  # FIBR-0072
        self._status(self.tr("Importing statement…"))

    def _on_import_done(self) -> None:
        # Rebuild a fresh workspace and land on Statements so the just-imported
        # statement is visible; refresh the count (D5/INV-11). Home needs no
        # refresh: the rebuilt HomeView read the vault when it was constructed.
        self._set_workspace_actions_enabled(True)
        workspace = self._build_workspace()
        workspace.setCurrentIndex(_TAB_STATEMENTS)
        if self._home_tab is not None:
            self._refresh_count(self._home_tab.transaction_count())

    def _refresh_after_statement_change(self) -> None:
        # A statement delete/move changed the transaction set — refresh Home + the
        # count even though the Statements tab is current (INV-10/INV-11). Shared by
        # the delete and Change-account handlers (FIBR-0059); a move leaves the
        # total count unchanged, so this is a no-op for it but kept for symmetry.
        if self._home_tab is not None:
            self._home_tab.refresh()
            self._refresh_count(self._home_tab.transaction_count())

    def _on_statement_changed(self, deleted: int) -> None:
        # `changed` carries the batch size (FIBR-0201 INV-18) — reporting the
        # singular after deleting five was the defect. n == 1 keeps today's string
        # byte-for-byte, as `tr("Rejected.")` does on the Transfers tab (D9): "1
        # statement(s) deleted" is the same regression the batch wording exists to
        # avoid. A widened signal into a zero-argument slot raises, so this moved
        # with the signal, in the same change.
        self._refresh_after_statement_change()
        self._status(
            self.tr("Statement deleted")
            if deleted == 1
            else self.tr("%n statements deleted", "", deleted)
        )

    def _on_statement_reassigned(self, unlinked: int) -> None:
        # A Change-account move (FIBR-0059) — its own status message, NOT the
        # delete handler's "Statement deleted". A transfer the move left inside one
        # account was unlinked (INV-12), and the user is told so.
        self._refresh_after_statement_change()
        if unlinked:
            self._status(
                self.tr(
                    "Statement account changed — %n transfer(s) unlinked: both "
                    "sides are now in one account",
                    "",
                    unlinked,
                )
            )
        else:
            self._status(self.tr("Statement account changed"))

    def _open_url(self, url: str) -> None:
        # Hands a page (a funding link) to the OS browser — a user-initiated
        # egress, not an app network call. The app's
        # ONE app-made call is the opt-in update check (FIBR-0054), confined to
        # services/update_fetch.py; opening the browser here is not that.
        QDesktopServices.openUrl(QUrl(url))

    def _about_text(self) -> str:
        # Includes the running version so a user can tell which build they're on
        # (FIBR-0054 dogfooding: the About box previously showed no version).
        # tr() takes a literal; the version is interpolated (coding.md § 5.2).
        return self.tr(
            "finbreak {version}\nA private, offline personal-finance vault."
        ).format(version=__version__)

    def _show_about(self) -> None:
        QMessageBox.about(self, self.tr("About finbreak"), self._about_text())

    # --- window geometry (INV-5/INV-6) -------------------------------------- #
    def _settings(self) -> QSettings:
        return QSettings(str(paths.window_settings_path()), QSettings.Format.IniFormat)

    def _restore_geometry(self) -> int:
        """Apply saved size/position/state; return the saved last-tab index (0 when
        none). Called in __init__, before the window is shown (INV-5). On Wayland
        (FIBR-0060) restore only the SIZE via ``resize()`` — the compositor owns
        placement, so ``restoreGeometry``'s position is ignored and its size is
        unreliable before the first map.

        **Every read here is fail-safe (FIBR-0210).** This runs inside ``__init__``,
        so anything it raises escapes ``app.py``'s ``except VaultStateError`` and the
        app cannot start until the user finds and deletes the INI by hand — on a file
        that is damaged by a truncated sync after power loss, a hand-edit, or a
        downgrade from a version that stored a different type. MEASURED: a key with an
        empty value yields ``''`` (not ``None``), so ``int('')`` raises ValueError;
        a plain string where a ``@ByteArray`` was written makes ``restoreGeometry`` /
        ``restoreState`` raise TypeError. Same defensive posture as ``auth.py``'s
        ``auto_lock_minutes`` and ``UnlockThrottle.load``: a corrupt value is the
        default, never a crash."""
        settings = self._settings()
        if _is_wayland():
            size = settings.value(_KEY_SIZE)
            self.resize(size if isinstance(size, QSize) else _DEFAULT_WINDOW_SIZE)
        else:
            geometry = settings.value(_KEY_GEOMETRY)
            if not _restore_blob(self.restoreGeometry, geometry):
                self.resize(_DEFAULT_WINDOW_SIZE)
        _restore_blob(self.restoreState, settings.value(_KEY_STATE))
        try:
            return int(settings.value(_KEY_LAST_TAB))
        except (TypeError, ValueError):
            return _TAB_HOME  # missing or non-integer → the Home tab

    def _save_geometry(self) -> None:
        settings = self._settings()
        settings.setValue(_KEY_GEOMETRY, self.saveGeometry())
        settings.setValue(_KEY_STATE, self.saveState())
        # Save the bare size too, so the Wayland restore path has a size to apply
        # without decoding the opaque saveGeometry blob (FIBR-0060).
        settings.setValue(_KEY_SIZE, self.size())
        if self._workspace is not None and shiboken6.isValid(self._workspace):
            settings.setValue(_KEY_LAST_TAB, self._workspace.currentIndex())
        settings.sync()

    def closeEvent(self, event: QCloseEvent) -> None:
        # Refused mid-derivation, as Quit is: the app would end with the key
        # still queued for a dialog that never wipes it, and the running
        # DeriveWorker still parented to that dialog (INV-3, FIBR-0546).
        if self._start_dialog_is_deriving():
            event.ignore()
            return
        self._save_geometry()  # persist size/position/state/tab on quit (D7)
        # Before the drain: a worker that ends inside its wait has its result
        # queued for this window, and it arrives after the close (FIBR-0574).
        self._closing = True
        self._drain_update_workers()
        super().closeEvent(event)

    def _drain_update_workers(self) -> None:
        """Stop any in-flight update ``QThread`` before this window is destroyed.

        Every update worker is parented to the window. Destroying a ``QThread``
        that is still running makes Qt print "QThread: Destroyed while thread is
        still running" and **abort the process** — verified here, exit 134 with a
        core dump. Two ordinary routes reach it: the launch check is armed a tick
        after startup and its socket timeout is 30 s, so any quit inside that window
        on a slow network aborts; and clicking **Update now** on a large AppImage
        then closing the window does it deterministically.

        The workers are found as the window's children, not through its
        attributes: a second **Update now** replaces ``_download_worker`` while the
        first download may still run (FIBR-0567).

        Bounded on purpose. A check is a single blocking call, and a download can
        stop only between chunks — we ask, then wait a short while. If a worker
        outlasts that, detaching it from the window is what prevents the abort at
        WINDOW close: an unparented thread is not destroyed by the window's
        destructor. Interpreter teardown would still destroy it, so ``app._finish``
        gives it a grace and then ends the process before teardown (full audit
        2026-09-27, row 28).

        **Detaching needs two things the C++ reasoning does not cover** (both
        FIBR-0327). ``setParent(None)`` hands ownership back to *Python*, and the
        next statement clears the only tracked reference — so the thread became
        garbage-collectable while still running, which is the same destruction the
        detach was avoiding. ``_DETACHED_WORKERS`` is the reference that outlives
        the window. And the worker's signals must be CUT: a download finishing
        after this point would otherwise still reach the window's slot, and that
        slot swaps the binary and hard-exits the process during shutdown.
        """
        direct = Qt.FindChildOption.FindDirectChildrenOnly
        running = [
            w for w in self.findChildren(QThread, options=direct) if w.isRunning()
        ]
        for worker in running:
            worker.requestInterruption()
            worker.quit()
        deadline = QDeadlineTimer(_WORKER_DRAIN_MS)  # shared, so two cost no more
        for worker in running:
            if not worker.wait(deadline):
                # Silence it BEFORE detaching: past this point the window is
                # being destroyed and no result may reach one of its slots.
                # blockSignals rather than disconnect() -- PySide6 has no
                # no-argument disconnect, and blocking covers every signal
                # including ones connected elsewhere.
                worker.blockSignals(True)
                worker.setParent(None)  # outlive the window rather than abort
                detach(worker)  # ... and outlive Python's GC
        self._manual_check_worker = None
        self._download_worker = None

    def _center_window(self) -> None:
        """Center the window on its screen. On X11 / Windows / macOS a plain
        ``move()`` works; on KDE Wayland it dispatches to KWin's scripting API
        (``move()`` is a no-op there). On any other Wayland compositor this is a
        safe no-op — the action is disabled, but ``_reset_layout`` also calls it
        (FIBR-0060)."""
        if _is_wayland():
            if _kde_wayland():
                self._center_kwin()
            return
        screen = self.screen() or QGuiApplication.primaryScreen()
        available = screen.availableGeometry()
        frame = self.frameGeometry()
        frame.moveCenter(available.center())
        self.move(frame.topLeft())

    def _center_kwin(self) -> None:
        """Center under KWin (KDE Plasma) via its scripting D-Bus API — the one
        way to place a window on Wayland (FIBR-0060). Loads a tiny script that
        moves our window (matched by PID) to its work-area centre, then unloads
        it. Best-effort: any failure (no D-Bus / KWin, sandboxed, ImportError)
        leaves the window where it is rather than crashing the slot."""
        try:
            from PySide6.QtDBus import QDBusConnection, QDBusInterface
        except ImportError:
            return
        script = _KWIN_CENTER_JS.replace("__PID__", str(os.getpid()))
        handle: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".js", prefix="finbreak_center_", delete=False
            ) as fh:
                handle = fh.name  # capture before the write, so a failed write
                fh.write(script)  # still cleans the just-created temp file up
            scripting = QDBusInterface(
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting",
                QDBusConnection.sessionBus(),
            )
            if scripting.isValid():
                # loadScript reads the file synchronously (returns a script id),
                # start() runs it, unloadScript() disposes it — so the temp file
                # is safe to delete immediately after.
                scripting.call("loadScript", handle, "finbreak_center")
                scripting.call("start")
                scripting.call("unloadScript", "finbreak_center")
        except OSError as exc:  # no temp dir, a full disk: the window stays put
            log.warning("could not write the KWin centring script: %s", exc)
        finally:
            if handle is not None:
                try:
                    os.unlink(handle)
                except OSError:
                    pass

    def _reset_layout(self) -> None:
        """Resize first, clear LAST — the order is the design (FIBR-0192).

        The resize can re-save the user's old column layout: `transactions_table`
        sets stretchLastSection and every QTreeWidget header has it on by default,
        so resizing the window re-lays-out those sections, emits `sectionResized`,
        and `remember_columns`' handler writes the *pre-reset* layout straight
        back. Clearing afterwards is what erases it.

        `reset_columns` cannot rescue that case either. It puts the live header
        back, but it does NOT leave the INI alone: its `restoreState` emits
        `sortIndicatorChanged`, `remember_columns`' handler runs, and the
        just-restored default is written and `sync()`ed once per view
        (FIBR-0192-qt-facts.md QT-5, corrected 2026-08-02 — this comment
        previously claimed it never writes). Either way the trailing
        `settings.remove("columns")` is what makes the result correct, which is
        why it must come last.

        `self`, not `self._workspace`: the Window menu holding this action needs no
        vault, so `_workspace` may still be None (INV-7)."""
        self.resize(_DEFAULT_WINDOW_SIZE)
        self._center_window()  # a no-op on Wayland; the resize above still applies
        reset_columns(self)  # live headers back to their build-time defaults
        settings = self._settings()
        settings.remove(_KEY_GEOMETRY)
        settings.remove(_KEY_STATE)
        settings.remove(_KEY_SIZE)
        settings.remove("columns")  # the whole group written by remember_columns
        settings.sync()

    # --- content-stack + dialog helpers ------------------------------------- #
    def _set_live(self, widget: QWidget) -> None:
        # Exactly ONE content widget at a time: destroy the current one, then add
        # the new (the old destroy-on-swap pattern) — no hidden data widget survives.
        self._clear_live()
        self._content.addWidget(widget)
        self._live = widget
        self._content.setCurrentWidget(widget)

    def _clear_live(self) -> None:
        if self._live is not None:
            # If the live content is the workspace, drop the tab references too so
            # a rebuild is forced and no stale (deleted) tab is touched.
            if self._live is self._workspace:
                self._workspace = None
                self._home_tab = None
                self._transactions_tab = None
                self._statements_tab = None
                self._accounts_tab = None
                self._categories_tab = None
                self._rules_tab = None
                self._transfers_tab = None
                self._recurring_tab = None
                self._forecast_tab = None
            self._content.removeWidget(self._live)
            _clear_decrypted_rows(self._live)
            self._live.deleteLater()
            self._live = None

    def _open_dialog(self, dialog: QDialog, *, defer: bool = True) -> None:
        # One app-modal per slot, enforced HERE rather than trusted to fifteen
        # callers remembering to tear down first -- forgetting is FP02 finding
        # 10, and it leaves a live modal with nothing holding it (FIBR-0310
        # P12). A no-op for the callers that already do it: the slot is None by
        # the time they arrive.
        if self._dialog is not None and self._dialog is not dialog:
            self._teardown_dialog()
        self._dialog = dialog
        dialog.setModal(True)
        if defer:
            # Show on the first event-loop turn — after run() paints the window —
            # so the dialog opens over an already-painted window, no blank flash.
            QTimer.singleShot(0, self, lambda: self._show_if_pending(dialog))
        else:
            dialog.show()

    def _show_if_pending(self, dialog: QDialog) -> None:
        if shiboken6.isValid(dialog) and self._dialog is dialog:
            dialog.show()

    def _teardown_dialog(self) -> None:
        dialog = self._dialog
        self._dialog = None
        if dialog is not None:
            dialog.hide()  # hide(), not close() — close() would re-emit rejected
            dialog.deleteLater()

    def _set_vault_chrome_enabled(self, enabled: bool) -> None:
        # Window + Help + Donate need no vault and stay enabled; View + the toolbar
        # are vault-dependent (INV-2/INV-4/INV-6c).
        self._toolbar.setEnabled(enabled)
        self._menu_view.setEnabled(enabled)
        # File is disabled ITEM BY ITEM rather than as a whole menu (FIBR-0216).
        # Disabling the menu greys its title, so it cannot be opened at all — and
        # Quit lives in it. On the app's DEFAULT startup surface, the locked screen,
        # that left no menu route to exit, and there was no Ctrl+Q either (a grep for
        # setShortcut/QKeySequence across the app returned nothing). Quit needs no
        # vault, so it stays enabled and the menu stays openable.
        self._set_workspace_actions_enabled(enabled)
        self._action_lock.setEnabled(enabled)

    def _set_workspace_actions_enabled(self, enabled: bool) -> None:
        # The actions that rebuild the workspace, or need it. While the import
        # wizard is live they are off: each would destroy the wizard and the
        # file and column choices in it, unasked (FIBR-0072). Settings is off too:
        # a save changes the amount and timezone prefs the open wizard was built
        # with. Lock stays on — a lock is meant to destroy the wizard.
        for action in (
            self._action_home,
            self._action_transactions,
            self._action_statements,
            self._action_accounts,
            self._action_categories,
            self._action_rules,
            self._action_transfers,
            self._action_recurring,
            self._action_forecast,
            self._action_manual_entry,
            self._action_import,
            self._action_export,
            self._action_settings,
        ):
            action.setEnabled(enabled)
