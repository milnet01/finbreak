"""Shared pytest setup + cross-suite vault fixtures.

Force Qt's offscreen platform before any QApplication is created, so the
GUI-touching tests run on a headless CI runner with no display. Set at import
time — pytest imports conftest before collecting tests or creating the
pytest-qt `qapp`.

Also hosts the raw **v1-vault** builder + keyed-reopen helper shared by the
accounts (FIBR-0005) and categories (FIBR-0006) migration suites: a v1 vault is
the upgrade-path fixture, and `Vault.create()` can no longer produce one (it now
migrates a fresh vault straight to the latest schema). Kept here as the single
copy (coding.md § 1.3 — a second call-site is the trigger).
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt":
    # Qt's offscreen platform finds no fonts on Windows, and draws no text at all.
    os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ["WINDIR"], "Fonts"))

import json
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PySide6.QtCore import QLocale, QStandardPaths
from PySide6.QtWidgets import QDialog, QTableView, QWidget
from sqlcipher3 import dbapi2

from finbreak import migrations
from finbreak.crypto import KEY_LEN, SALT_LEN, derive_key
from finbreak.migrations import (
    _migrate_to_v2,
    _migrate_to_v3,
    _migrate_to_v4,
    _migrate_to_v5,
    _migrate_to_v6,
    _migrate_to_v7,
    _migrate_to_v8,
    _migrate_to_v9,
    run_migrations,
)
from finbreak.models import FORMAT_VERSION, KdfParams
from finbreak.services.auth import (
    ARGON2_MEMORY_KIB,
    ARGON2_PARALLELISM,
    ARGON2_TIME_COST,
)
from finbreak.ui import language

# Keep the whole session out of the user's real data directory (full audit
# 2026-09-27, rows 1-3). Every per-user file the app writes resolves through
# paths.data_dir() -> QStandardPaths.AppDataLocation, and test mode moves that
# to Qt's test location for THIS process only. A test that loses its per-test
# redirect -- a monkeypatch.undo(), an unstubbed run() -- then lands there, not
# in ~/.local/share/finbreak where the live vault is. Process-local on purpose:
# redirecting XDG_* instead would also move podman's storage under the
# build-smoke test's subprocesses. Locked by tests/test_test_isolation.py.
QStandardPaths.setTestModeEnabled(True)

# One number format whatever the machine's region: a test reads "R 500.00", and
# South Africa writes "R 500,00".
QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))

# For a test of a shell script, a file mode, a directory flush or the AppImage
# updater, none of which Windows has.
posix_only = pytest.mark.skipif(os.name != "posix", reason="tests a POSIX-only path")

# What a git hook sets to point git at its own repository. The pre-push hook runs
# this suite, and a test's sandbox git would otherwise write into the real one.
REPO_LOCATING_GIT = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
for _name in REPO_LOCATING_GIT:
    os.environ.pop(_name, None)

_CIPHER_DEFAULTS = (
    "kdf_iter",
    "kdf_algorithm",
    "hmac_algorithm",
    "use_hmac",
    "page_size",
)


def run_migrations_to(conn: dbapi2.Connection, version: int) -> None:
    """Upgrade as a build whose latest schema is ``version`` would, so a migration
    test asserts its own step and a later one costs it no edit."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(migrations, "LATEST_SCHEMA_VERSION", version)
        run_migrations(conn)


def read_cipher_defaults() -> dict[str, str]:
    """The process-wide settings ``cipher_default_compatibility`` moves. The level
    itself cannot be read back; these can."""
    conn = dbapi2.connect(":memory:")
    try:
        conn.execute("PRAGMA key = 'x'")
        return {
            name: conn.execute(f"PRAGMA cipher_default_{name}").fetchone()[0]
            for name in _CIPHER_DEFAULTS
        }
    finally:
        conn.close()


@contextmanager
def default_cipher_level(level: int) -> Iterator[None]:
    """Move the process-wide cipher default for one block, then put back what was
    there: every later connection in the process takes it."""
    before = read_cipher_defaults()
    conn = dbapi2.connect(":memory:")
    try:
        conn.execute(f"PRAGMA cipher_default_compatibility = {level}")
        yield
    finally:
        for name, value in before.items():
            conn.execute(f"PRAGMA cipher_default_{name} = {value}")
        conn.close()


