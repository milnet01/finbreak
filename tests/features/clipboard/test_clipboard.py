"""FIBR-0032 — clipboard copy + auto-clear for sensitive values.

Enforces tests/features/clipboard/spec.md. The ``ClipboardAutoClear`` unit legs
(INV-3/4/7) drive the injected-seam helper against the real
``QGuiApplication.clipboard()`` and clear it on teardown; the UI legs
(INV-1/2/6/8) drive ``TransactionsView`` with a **recording fake** clipboard; the
Settings + service legs (INV-5) drive ``SettingsDialog`` / ``AuthService``. Every
vault lives under ``tmp_path``; no network, no real data.
"""

import pytest
import pytestqt.exceptions
from PySide6.QtCore import QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QClipboard, QGuiApplication
from PySide6.QtWidgets import QApplication, QComboBox, QMenu

from conftest import _PW, _pump_deferred_delete, cell_text
from finbreak.errors import VaultLockedError
from finbreak.repositories.accounts import AccountRepository
from finbreak.repositories.settings import SettingsRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.auth import AuthService
from finbreak.services.categorization import CategorizationService
from finbreak.services.preferences import (
    ALLOWED_CLIPBOARD_CLEAR_SECONDS,
    DEFAULT_CLIPBOARD_CLEAR_SECONDS,
    PreferencesService,
)
from finbreak.services.transactions import TransactionService
from finbreak.ui._clipboard import ClipboardAutoClear
from finbreak.ui.settings import SettingsDialog

pytestmark = pytest.mark.features

_COL_AMOUNT = 1
_COL_DESCRIPTION = 3


# --------------------------------------------------------------------------- #
# Fixtures + helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


@pytest.fixture
def clip(qtbot):
    """The real system clipboard, cleared before and after so no UI test pollutes
    it (spec Exit criteria — helper tests restore/clear the global clipboard)."""
    c = QGuiApplication.clipboard()
    c.clear(QClipboard.Mode.Clipboard)
    yield c
    c.clear(QClipboard.Mode.Clipboard)


class RecordingClipboard(ClipboardAutoClear):
    """A ``ClipboardAutoClear`` subclass that only records what ``copy`` receives —
    so the annotated UI legs stay mypy-clean (the injection param is typed
    ``ClipboardAutoClear | None``) without touching the real clipboard. Skips the
    base ``__init__`` (no QClipboard/timer needed) but stays a real ``QObject``, so
    an injected instance is a valid owner-keeping guard (INV-9)."""

    def __init__(self) -> None:
        QObject.__init__(self)
        self.copied: list[str] = []

    def copy(self, text: str) -> None:
        self.copied.append(text)


def _view(service, clipboard=None):
    from finbreak.ui.transactions import TransactionsView

    return TransactionsView(
        TransactionService(service.vault),
        CategorizationService(service.vault),
        clipboard=clipboard,
    )


def _first_account(service):
    return AccountRepository(service.vault.connection).list_all()[0].id


def _add_txn(service, description, amount=-1000, occurred_on="2026-01-05"):
    return TransactionRepository(service.vault.connection).add(
        _first_account(service), occurred_on, amount, description
    )


def _row_of(view, description):
    for r in range(view._table.model().rowCount()):
        if cell_text(view._table, r, _COL_DESCRIPTION) == description:
            return r
    raise AssertionError(f"no visible row for {description!r}")


# --------------------------------------------------------------------------- #
# INV-1 / INV-6 — the copy affordances exist; no secret action is offered
# --------------------------------------------------------------------------- #
def _stub_menu_class(recorded):
    """A ``QMenu`` subclass whose ``exec`` is non-blocking and records the built menu's
    non-separator action texts. Patched over ``transactions.QMenu`` so a test can
    inspect the live-menu contents (the real ``menu.exec()`` blocks the loop, so the
    project's context-menu pattern otherwise drives the named slots directly)."""

    class _StubMenu(QMenu):
        def exec(self, *args, **kwargs):
            recorded.extend(a.text() for a in self.actions() if not a.isSeparator())
            return None

    return _StubMenu