# The test master password, shared by every migration/vault fixture.
_PW = b"correct horse battery staple"


@pytest.fixture
def paths(tmp_path) -> tuple[Path, Path]:
    """The ``(vault, sidecar)`` path pair every suite builds an ``AuthService`` /
    ``Vault`` from — was copy-pasted into ~11 feature suites (FIBR-0062)."""
    return tmp_path / "vault.db", tmp_path / "vault.kdf.json"


class StandInVault:
    """A minimal ``Vault`` stand-in exposing only ``.connection``, so a service can
    be driven against a wedged connection in the atomicity/rollback tests — was
    re-declared in the import + statements suites (FIBR-0062)."""

    def __init__(self, connection: dbapi2.Connection):
        self._connection = connection

    @property
    def connection(self) -> dbapi2.Connection:
        return self._connection


def _acct(service) -> int:
    """The seeded/first account's id — the ``account_id`` the import + statement
    suites stamp fixtures onto. Was copy-pasted into 5 suites (FIBR-0062)."""
    from finbreak.services.accounts import AccountService

    return AccountService(service.vault).list_accounts()[0].id


def wait_for_pdf_read(qtbot, wizard) -> None:
    """Wait out the import wizard's PDF read, which runs on a worker thread
    (FIBR-0104). Returns at once when no read was started."""
    qtbot.waitUntil(lambda: wizard._pdf_worker is None, timeout=30_000)


def import_again(wizard) -> None:
    """Answer "Import again" on the wizard's already-imported question, which a
    second pick of the same file now shows before anything else (FIBR-0088)."""
    from PySide6.QtWidgets import QMessageBox

    box = wizard.findChild(QMessageBox, "already_imported_check")
    assert box is not None and box.isVisible(), "no already-imported question"
    for button in box.buttons():
        if box.buttonRole(button) == QMessageBox.ButtonRole.AcceptRole:
            button.click()
            return
    raise AssertionError("the question has no Import again button")


def _pump_deferred_delete() -> None:
    """Flush a same-level ``deleteLater()``: a bare ``processEvents()`` does not
    reliably do it, but ``sendPostedEvents`` with ``DeferredDelete`` does (INV-4a).
    Was copy-pasted into 3 GUI suites (FIBR-0062)."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def freeze_now(monkeypatch, module) -> None:
    """Stop the clock ``module`` reads, so a one-second backoff cannot run out
    while a loaded machine works through an Argon2id run (FIBR-0551)."""
    frozen = datetime.now(UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen

    monkeypatch.setattr(module, "datetime", FrozenDatetime)


def cell_text(table: QTableView, row: int, column: int) -> str:
    """One table cell's text, failing if the cell holds no text. Never returns
    "" for a missing cell: that would let an assertion on the text pass against
    a table that rendered nothing (FIBR-0331). Reads through the model, so a
    ``QTableWidget`` and the Transactions ``QTableView`` (FIBR-0097) both work."""
    text = table.model().index(row, column).data()
    assert text is not None, f"no cell at row {row}, column {column}"
    return str(text)


def raising_conn(real, trigger: str, message: str, *, on: str = "execute"):
    """A connection proxy that raises ``RuntimeError(message)`` when ``trigger``
    appears in the SQL of an ``on`` call (``"execute"`` or ``"executemany"``) and
    delegates every other attribute to ``real``. The shared atomicity-rollback
    wedge — was a bespoke ``_FailAt*`` class per test (FIBR-0062)."""

    class _Raising:
        def __getattr__(self, name):
            return getattr(real, name)

    proxy = _Raising()

    def _guard(sql, *a, **k):
        if trigger in sql:
            raise RuntimeError(message)
        return getattr(real, on)(sql, *a, **k)

    setattr(proxy, on, _guard)
    return proxy


@pytest.fixture(autouse=True)
def window_ini(tmp_path, monkeypatch):
    """Redirect the window-geometry INI to tmp for EVERY test so no UI test writes
    to the real per-user data dir (``~/.local/share/finbreak/window.ini``).

    Autouse + suite-wide: ``MainWindow`` reads/writes ``paths.window_settings_path()``
    on construct + close, so any test that builds a ``MainWindow`` would otherwise
    pollute the real data dir (and read stale host geometry — a non-deterministic
    ``_initial_tab``). The settings + statements suites each carried a private copy
    of this fixture; app_shell + vault did not, and leaked. Promoted here so every
    suite is isolated automatically. Returns the path for tests that read the INI.
    """
    ini = tmp_path / "window.ini"
    monkeypatch.setattr("finbreak.paths.window_settings_path", lambda: ini)
    return ini


@pytest.fixture(autouse=True)
def _close_leftover_windows():
    """Close and delete every top-level widget a test left alive.

    A test that builds a window without handing it to ``qtbot.addWidget`` leaves
    it in the shared QApplication for every later test on that process. Applying
    a theme re-polishes every live widget, so the theme suite's cost grew with
    whatever ran before it: 0 to 4,070 live widgets measured at the same test
    across parallel runs, and a 60-second stall under load. Runs after qtbot's
    own teardown (autouse fixtures are set up first, so they finish last).
    """
    yield
    from PySide6.QtCore import QEvent, QThread
    from PySide6.QtWidgets import QApplication

    if not isinstance(QApplication.instance(), QApplication):
        return
    for widget in QApplication.topLevelWidgets():
        # Deleting a window that owns a running QThread aborts the process
        # (FIBR-0374), so let any worker it still holds finish first.
        for thread in widget.findChildren(QThread):
            thread.wait()
        widget.close()
        widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


_HELD_WIDGETS = pytest.StashKey[list[QWidget]]()


@pytest.fixture
def qtbot(qtbot, request):
    """pytest-qt's ``qtbot``, holding every added widget until teardown.

    It keeps weak references only, and runs the event loop once more after the
    test's own variables are gone. A page whose last reference is then a
    pop-up's slot dies while that pop-up is being destroyed, and deletes it a
    second time: a crash (FIBR-0426). In the app a parent widget owns the page.
    """
    held = request.node.stash.setdefault(_HELD_WIDGETS, [])
    add = qtbot.addWidget

    def add_and_hold(widget, **kwargs):
        held.append(widget)
        add(widget, **kwargs)

    qtbot.addWidget = add_and_hold
    return qtbot


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    """Let go before pytest-qt closes what is left, which it cannot do to a page
    the test itself destroyed."""
    item.stash.get(_HELD_WIDGETS, []).clear()
    return (yield)


@pytest.fixture(autouse=True)
def _no_held_input_after_the_test():
    """Fail the test that leaves a modifier key or mouse button "held".

    Qt keeps the modifiers and buttons of the last input event it saw, so a
    QTest click carrying Shift leaves every later test on that process running
    with Shift down — and a `selectRow` there extends a selection instead of
    moving it. The victim fails, not the culprit, and only where xdist happens
    to put the two on one worker: green locally, red on GitHub (f880f52).
    Checking after every test makes the culprit fail, on every machine.
    """
    yield
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication

    if QGuiApplication.instance() is None:
        return
    modifiers = QGuiApplication.keyboardModifiers()
    buttons = QGuiApplication.mouseButtons()
    assert modifiers == Qt.KeyboardModifier.NoModifier, (
        f"this test left {modifiers!r} held for the next test on this process; "
        "end with an input event carrying no modifier"
    )
    assert buttons == Qt.MouseButton.NoButton, (
        f"this test left {buttons!r} pressed for the next test on this process"
    )


@pytest.fixture
def app_run_isolation(qapp):
    """Undo what ``finbreak.app.run()`` does to the process before it returns.

    ``run()`` installs a ``sys.excepthook`` that opens a modal dialog, renames the
    shared QApplication, sets its desktop file name and layout direction, and
    parents a live ``ThemeController`` and ``LanguageController`` to it, the
    second with its translators installed. A test driving the real ``run()``
    left all of that behind, so later tests ran themed, under another name, and
    with a hook that blocks an offscreen run (full audit 2026-09-27, rows 2-3).
    """
    import logging
    import sys

    from PySide6.QtGui import QGuiApplication

    from finbreak.ui import language
    from finbreak.ui.theme import ThemeController

    finbreak_logger = logging.getLogger("finbreak")
    handlers = list(finbreak_logger.handlers)
    level = finbreak_logger.level
    hook = sys.excepthook
    name = qapp.applicationName()
    desktop = QGuiApplication.desktopFileName()
    direction = qapp.layoutDirection()
    icon = qapp.windowIcon()
    before = set(qapp.findChildren(ThemeController))
    languages = set(qapp.findChildren(language.LanguageController))
    active = language._active
    yield
    sys.excepthook = hook
    qapp.setApplicationName(name)
    QGuiApplication.setDesktopFileName(desktop)
    qapp.setLayoutDirection(direction)
    qapp.setWindowIcon(icon)
    for controller in set(qapp.findChildren(ThemeController)) - before:
        controller.setParent(None)
        controller.deleteLater()
    for speaker in set(qapp.findChildren(language.LanguageController)) - languages:
        speaker._uninstall()
        speaker.setParent(None)
        speaker.deleteLater()
    language._active = active
    # run() installs the log file (FIBR-0410); a handler left behind would keep
    # writing every later test's records into this test's data folder.
    for handler in set(finbreak_logger.handlers) - set(handlers):
        finbreak_logger.removeHandler(handler)
        handler.close()
    finbreak_logger.setLevel(level)


@pytest.fixture(autouse=True)
def _neutralise_category_library(request, monkeypatch):
    """Neutralise the built-in category library for EVERY test by default (FIBR-0139):
    replace ``category_library.load_library`` with ``lambda: []`` so no suite is coupled
    to the shipped file's contents (a synthetic description that happens to contain a
    real library substring — e.g. ``"pick n pay"`` in the transactions_tab suite — would
    else perturb category assertions once the library defaults ON).

    **Marker-gated opt-out:** a test marked ``@pytest.mark.real_library`` is left
    un-neutralised, so the file-layer fail-safe leg drives the GENUINE ``load_library``
    (which the ``lambda`` — having no ``.cache_clear`` — would break, and whose real
    ``OSError`` / ``UnicodeDecodeError`` branches would never run: a vacuous green).
    The ``category_library`` suite opts back IN to a fixture library by monkeypatching
    ``load_library`` **in the test body** (after this autouse patch, so
    last-write-wins)."""
    if request.node.get_closest_marker("real_library"):
        return
    monkeypatch.setattr("finbreak.category_library.load_library", lambda: [])


class _CallLog(list):
    """A list of the dialog-shown flags (``True`` per construction) that ALSO records
    the ``parent_names`` breadcrumb map the last dialog was built with (FIBR-0154
    INV-4 per-site threading). A plain ``list`` can't carry an attribute; this
    subclass can — and ``== [True]`` / ``== []`` still hold for the FIBR-0010 offer
    tests, since list equality only compares elements."""

    parent_names: object = None


class PickerStub(QDialog):
    """Real QDialog stand-in for CategoryPickerDialog: auto-accepts (or rejects) on
    show() so the async ``_apply_category`` slot runs synchronously through
    ``show_modal``'s real setModal/accepted/finished wiring (FIBR-0065 INV-5). Shared
    by the categorisation + transactions_tab suites (FIBR-0012 relocated the
    set-category flow to the Transactions tab). Accepts + captures the FIBR-0154
    ``parent_names`` breadcrumb map so the real constructor's new kwarg never
    ``TypeError``s the stub."""

    def __init__(self, parent, selected_id, accept, parent_names=None):
        super().__init__(parent)
        self._selected_id = selected_id
        self._accept = accept
        self._parent_names = parent_names

    def show(self):
        super().show()
        self.accept() if self._accept else self.reject()

    def selected_category_id(self):
        return self._selected_id


class RuleStub(QDialog):
    """Real QDialog stand-in for RuleEditDialog (same auto-drive as ``PickerStub``).
    Shared by the categorisation (Rules tab) + transactions_tab (learn) suites. Also
    accepts + captures the FIBR-0154 ``parent_names`` breadcrumb map."""

    def __init__(self, parent, pattern, category_id, accept, parent_names=None):
        super().__init__(parent)
        self._pattern = pattern
        self._category_id = category_id
        self._accept = accept
        self._parent_names = parent_names

    def show(self):
        super().show()
        self.accept() if self._accept else self.reject()

    def pattern(self):
        return self._pattern

    def selected_category_id(self):
        return self._category_id


@pytest.fixture
def translate_one(qapp):
    """Install stand-in translations: ``translate_one(context, source, text)``
    makes ``tr(source)`` in ``context`` return ``text``. A test then proves a
    display string goes through ONE ``tr()`` template, by giving that template a
    reordered translation. Every catalog is removed at teardown."""
    from PySide6.QtCore import QTranslator

    installed = []

    def install(context: str, source: str, translation: str) -> None:
        class _One(QTranslator):
            def translate(self, ctx, src, disambiguation=None, n=-1):
                # None, not "": Qt takes an empty string as a translation and
                # would blank every other label in the app.
                return translation if (ctx, src) == (context, source) else None

        catalog = _One()
        qapp.installTranslator(catalog)
        installed.append(catalog)

    yield install
    for catalog in installed:
        qapp.removeTranslator(catalog)


def stub_picker(monkeypatch, ui_mod, selected_id, accept=True):
    """Patch ``ui_mod.CategoryPickerDialog`` with an auto-driven ``PickerStub``.
    Returns a ``_CallLog`` whose ``.parent_names`` captures the map the dialog was
    constructed with — a site that forgets to thread it leaves ``None`` (FIBR-0154
    INV-4 per-site threading)."""
    log = _CallLog()

    def factory(leaves, current, parent=None, parent_names=None):
        log.append(True)
        log.parent_names = parent_names
        return PickerStub(parent, selected_id, accept, parent_names)

    monkeypatch.setattr(ui_mod, "CategoryPickerDialog", factory)
    return log


def spy_learning(monkeypatch, ui_mod, *, accept, ret_pattern="", ret_cat=None):
    """Patch ``ui_mod.RuleEditDialog`` with a ``RuleStub`` and return a ``_CallLog``,
    so a test can assert whether the learn-a-rule offer was shown (``== [True]`` /
    ``== []``) AND — via ``.parent_names`` — that the FIBR-0154 breadcrumb map was
    threaded in (INV-4). ``description`` / ``category_id`` gain defaults so the same
    factory covers both the Transactions learn-offer (positional) and the Rules
    Add/Edit sites (``parent`` + ``parent_names`` by keyword)."""
    calls = _CallLog()

    def factory(
        leaves, description="", category_id=None, parent=None, parent_names=None
    ):
        calls.append(True)
        calls.parent_names = parent_names
        return RuleStub(parent, ret_pattern, ret_cat, accept, parent_names)

    monkeypatch.setattr(ui_mod, "RuleEditDialog", factory)
    return calls


def _params(salt: bytes) -> KdfParams:
    return KdfParams(
        format_version=FORMAT_VERSION,
        memory_kib=ARGON2_MEMORY_KIB,
        time_cost=ARGON2_TIME_COST,
        parallelism=ARGON2_PARALLELISM,
        key_len=KEY_LEN,
        salt_len=SALT_LEN,
        salt=salt,
    )


def keyed_connection(vault_path: Path, salt: bytes) -> dbapi2.Connection:
    """Reopen a raw keyed SQLCipher connection on an existing vault file (the
    reopen a migration test needs after ``build_v1_vault`` closes its own)."""
    key = derive_key(bytearray(_PW), salt, _params(salt))
    conn = dbapi2.connect(str(vault_path))
    conn.execute(f"PRAGMA key = \"x'{bytes(key).hex()}'\"")
    return conn


def build_v1_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """Write a raw FIBR-0004-shape v1 vault (schema_version=1, account-less
    transactions) + its sidecar, WITHOUT Vault.create() (which now migrates to
    the latest schema). The migration-suite upgrade-path fixture. Closes its own
    connection — a caller needing one reopens via ``keyed_connection``."""
    params = _params(salt)
    key = derive_key(bytearray(_PW), salt, params)
    os.close(os.open(vault_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    conn = dbapi2.connect(str(vault_path))
    conn.execute(f"PRAGMA key = \"x'{bytes(key).hex()}'\"")
    conn.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version(version) VALUES (1)")
    conn.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO settings(key, value) VALUES ('base_currency', 'ZAR')")
    conn.execute("INSERT INTO settings(key, value) VALUES ('minor_unit_exponent', '2')")
    conn.execute(
        "CREATE TABLE transactions(id INTEGER PRIMARY KEY, occurred_on TEXT NOT "
        "NULL, amount_minor INTEGER NOT NULL, description TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    for occurred_on, amount_minor, description in rows:
        conn.execute(
            "INSERT INTO transactions(occurred_on, amount_minor, description, "
            "created_at) VALUES (?, ?, ?, ?)",
            (occurred_on, amount_minor, description, "2026-01-01T00:00:00+00:00"),
        )
    conn.commit()
    conn.close()
    payload = json.dumps(params.to_sidecar_dict(), indent=2)
    fd = os.open(sidecar_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(payload)


def build_v2_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v2 vault: the v1 baseline taken through the real ``_migrate_to_v2``
    (the shape ``Vault.create()`` can no longer produce — it now migrates to the
    latest schema). Closes its connection; callers reopen via ``keyed_connection``.
    Shared by the categories (FIBR-0006) and import (FIBR-0007) migration suites
    past the Rule-of-Three (coding.md § 1.3)."""
    build_v1_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v2(conn)  # v1 -> v2 (accounts + account_id)
    conn.close()