def test_INV1_context_menu_offers_copy_actions(qtbot, service, monkeypatch):
    import finbreak.ui.transactions as txn_mod

    txn = _add_txn(service, "COFFEE SHOP")
    view = _view(service, RecordingClipboard())
    qtbot.addWidget(view)
    view._select_txn(txn)

    recorded: list[str] = []
    monkeypatch.setattr(txn_mod, "QMenu", _stub_menu_class(recorded))
    view._show_context_menu(QPoint(0, 0))
    # The separator (text "") is presentational grouping, not part of the contract.
    assert recorded == ["Copy amount", "Copy description", "Set category…"]


def test_INV1_no_menu_without_selection(qtbot, service, monkeypatch):
    import finbreak.ui.transactions as txn_mod

    _add_txn(service, "COFFEE SHOP")
    view = _view(service, RecordingClipboard())
    qtbot.addWidget(view)

    recorded: list[str] = []
    monkeypatch.setattr(txn_mod, "QMenu", _stub_menu_class(recorded))
    view._show_context_menu(QPoint(0, 0))  # nothing selected
    assert recorded == [], "the menu early-returns with no row selected"


# --------------------------------------------------------------------------- #
# INV-2 — what gets copied (rendered amount cell text / in-memory description)
# --------------------------------------------------------------------------- #
def test_INV2_copy_amount_pushes_rendered_cell_text(qtbot, service):
    txn = _add_txn(service, "COFFEE SHOP", amount=-123456)
    fake = RecordingClipboard()
    view = _view(service, fake)
    qtbot.addWidget(view)
    view._select_txn(txn)

    row = _row_of(view, "COFFEE SHOP")
    expected = cell_text(view._table, row, _COL_AMOUNT)
    assert expected, "the rendered amount cell is non-empty"
    view._on_copy_amount()
    assert fake.copied == [expected], "copy-amount pushes the WYSIWYG cell text"


def test_INV2_copy_description_pushes_in_memory_description(qtbot, service):
    txn = _add_txn(service, "COFFEE SHOP")
    fake = RecordingClipboard()
    view = _view(service, fake)
    qtbot.addWidget(view)
    view._select_txn(txn)
    view._on_copy_description()
    assert fake.copied == ["COFFEE SHOP"]


def test_INV2_copy_slots_no_selection_write_nothing(qtbot, service):
    _add_txn(service, "COFFEE SHOP")
    fake = RecordingClipboard()
    view = _view(service, fake)
    qtbot.addWidget(view)
    view._on_copy_amount()  # nothing selected
    view._on_copy_description()
    assert fake.copied == [], "no selection -> nothing copied, no raise"


# --------------------------------------------------------------------------- #
# INV-8 — copy is lock-safe (no vault read), with a positive control
# --------------------------------------------------------------------------- #
def test_INV8_copy_is_lock_safe(qtbot, service):
    txn = _add_txn(service, "COFFEE SHOP", amount=-123456)
    fake = RecordingClipboard()
    view = _view(service, fake)
    qtbot.addWidget(view)
    view._select_txn(txn)
    row = _row_of(view, "COFFEE SHOP")
    expected_amount = cell_text(view._table, row, _COL_AMOUNT)

    service.lock()
    # Positive control: a genuine vault read DOES raise in this locked state, so a
    # non-raising copy proves lock-safety rather than an un-locked fixture.
    with pytest.raises(VaultLockedError):
        view._transactions.base_currency()

    view._on_copy_amount()  # must not raise
    view._on_copy_description()  # must not raise
    assert fake.copied == [expected_amount, "COFFEE SHOP"]


# --------------------------------------------------------------------------- #
# INV-3 — auto-clear, guarded (arm + interval, clear-if-ours, real elapse)
# --------------------------------------------------------------------------- #
def test_INV3_copy_arms_timer_with_interval(clip):
    helper = ClipboardAutoClear(clip, seconds_provider=lambda: 30)
    helper.copy("secret")
    assert clip.text() == "secret"
    assert helper._timer.isActive()
    assert helper._timer.interval() == 30_000


def test_INV3_clear_if_ours_clears_unchanged(clip):
    helper = ClipboardAutoClear(clip, seconds_provider=lambda: 30)
    helper.copy("secret")
    helper.clear_if_ours()
    assert clip.text() == "", "an unchanged clipboard is wiped on timeout"


def test_INV3_clear_if_ours_leaves_changed(clip):
    helper = ClipboardAutoClear(clip, seconds_provider=lambda: 30)
    helper.copy("secret")
    clip.setText("user copied this since")
    helper.clear_if_ours()
    assert clip.text() == "user copied this since", "a changed clipboard is left alone"


def test_INV3_real_elapse_auto_clears(qtbot, clip):
    """The timeout -> clear_if_ours wiring actually fires and wipes our value — a
    mis-wired connection would pass every other leg yet never auto-clear."""
    helper = ClipboardAutoClear(clip, seconds_provider=lambda: 1)
    helper.copy("secret")
    with qtbot.waitSignal(helper._timer.timeout, timeout=30_000):
        pass
    qtbot.waitUntil(lambda: clip.text() == "", timeout=30_000)


# --------------------------------------------------------------------------- #
# INV-4 — configurable + "Never" (live-per-copy provider; 0 arms no timer)
# --------------------------------------------------------------------------- #
def test_INV4_provider_read_live_per_copy(clip):
    seconds = 10
    helper = ClipboardAutoClear(clip, seconds_provider=lambda: seconds)
    helper.copy("a")
    assert helper._timer.interval() == 10_000
    seconds = 30  # a mid-session Settings change
    helper.copy("b")
    assert helper._timer.interval() == 30_000, "the provider is re-read each copy"


def test_INV4_a_locked_vault_provider_still_arms_the_default_clear(qtbot, clip):
    """The main window's provider reads the vault, so after a lock it raises. The
    copy must still land under a clear at the default timeout — a copy that
    raised after writing left the value on the clipboard for good (FIBR-0497)."""

    def locked() -> int:
        raise VaultLockedError()

    helper = ClipboardAutoClear(clip, seconds_provider=locked)
    helper.copy("secret")
    assert clip.text() == "secret"
    assert helper._timer.isActive(), "a clear is armed although the provider raised"
    assert helper._timer.interval() == DEFAULT_CLIPBOARD_CLEAR_SECONDS * 1000
    helper._timer.start(0)  # fire it now; the interval is checked above
    qtbot.waitUntil(lambda: clip.text() == "", timeout=30_000)


def test_INV4_never_arms_no_timer(clip):
    helper = ClipboardAutoClear(clip, seconds_provider=lambda: 0)
    helper.copy("secret")
    assert clip.text() == "secret", "0 == Never still copies the value"
    assert not helper._timer.isActive(), "no clear timer is armed at Never"


# --------------------------------------------------------------------------- #
# INV-7 — clipboard mode only (Selection buffer untouched) + source backstop
# --------------------------------------------------------------------------- #
def test_INV7_selection_buffer_untouched(clip):
    if not clip.supportsSelection():
        pytest.skip("no X11 Selection buffer on this platform (offscreen CI)")
    clip.setText("sentinel", QClipboard.Mode.Selection)
    helper = ClipboardAutoClear(clip, seconds_provider=lambda: 30)
    helper.copy("secret")
    helper.clear_if_ours()
    assert clip.text(QClipboard.Mode.Selection) == "sentinel", (
        "the middle-click Selection buffer is never written or cleared (D6)"
    )