def build_v3_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v3 vault: ``build_v2_vault`` taken one more step through the real
    ``_migrate_to_v3`` (categories tree seeded). The v3->v4 migration suite's
    upgrade-path fixture (FIBR-0007 D12)."""
    build_v2_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v3(conn)  # v2 -> v3 (categories tree)
    conn.close()


def build_v4_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v4 vault: ``build_v3_vault`` taken one more step through the real
    ``_migrate_to_v4`` (the two import tables). The v4->v5 migration suite's
    upgrade-path fixture (FIBR-0009 INV-8)."""
    build_v3_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v4(conn)  # v3 -> v4 (import_profiles + statement_periods)
    conn.close()


def build_v5_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v5 vault: ``build_v4_vault`` taken one more step through the real
    ``_migrate_to_v5`` (the nullable ``accounts.statement_pdf_password`` column).
    The v5->v6 migration suite's upgrade-path fixture (FIBR-0052 INV-13a)."""
    build_v4_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v5(conn)  # v4 -> v5 (statement_pdf_password)
    conn.close()


def build_v6_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v6 vault: ``build_v5_vault`` taken one more step through the real
    ``_migrate_to_v6`` (the nullable ``transactions.statement_period_id`` stamp).
    The v6->v7 migration suite's upgrade-path fixture (FIBR-0010 INV-15)."""
    build_v5_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v6(conn)  # v5 -> v6 (statement_period_id)
    conn.close()