class _ModeRecordingClipboard:
    """A stand-in ``QClipboard`` that records the MODE of every write, read and
    clear. Offscreen has no Selection buffer, so the real-clipboard leg above
    skips in the gate; this one runs everywhere and sees a mode passed in any
    form, including one held in a variable."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, QClipboard.Mode]] = []
        self._held: dict[QClipboard.Mode, str] = {}

    def setText(self, text, mode=QClipboard.Mode.Clipboard):
        self.calls.append(("setText", mode))
        self._held[mode] = text

    def text(self, mode=QClipboard.Mode.Clipboard):
        self.calls.append(("text", mode))
        return self._held.get(mode, "")

    def clear(self, mode=QClipboard.Mode.Clipboard):
        self.calls.append(("clear", mode))
        self._held.pop(mode, None)


def test_INV7_copy_and_clear_use_the_clipboard_mode_only():
    board = _ModeRecordingClipboard()
    helper = ClipboardAutoClear(board, seconds_provider=lambda: 30)  # type: ignore[arg-type]
    helper.copy("secret")
    helper.clear_if_ours()

    ops = [op for op, _mode in board.calls]
    assert "setText" in ops, (
        f"precondition: the copy must write.\n  actual calls: {board.calls}"
    )
    clipboard_mode = QClipboard.Mode.Clipboard
    stray = [(op, mode) for op, mode in board.calls if mode != clipboard_mode]
    assert not stray, (
        "the copy or clear touched a buffer other than the default Clipboard "
        "(D6: the X11 Selection buffer is never written or cleared).\n"
        f"  actual: {stray}"
    )
    # Last, so a Selection write is reported as that and not as a missing clear;
    # without a clear, its mode was never checked.
    assert "clear" in ops, (
        f"the clear must have run for its mode to be checked.\n  calls: {board.calls}"
    )


def test_INV7_source_never_references_selection():
    """CI-gated backstop: no module in the package names the Selection mode.

    Every module, not ``_clipboard.py`` alone: a caller holding the system
    clipboard could write the Selection buffer itself. Parsed, so a comment
    using the word "Selection" is not a hit and ``QClipboard.Mode.Selection``
    and ``QClipboard.Selection`` both are."""
    import ast
    from pathlib import Path

    import finbreak

    package = Path(finbreak.__file__).parent
    modules = sorted(package.rglob("*.py"))
    assert any(path.name == "_clipboard.py" for path in modules), (
        "precondition: the walk must reach the clipboard helper"
    )
    hits = [
        f"{path.relative_to(package)}:{node.lineno}"
        for path in modules
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == "Selection"
    ]
    assert not hits, f"QClipboard.Selection is named in the package (D6): {hits}"


# --------------------------------------------------------------------------- #
# INV-5 — AuthService getter/setter (the clauses the combo can't reach)
# --------------------------------------------------------------------------- #
def test_INV5_getter_default_when_absent(service):
    assert (
        PreferencesService(service.vault).clipboard_clear_seconds()
        == DEFAULT_CLIPBOARD_CLEAR_SECONDS
        == 30
    )


def test_INV5_getter_reads_stored_valid(service):
    SettingsRepository(service.vault.connection).set("clipboard_clear_seconds", "10")
    assert PreferencesService(service.vault).clipboard_clear_seconds() == 10


def test_INV5_getter_non_int_falls_back(service):
    SettingsRepository(service.vault.connection).set("clipboard_clear_seconds", "abc")
    assert PreferencesService(service.vault).clipboard_clear_seconds() == 30


def test_INV5_getter_out_of_set_falls_back(service):
    SettingsRepository(service.vault.connection).set("clipboard_clear_seconds", "99")
    assert PreferencesService(service.vault).clipboard_clear_seconds() == 30


def test_INV5_setter_rejects_out_of_set(service):
    before = PreferencesService(service.vault).clipboard_clear_seconds()
    with pytest.raises(ValueError):
        PreferencesService(service.vault).set_clipboard_clear_seconds(
            99
        )  # not in ALLOWED
    row = SettingsRepository(service.vault.connection).get("clipboard_clear_seconds")
    assert row is None, "no write on a rejected value"
    assert PreferencesService(service.vault).clipboard_clear_seconds() == before


def test_INV5_setter_persists_valid(service):
    PreferencesService(service.vault).set_clipboard_clear_seconds(60)
    assert PreferencesService(service.vault).clipboard_clear_seconds() == 60


# --------------------------------------------------------------------------- #
# INV-5 — the SettingsDialog combo (preselect, allowed set, Save persists)
# --------------------------------------------------------------------------- #
def _clip_combo(dialog):
    combo = dialog.findChild(QComboBox, "settings_clipboard_clear")
    assert combo is not None
    return combo


def test_INV5_settings_combo_preselects_stored(qtbot, service):
    PreferencesService(service.vault).set_clipboard_clear_seconds(60)
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    assert _clip_combo(dialog).currentData() == 60


def test_INV5_settings_combo_offers_allowed(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    combo = _clip_combo(dialog)
    assert {combo.itemData(i) for i in range(combo.count())} == set(
        ALLOWED_CLIPBOARD_CLEAR_SECONDS
    )


def test_INV5_settings_save_persists(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    combo = _clip_combo(dialog)
    combo.setCurrentIndex(combo.findData(10))
    dialog._on_save()
    assert PreferencesService(service.vault).clipboard_clear_seconds() == 10


# --------------------------------------------------------------------------- #
# INV-9 — the armed clear survives the lock that destroys the view
# --------------------------------------------------------------------------- #
def test_INV9_an_armed_clear_survives_the_lock_that_destroys_the_view(
    qtbot, service, clip
):
    """FIBR-0316 — the third site of the FIBR-0310 R1 rule.

    ``TransactionsView`` re-parented its guard to itself, so the guard's
    single-shot clear timer was a Qt child of the view. ``MainWindow._lock``
    step 3 ``deleteLater()``s the whole workspace, which destroyed the view and
    the pending timer with it -- so a copy made inside the clear window and
    then followed by a lock stayed on the clipboard for good. What the user
    copied is exactly what a lock should not strand.

    This drives the real shell -- the real guard the shell injects, the real
    lock, and a real wait -- because the defect lives in who OWNS the guard,
    which a directly-built view cannot show. It asserts the clipboard, not the
    guard's parent: re-parenting is the current cause, not the contract.

    Not lifecycle-clear, which the spec's Out of scope still defers: the
    armed timer is left to fire on its own schedule, it is simply no longer
    destroyed first.
    """
    import gc

    import shiboken6

    from conftest import _pump_deferred_delete
    from finbreak.ui.main_window import MainWindow

    _add_txn(service, "Groceries")
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()

    view = window._transactions_tab
    assert view is not None, (
        "precondition: the shell must have built the transactions tab, or "
        "there is no view to copy from and none to destroy."
    )
    view._table.selectRow(_row_of(view, "Groceries"))
    view._on_copy_description()
    assert clip.text() == "Groceries", (
        "precondition: Copy must put the description on the clipboard, or "
        "the clearing this leg asserts has nothing to clear.\n"
        "  expected: 'Groceries'\n"
        f"  actual:   {clip.text()!r}"
    )
    # The settings floor is 10s, too long to wait: shorten the armed timer of
    # the guard the view really uses. No name is bound to it, so nothing here
    # keeps it alive past the lock.
    assert view._clipboard._timer.isActive(), "precondition: a clear is armed"
    view._clipboard._timer.start(20)

    window._lock()
    _pump_deferred_delete()
    assert not shiboken6.isValid(view), (
        "precondition: the lock must actually destroy the view before the "
        "clear is due -- that destruction is what kills the timer when the "
        "guard is parented to the view, so a leg that leaves the view alive "
        "cannot see the defect.\n"
        "  expected: a deleted view"
    )

    # Drop the last Python reference to the dead view and collect. Without this
    # the leg cannot tell a guard OWNED by something long-lived from one owned
    # by nothing at all: an unparented guard outlives the lock only while the
    # destroyed view's wrapper still holds it, which is GC timing rather than
    # ownership. A real session collects eventually, so the guard must have an
    # owner that outlives the workspace -- measured: unparented, the clear is
    # lost here.
    del view
    gc.collect()
    _pump_deferred_delete()

    try:
        qtbot.waitUntil(lambda: clip.text() == "", timeout=30_000)
    except pytestqt.exceptions.TimeoutError:
        pass
    assert clip.text() == "", (
        "the armed clear did not survive the lock: its timer went with the "
        "view -- parented to it, or owned by nothing that outlasts it -- so "
        "the copied transaction description is still on the clipboard after "
        "the lock (FIBR-0316; FIBR-0310 R1 at the transactions site).\n"
        "  expected: '' (cleared)\n"
        f"  actual:   {clip.text()!r}"
    )


def test_FIBR0506_the_menu_works_and_is_freed_on_close(qtbot, service):
    """The menu was a child of the view and never freed, so each right-click
    left one behind. Runs the real menu: its action must still fire."""
    clipboard = RecordingClipboard()
    txn = _add_txn(service, "COFFEE SHOP")
    view = _view(service, clipboard)
    qtbot.addWidget(view)
    view.show()
    view._select_txn(txn)

    def choose_copy_description() -> None:
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        menu.setActiveAction(menu.actions()[1])
        qtbot.keyClick(menu, Qt.Key.Key_Return)

    QTimer.singleShot(0, choose_copy_description)
    view._show_context_menu(QPoint(0, 0))

    assert clipboard.copied == ["COFFEE SHOP"]
    _pump_deferred_delete()
    assert view.findChildren(QMenu) == []