def build_v7_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v7 vault: ``build_v6_vault`` taken one more step through the real
    ``_migrate_to_v7`` (the category link + ``categorization_rules`` table). The
    v7->v8 migration suite's upgrade-path fixture (FIBR-0011 INV-9)."""
    build_v6_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v7(conn)  # v6 -> v7 (category_id + category_source + rules)
    conn.close()


def build_v8_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v8 vault: ``build_v7_vault`` taken one more step through the real
    ``_migrate_to_v8`` (the ``transfer_pairs`` table). The v8->v9 migration suite's
    upgrade-path fixture (FIBR-0142 INV-10)."""
    build_v7_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v8(conn)  # v7 -> v8 (transfer_pairs)
    conn.close()


def build_v9_vault(vault_path: Path, sidecar_path: Path, salt: bytes, rows) -> None:
    """A raw v9 vault: ``build_v8_vault`` taken one more step through the real
    ``_migrate_to_v9`` (the ``recurring_decisions`` table). The v9->v10 migration
    suite's upgrade-path fixture (FIBR-0098 INV-1). Built via raw keyed connections
    that never issue ``PRAGMA journal_mode = WAL``, so the file is in the default
    rollback journal — the pre-WAL shape the WAL-conversion tests open (FIBR-0025)."""
    build_v8_vault(vault_path, sidecar_path, salt, rows)
    conn = keyed_connection(vault_path, salt)
    _migrate_to_v9(conn)  # v8 -> v9 (recurring_decisions)
    conn.close()


_ROOT = Path(__file__).resolve().parents[1]
_PSEUDO_LANGS = ("fr", "pt", "zh_CN", "ar")


# --------------------------------------------------------------------------- #
# The pseudo catalog (FIBR-0017; shared with FIBR-0425's refusal tests)
# --------------------------------------------------------------------------- #
def _qt_tool(name: str) -> str:
    """A PySide6 tool beside the running interpreter, else on PATH."""
    sibling = Path(sys.executable).parent / (name + (".exe" if os.name == "nt" else ""))
    if sibling.is_file():
        return str(sibling)
    found = shutil.which(name)
    assert found is not None, f"{name} is not installed beside {sys.executable}"
    return found


def _tool_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{Path(_qt_tool('pyside6-lupdate')).parent}{os.pathsep}{env['PATH']}"
    return env


def _tracked(root: Path, *patterns: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", *patterns],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.split("\n")[:-1] if out else []


@dataclass(frozen=True)
class Pseudo:
    directory: Path
    sources: frozenset[str]
    messages: frozenset[tuple[str, str]]  # (context, source)


@pytest.fixture(scope="session")
def pseudo(tmp_path_factory) -> Pseudo:
    work = tmp_path_factory.mktemp("pseudo_i18n")
    ts = work / "source.ts"
    subprocess.run(
        [_qt_tool("pyside6-lupdate"), "-no-obsolete", "-locations", "none"]
        + _tracked(_ROOT, "src/finbreak/*.py")
        + ["-ts", str(ts)],
        cwd=_ROOT,
        check=True,
        capture_output=True,
    )
    tree = ET.parse(ts)
    root = tree.getroot()
    sources: set[str] = set()
    messages: set[tuple[str, str]] = set()
    for context in root.iter("context"):
        for message in context.iter("message"):
            messages.add(
                (context.findtext("name") or "", message.findtext("source") or "")
            )
    for message in root.iter("message"):
        source = message.findtext("source") or ""
        sources.add(source)
        translation = message.find("translation")
        assert translation is not None
        translation.attrib.pop("type", None)  # lrelease drops "unfinished"
        if message.get("numerus") == "yes":
            translation.text = None
            for child in list(translation):
                translation.remove(child)
            for _ in range(6):  # Arabic's count; lrelease ignores any surplus
                ET.SubElement(translation, "numerusform").text = f"⟦{source}⟧"
        else:
            translation.text = f"⟦{source}⟧"
    catalogs = work / "catalogs"
    catalogs.mkdir()
    for lang in _PSEUDO_LANGS:
        root.set("language", lang)
        lang_ts = work / f"finbreak_{lang}.ts"
        tree.write(lang_ts, encoding="utf-8", xml_declaration=True)
        subprocess.run(
            [
                _qt_tool("pyside6-lrelease"),
                str(lang_ts),
                "-qm",
                str(catalogs / f"finbreak_{lang}.qm"),
            ],
            check=True,
            capture_output=True,
        )
    assert len(sources) > 100, "lupdate found the tree's strings"
    return Pseudo(catalogs, frozenset(sources), frozenset(messages))


@pytest.fixture
def catalogs(monkeypatch, pseudo) -> Pseudo:
    monkeypatch.setattr(language, "CATALOG_DIR", pseudo.directory)
    return pseudo


@pytest.fixture
def controller(qapp, monkeypatch) -> Iterator[language.LanguageController]:
    """A controller whose translators, active language and layout direction are
    undone after the test, so a pseudo language cannot leak into a sibling."""
    monkeypatch.setattr(language, "_active", language._active)
    direction = qapp.layoutDirection()
    ctrl = language.LanguageController(qapp)
    yield ctrl
    ctrl._uninstall()
    qapp.setLayoutDirection(direction)
    ctrl.setParent(None)
    ctrl.deleteLater()
