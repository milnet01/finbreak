"""FIBR-0014 UI — the Settings export button, the pre-login restore affordances,
the two backup dialogs' gating, INV-9 synchronous export, and an end-to-end
restore-into-the-unlocked-shell. Uses pytest-qt's ``qtbot``; every vault lives
under ``tmp_path`` (testing.md § 6). Enforces tests/features/backup/spec.md.
"""

import threading
import time
import zipfile

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QStackedWidget, QTabWidget

from conftest import _PW
from finbreak.errors import VaultStateError
from finbreak.services.auth import AuthService
from finbreak.services.backup import (
    MIN_BACKUP_PASSWORD_LEN,
    BackupService,
    VerifyResult,
)
from finbreak.ui.backup_export import BackupExportDialog
from finbreak.ui.backup_restore import BackupRestoreDialog
from finbreak.ui.first_run import FirstRunDialog
from finbreak.ui.settings import SettingsDialog
from finbreak.ui.unlock import UnlockDialog
from finbreak.vault import Vault

pytestmark = pytest.mark.features

_BACKUP_PW = "backup-pass-1234"
_M2 = "new-master-pass-9876"


def _seeded(paths) -> AuthService:
    auth = AuthService(*paths)
    auth.first_run(bytearray(_PW), "ZAR")
    return auth


def _make_fbk(tmp_path, account: str | None = None):
    """A first-run source vault exported to a `.fbk`; returns the fbk path.

    ``account`` seeds one named account first, so a restore can be checked for
    the source's data rather than only for files existing."""
    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded((src / "vault.db", src / "vault.kdf.json"))
    if account is not None:
        auth.vault.connection.execute(
            "INSERT INTO accounts(name, type, created_at) VALUES (?, ?, ?)",
            (account, "current", "2026-01-01T00:00:00+00:00"),
        )
        auth.vault.connection.commit()
    fbk = tmp_path / "backup.fbk"
    BackupService(auth.vault, auth).export_backup(fbk, _BACKUP_PW)
    auth.lock()
    return fbk


# --------------------------------------------------------------------------- #
# INV-8 — export lives in Settings; restore is reachable from both pre-login
# surfaces
# --------------------------------------------------------------------------- #
def test_INV8_settings_exposes_export_backup(qtbot, paths):
    auth = _seeded(paths)
    try:
        dialog = SettingsDialog(auth, "ZAR")
        qtbot.addWidget(dialog)
        assert dialog._export_backup.objectName() == "settings_export_backup"
        fired: list[int] = []
        dialog.export_backup_requested.connect(lambda: fired.append(1))
        dialog._export_backup.click()
        assert fired == [1], "the button requests a backup export"
    finally:
        auth.lock()


def test_INV8_unlock_exposes_restore(qtbot, paths):
    auth = _seeded(paths)
    auth.lock()
    dialog = UnlockDialog(auth)
    qtbot.addWidget(dialog)
    fired: list[int] = []
    dialog.restore_requested.connect(lambda: fired.append(1))
    dialog._restore_button.click()
    assert fired == [1], "unlock offers a pre-login restore"


def test_INV8_first_run_exposes_restore(qtbot, paths):
    auth = AuthService(*paths)  # no vault yet — first-run surface
    dialog = FirstRunDialog(auth)
    qtbot.addWidget(dialog)
    fired: list[int] = []
    dialog.restore_requested.connect(lambda: fired.append(1))
    dialog._restore_button.click()
    assert fired == [1], "first-run offers restore-instead"


# --------------------------------------------------------------------------- #
# Dialog gating
# --------------------------------------------------------------------------- #
def test_backup_export_dialog_gates_ok(qtbot):
    dialog = BackupExportDialog()
    qtbot.addWidget(dialog)
    assert not dialog._ok.isEnabled(), "OK starts disabled"
    dialog._password.setText("x" * (MIN_BACKUP_PASSWORD_LEN - 1))
    dialog._confirm.setText("x" * (MIN_BACKUP_PASSWORD_LEN - 1))
    assert not dialog._ok.isEnabled(), "too-short password keeps OK disabled"
    dialog._password.setText(_BACKUP_PW)
    dialog._confirm.setText(_BACKUP_PW + "!")
    assert not dialog._ok.isEnabled(), "mismatched confirm keeps OK disabled"
    dialog._confirm.setText(_BACKUP_PW)
    assert dialog._ok.isEnabled(), "matching password at/above the floor enables OK"


def test_backup_restore_dialog_gates_ok(qtbot, tmp_path):
    dialog = BackupRestoreDialog()
    qtbot.addWidget(dialog)
    assert not dialog._ok.isEnabled()
    dialog._source_field.setText(str(tmp_path / "backup.fbk"))
    dialog._backup_password.setText(_BACKUP_PW)
    dialog._new_master.setText(_M2)
    dialog._confirm_master.setText(_M2 + "x")
    assert not dialog._ok.isEnabled(), "mismatched new master keeps OK disabled"
    dialog._confirm_master.setText(_M2)
    assert dialog._ok.isEnabled(), "all fields valid enables OK"
    assert str(dialog.source_path()) == str(tmp_path / "backup.fbk")


# --------------------------------------------------------------------------- #
# INV-9 — export is synchronous on the main thread; a queued timer cannot fire
# mid-export (the auto-lock timer's structural guarantee)
# --------------------------------------------------------------------------- #
def test_INV9_synchronous_export_blocks_queued_timer(qtbot, paths, monkeypatch):
    auth = _seeded(paths)
    try:
        fired: list[str] = []
        QTimer.singleShot(1, lambda: fired.append("timer"))  # 1 ms << the 50 ms export

        real_export_to = Vault.export_to
        export_threads: list[threading.Thread] = []

        def slow_export_to(self, dest, key):
            export_threads.append(threading.current_thread())
            time.sleep(0.05)  # block the main thread well past the 1 ms timer
            return real_export_to(self, dest, key)

        monkeypatch.setattr(Vault, "export_to", slow_export_to)
        fbk = paths[0].parent / "b.fbk"
        BackupService(auth.vault, auth).export_backup(fbk, _BACKUP_PW)

        # An unfired timer alone holds for any plain call, threaded or not: the
        # export must have run on the main thread and be finished on return.
        assert export_threads == [threading.main_thread()], (
            "INV-9: the export must run synchronously on the main thread.\n"
            f"  actual: {export_threads}"
        )
        with zipfile.ZipFile(fbk) as zf:
            assert sorted(zf.namelist()) == ["manifest.json", "params.json", "vault.db"]
        assert fired == [], "the queued 1 ms timer cannot fire during a blocking export"
        qtbot.wait(20)
        assert fired == ["timer"], "it fires only once the event loop resumes"
    finally:
        auth.lock()


# --------------------------------------------------------------------------- #
# End-to-end — restore from the pre-login shell enters the unlocked workspace
# under the new master (INV-3/D5)
# --------------------------------------------------------------------------- #
def test_restore_from_shell_enters_unlocked_under_new_master(qtbot, tmp_path):
    from finbreak.ui.main_window import MainWindow

    fbk = _make_fbk(tmp_path, account="Restored sentinel")
    dest = tmp_path / "dest"
    dest.mkdir()
    service = AuthService(dest / "vault.db", dest / "vault.kdf.json")

    window = MainWindow(service)
    qtbot.addWidget(window)
    assert isinstance(window._dialog, FirstRunDialog), "empty dest → first-run surface"

    window._open_restore()  # the "Restore from a backup instead" affordance
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(fbk))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)

    window._on_restore_requested()  # runs the synchronous restore + unlock

    assert service._key is not None, "the shell is unlocked under the new master"
    stack = window.centralWidget()
    assert isinstance(stack, QStackedWidget)
    workspace = stack.currentWidget()
    assert isinstance(workspace, QTabWidget)
    assert workspace.objectName() == "workspace", "the unlocked workspace is shown"
    # The restored data is present: files existing would also hold for an empty
    # vault installed under the new master, so read the source's account back.
    names = [
        row[0] for row in service.vault.connection.execute("SELECT name FROM accounts")
    ]
    assert "Restored sentinel" in names, (
        "the restore installed a vault without the backup's data.\n"
        "  expected: the source's 'Restored sentinel' account\n"
        f"  actual:   accounts = {names}"
    )
    service.lock()


def test_FIBR0436_a_full_disk_restore_names_the_disk(qtbot, tmp_path, monkeypatch):
    """A restore that failed for lack of disk told the user to check the file and
    the backup password, which sent them to retype a password that was right."""
    from finbreak.errors import BackupStorageError
    from finbreak.services.backup import BackupService
    from finbreak.ui import main_window
    from finbreak.ui.main_window import MainWindow

    dest = tmp_path / "dest"
    dest.mkdir()
    service = AuthService(dest / "vault.db", dest / "vault.kdf.json")
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._open_restore()
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(_make_fbk(tmp_path)))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)

    def _disk_full(*a, **k):
        raise BackupStorageError("database or disk is full")

    shown: list[str] = []
    monkeypatch.setattr(BackupService, "restore_backup", _disk_full)
    monkeypatch.setattr(
        main_window.QMessageBox, "warning", lambda _p, _t, text: shown.append(text)
    )
    window._on_restore_requested()

    assert len(shown) == 1 and "disk space" in shown[0], shown
    assert "password" not in shown[0], "it must not send the user to the password"


def test_FIBR0565_a_restore_short_of_memory_names_the_memory(
    qtbot, tmp_path, monkeypatch
):
    """The file and the password are both right, so "check the file and the
    backup password" would send the user the wrong way."""
    from argon2.exceptions import HashingError

    from finbreak.services import backup
    from finbreak.ui import main_window
    from finbreak.ui.main_window import MainWindow

    fbk = _make_fbk(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    window = MainWindow(AuthService(dest / "vault.db", dest / "vault.kdf.json"))
    qtbot.addWidget(window)
    window._open_restore()
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(fbk))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)

    def _no_memory(*a, **k):
        raise HashingError("Memory allocation error")

    shown: list[str] = []
    monkeypatch.setattr(backup, "derive_key", _no_memory)
    monkeypatch.setattr(
        main_window.QMessageBox, "warning", lambda _p, _t, text: shown.append(text)
    )
    window._on_restore_requested()

    assert len(shown) == 1 and "memory" in shown[0], shown
    assert "password" not in shown[0], "it must not send the user to the password"
    assert window._dialog is restore, "the dialog stays open to retry"


@pytest.mark.parametrize("failure", ["memory", "other"])
def test_FIBR0566_a_failed_unlock_after_a_restore_keeps_the_original_vault(
    qtbot, tmp_path, monkeypatch, failure
):
    """The restore is done by the time the window unlocks the new vault. An
    unlock that raised left the restore dialog open, and a second Restore press
    pruned the ``.old`` copy of the user's ORIGINAL vault. The old password's
    hint and lockout stayed too."""
    from datetime import UTC, datetime

    from argon2.exceptions import HashingError

    from finbreak.services import auth as auth_module
    from finbreak.ui import main_window
    from finbreak.ui._password_hint import read_hint, write_hint
    from finbreak.ui._unlock_throttle import UnlockThrottle
    from finbreak.ui.main_window import MainWindow

    fbk = _make_fbk(tmp_path, account="From the backup")
    dest = tmp_path / "dest"
    dest.mkdir()
    service = _seeded((dest / "vault.db", dest / "vault.kdf.json"))
    service.lock()
    original = (dest / "vault.db").read_bytes()
    write_hint("the old vault's hint")
    UnlockThrottle().record_failure(datetime.now(UTC))

    window = MainWindow(service)
    qtbot.addWidget(window)
    window._open_restore()
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(fbk))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)

    def _fails(*a, **k):
        if failure == "memory":
            raise HashingError("Memory allocation error")
        raise OSError("the disk went away")

    shown: list[tuple[str, object]] = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "warning",
        lambda _p, _t, text: shown.append((text, window._dialog)),
    )
    escaped: list[Exception] = []
    with monkeypatch.context() as scoped:
        scoped.setattr(auth_module, "derive_key", _fails)  # the unlock's own only
        for _press in range(2):  # the user presses Restore again
            try:
                window._on_restore_requested()
            except Exception as exc:
                escaped.append(exc)

    kept = [p.read_bytes() for p in dest.glob("vault.db.*.old")]
    assert original in kept, "the original vault's safety copy was deleted"
    assert escaped == [], f"the failure left the window's slot: {escaped!r}"
    assert len(shown) == 1, shown
    text, dialog_behind = shown[0]
    assert "was restored" in text and "memory" in text, text
    assert "new master password" in text, text
    assert dialog_behind is None, "no Restore button is left behind the message"
    assert isinstance(window._dialog, UnlockDialog)
    assert read_hint() == ""
    assert UnlockThrottle().load().fail_count == 0
    assert service.unlock(bytearray(_M2, "utf-8")), "the restored vault opens"
    service.lock()


def test_FIBR0566_the_restore_dialog_closes_before_the_hint_is_cleared(
    qtbot, tmp_path, monkeypatch
):
    """Clearing the hint or lockout can raise too (it touches the data folder).
    With the dialog still open, the next Restore press cost the original vault."""
    from finbreak.ui import main_window
    from finbreak.ui.main_window import MainWindow

    fbk = _make_fbk(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    service = _seeded((dest / "vault.db", dest / "vault.kdf.json"))
    service.lock()
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._open_restore()
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(fbk))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)

    def _fails():
        raise OSError("the settings could not be written")

    monkeypatch.setattr(main_window, "clear_hint", _fails)
    with pytest.raises(OSError, match="settings"):
        window._on_restore_requested()

    assert window._dialog is None, "the restore dialog outlived a finished restore"
    assert service._key is None, "no key is held behind the locked screen"


def test_FIBR0566_an_export_short_of_memory_names_the_memory(qtbot, paths, monkeypatch):
    from argon2.exceptions import HashingError
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from finbreak.services import backup
    from finbreak.ui.main_window import MainWindow

    auth = _seeded(paths)
    window = MainWindow(auth)
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._open_backup_export()
    export = window._dialog
    assert isinstance(export, BackupExportDialog)
    export._password.setText(_BACKUP_PW)
    export._confirm.setText(_BACKUP_PW)
    out = paths[0].parent / "x.fbk"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), ""))
    )

    def _no_memory(*a, **k):
        raise HashingError("Memory allocation error")

    monkeypatch.setattr(backup, "derive_key", _no_memory)
    warned: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda _parent, _title, text, *a, **k: warned.append(text)),
    )
    escaped: Exception | None = None
    try:
        window._on_backup_export_requested()
    except Exception as exc:
        escaped = exc

    assert escaped is None, f"the failure left the window's slot: {escaped!r}"
    assert len(warned) == 1 and "memory" in warned[0], warned
    assert "too large" not in warned[0] and "location" not in warned[0], warned[0]
    assert window._dialog is export, "the dialog stays open to retry"
    assert not out.exists()
    auth.lock()


def test_FIBR0565_the_verify_dialog_names_the_memory(qtbot):
    from finbreak.ui.backup_verify import BackupVerifyDialog

    dialog = BackupVerifyDialog()
    qtbot.addWidget(dialog)
    dialog.show_result(VerifyResult(False, None, None, "no_memory"))
    assert "memory" in dialog._result.text(), dialog._result.text()


def _restore_window(qtbot, tmp_path, *, over_a_vault: bool):
    """A window with the restore dialog filled in, ready for
    ``_on_restore_requested``. Returns (window, service, data directory)."""
    from finbreak.ui.main_window import MainWindow

    fbk = _make_fbk(tmp_path, account="From the backup")
    dest = tmp_path / "dest"
    dest.mkdir()
    pair = (dest / "vault.db", dest / "vault.kdf.json")
    if over_a_vault:
        service = _seeded(pair)
        service.lock()
    else:
        service = AuthService(*pair)
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._open_restore()
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(fbk))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)
    return window, service, dest


def _refuse_replace(monkeypatch, refused) -> None:
    """Make ``os.replace`` fail for each (src, dst) that ``refused`` picks."""
    from pathlib import Path

    from finbreak.services import backup

    real = backup.os.replace

    def replace(src, dst):
        if refused(Path(src), Path(dst)):
            raise OSError(5, "Input/output error")
        return real(src, dst)

    monkeypatch.setattr(backup.os, "replace", replace)


_BREAKS = {
    # the sidecar cannot be moved aside, so only the database was
    "sidecar aside": lambda src, dst: dst.name.startswith("vault.kdf.json."),
    # both are aside, and nothing can be installed
    "database install": lambda src, dst: (
        dst.name == "vault.db" and src.parent.name.startswith("restore-")
    ),
    # the restored database is in, its sidecar is not
    "sidecar install": lambda src, dst: (
        dst.name == "vault.kdf.json"
        and src.parent.name.startswith("restore-")
        and dst.parent != src.parent  # not the assembly's own sidecar write
    ),
}


@pytest.mark.parametrize("where", _BREAKS)
def test_FIBR0570_a_restore_that_breaks_off_puts_the_original_back(
    qtbot, tmp_path, monkeypatch, where
):
    """The original existed only as ``.old`` files, and Cancel then offered to
    create a new vault, or raised out of the slot."""
    from finbreak.ui import main_window

    window, service, dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    before = {p.name: p.read_bytes() for p in dest.iterdir()}
    at_warning: list[dict[str, bytes]] = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "warning",
        lambda *a: at_warning.append({p.name: p.read_bytes() for p in dest.iterdir()}),
    )
    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, _BREAKS[where])
        window._on_restore_requested()

    assert len(at_warning) == 1, "one failure message"
    assert at_warning[0].keys() == before.keys(), sorted(at_warning[0])
    assert at_warning[0] == before, "the original's files are back, unchanged"
    window._dialog.reject()  # Cancel
    assert isinstance(window._dialog, UnlockDialog), window._dialog
    assert service.unlock(bytearray(_PW)), "the original vault opens"
    service.lock()


def test_FIBR0570_a_first_restore_that_breaks_off_leaves_no_orphan(
    qtbot, tmp_path, monkeypatch
):
    """With no vault to put back, the restored database was left without its
    sidecar, and Cancel raised ``VaultStateError`` out of the slot."""
    from finbreak.ui import main_window

    window, _service, dest = _restore_window(qtbot, tmp_path, over_a_vault=False)
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *a: None)
    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, _BREAKS["sidecar install"])
        window._on_restore_requested()

    assert list(dest.iterdir()) == []
    window._dialog.reject()  # Cancel
    assert isinstance(window._dialog, FirstRunDialog), window._dialog


@pytest.mark.parametrize("stuck", ["vault.db", "vault.kdf.json"])
def test_FIBR0570_an_original_that_cannot_go_back_closes_finbreak(
    qtbot, tmp_path, monkeypatch, stuck
):
    """The original is then only in ``.old`` files. The window says so and closes,
    as a start in that state does, and the next start finishes the job."""
    from finbreak.ui import main_window

    window, _service, dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    window.show()
    original = {p.name: p.read_bytes() for p in dest.iterdir()}
    told: list[str] = []
    closing: list[bool] = []

    def tell(_p, _t, text):
        told.append(text)
        closing.append(window._closing)

    for box in ("warning", "critical"):
        monkeypatch.setattr(main_window.QMessageBox, box, tell)
    with monkeypatch.context() as scoped:
        _refuse_replace(
            scoped,
            lambda src, dst: (
                _BREAKS["sidecar install"](src, dst)
                or (src.name.endswith(".old") and dst.name == stuck)
            ),
        )
        window._on_restore_requested()

    assert len(told) == 1, told
    assert "every file" in told[0] and str(dest) in told[0], told[0]
    assert closing == [True], "an update answer may not open over the message"
    assert window._dialog is None, "no first-run or restore window is left"
    assert window.isHidden(), "finbreak closes"

    reopened = AuthService(dest / "vault.db", dest / "vault.kdf.json")
    window2 = main_window.MainWindow(reopened)
    qtbot.addWidget(window2)
    assert isinstance(window2._dialog, UnlockDialog)
    assert {n: (dest / n).read_bytes() for n in original} == original
    assert reopened.unlock(bytearray(_PW)), "the original vault opens"
    reopened.lock()


def _broken_off(qtbot, tmp_path, *, older_set: bool):
    """A restore that crashed between its two installs, over a vault with a
    journal: (vault path, sidecar path, the original's files by live name)."""
    dest = tmp_path / "dest"
    dest.mkdir()
    pair = (dest / "vault.db", dest / "vault.kdf.json")
    if older_set:
        older = AuthService(*pair)
        older.first_run(bytearray(b"an older master"), "USD")
        older.lock()
        for path in pair:
            path.rename(dest / f"{path.name}.20250101T000000000000.old")
    _seeded(pair).lock()
    (dest / "vault.db-wal").write_bytes(b"the original's journal")
    original = {
        name: (dest / name).read_bytes()
        for name in ("vault.db", "vault.db-wal", "vault.kdf.json")
    }
    stamp = "20260101T000000000000"
    for name in ("vault.db", "vault.kdf.json"):
        (dest / name).rename(dest / f"{name}.{stamp}.old")
    (dest / "vault.db-wal").rename(dest / f"vault.db.{stamp}.old-wal")
    pair[0].write_bytes(b"a half-installed new vault with no sidecar yet")
    return *pair, original


@pytest.mark.parametrize("older_set", [False, True])
@pytest.mark.parametrize("stuck", ["vault.db", "vault.db-wal", "vault.kdf.json"])
def test_FIBR0575_a_start_that_cannot_finish_recovery_loses_nothing(
    qtbot, tmp_path, monkeypatch, stuck, older_set
):
    """The database went back first, so a sidecar that would not move left it
    live with no matching pair: the next start put an older vault over it. A
    journal that would not move was left behind for good, with no message."""
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, original = _broken_off(qtbot, tmp_path, older_set=older_set)
    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, lambda src, dst: dst.name == stuck)
        for _start in range(2):
            with pytest.raises(VaultStateError):
                MainWindow(AuthService(vault_p, sidecar_p))

    window = MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(window)
    assert isinstance(window._dialog, UnlockDialog)
    assert {n: (vault_p.parent / n).read_bytes() for n in original} == original


def test_FIBR0575_recovery_flushes_before_each_step_that_relies_on_the_last(
    qtbot, tmp_path, monkeypatch
):
    """A power cut may keep a later rename and lose an earlier one. The old
    sidecar beside the restored database, or the old database without its sidecar,
    would each pass for a healthy vault or strand it."""
    from pathlib import Path

    from finbreak.ui import main_window as mw

    vault_p, sidecar_p, _original = _broken_off(qtbot, tmp_path, older_set=False)
    events: list[str] = []
    real_replace, real_flush = mw.os.replace, mw.fsync_dir

    def replace(src, dst):
        real_replace(src, dst)
        if Path(dst).suffix == ".aside":
            events.append(f"{Path(src).name} set aside")
        elif Path(dst).parent == vault_p.parent:
            events.append(Path(dst).name)

    def flush(directory):
        real_flush(directory)
        if events and events[-1] != "flush":
            events.append("flush")

    with monkeypatch.context() as scoped:
        scoped.setattr(mw.os, "replace", replace)
        scoped.setattr(mw, "fsync_dir", flush)
        qtbot.addWidget(mw.MainWindow(AuthService(vault_p, sidecar_p)))
    assert events == [
        "vault.db set aside",
        "flush",
        "vault.kdf.json",
        "flush",
        "vault.db-wal",
        "flush",
        "vault.db",
        "flush",
    ], events


@pytest.mark.parametrize("stuck", ["vault.db", "vault.kdf.json"])
def test_FIBR0575_recovery_picks_the_vault_the_broken_restore_replaced(
    qtbot, tmp_path, monkeypatch, stuck
):
    """After the clock is set back, an older safety copy carries a later stamp
    than the restore that broke off. Recovery took the older one, and could put its
    sidecar over the original's only one."""
    from finbreak.ui import main_window

    window, _service, dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    original = {p.name: p.read_bytes() for p in dest.iterdir()}
    for name in original:
        (dest / f"{name}.29990101T000000000000.old").write_bytes(
            b"older " + name.encode()
        )
    monkeypatch.setattr(main_window.QMessageBox, "critical", lambda *a: None)
    monkeypatch.setattr(  # yes, the older copy may go (FIBR-0576)
        main_window.QMessageBox,
        "warning",
        lambda *a: main_window.QMessageBox.StandardButton.Yes,
    )
    with monkeypatch.context() as scoped:
        _refuse_replace(
            scoped,
            lambda src, dst: (
                _BREAKS["sidecar install"](src, dst)
                or (src.name.endswith(".old") and dst.name == stuck)
            ),
        )
        window._on_restore_requested()

    window2 = main_window.MainWindow(
        AuthService(dest / "vault.db", dest / "vault.kdf.json")
    )
    qtbot.addWidget(window2)
    assert {n: (dest / n).read_bytes() for n in original} == original


def _files(folder) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def test_FIBR0575_a_half_installed_copy_is_never_taken_for_the_original(
    qtbot, tmp_path, monkeypatch
):
    """finbreak 1.1.0 could leave a half-installed database aside under a later
    stamp than the original. A recovery stopped at its last step then put that one
    beside the original's sidecar, and the next restore deleted the original."""
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, original = _broken_off(qtbot, tmp_path, older_set=False)
    (vault_p.parent / "vault.db.20260102T000000000000.old").write_bytes(b"half")
    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, lambda src, dst: dst.name == "vault.db")
        with pytest.raises(VaultStateError):
            MainWindow(AuthService(vault_p, sidecar_p))

    qtbot.addWidget(MainWindow(AuthService(vault_p, sidecar_p)))
    files = _files(vault_p.parent)
    assert {name: files[name] for name in original} == original


@pytest.mark.parametrize("lost", ["vault.db", "vault.kdf.json"])
def test_FIBR0575_a_file_lost_after_a_restore_costs_nothing_more(qtbot, tmp_path, lost):
    """A finished restore keeps an older copy, so losing one live file looks like a
    broken-off restore. The other live file was deleted or overwritten; the
    sidecar holds the only key to the user's current vault."""
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, original = _broken_off(qtbot, tmp_path, older_set=False)
    vault_p.write_bytes(b"the current vault")
    sidecar_p.write_bytes(b"its only key")
    (vault_p.parent / lost).unlink()
    survivor = sidecar_p if lost == "vault.db" else vault_p
    content = survivor.read_bytes()

    window = MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(window)
    files = _files(vault_p.parent)
    assert {name: files[name] for name in original} == original
    kept = [name for name, data in files.items() if data == content]
    assert len(kept) == 1 and kept[0].startswith(survivor.name + "."), kept
    # That restore did finish, so the message may not blame it alone, and it says
    # where the newer file is (FIBR-0580).
    text = _notice(window)
    assert "went missing" in text and str(vault_p.parent) in text, text


@pytest.mark.parametrize("older_set", [False, True])
def test_FIBR0575_a_recovery_that_1_1_0_left_half_done_is_finished(
    qtbot, tmp_path, monkeypatch, older_set
):
    """1.1.0 put the database back before its sidecar. Stopped between them, the
    original was live with its sidecar still aside; an older vault then replaced
    it, or the start told the user to delete it."""
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, original = _broken_off(qtbot, tmp_path, older_set=older_set)
    stamp = "20260101T000000000000"
    (vault_p.parent / f"vault.db.{stamp}.old").replace(vault_p)

    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, lambda src, dst: dst.name == "vault.kdf.json")
        with pytest.raises(VaultStateError):
            MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(MainWindow(AuthService(vault_p, sidecar_p)))
    files = _files(vault_p.parent)
    assert {name: files[name] for name in original} == original


def test_FIBR0575_a_copy_the_user_named_is_not_a_restores(qtbot, tmp_path):
    """ "vault.db.mycopy.old" sorted after every real stamp, so recovery installed it
    in place of the original."""
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, original = _broken_off(qtbot, tmp_path, older_set=False)
    for name in ("vault.db", "vault.kdf.json"):
        (vault_p.parent / f"{name}.mycopy.old").write_bytes(b"the user's own copy")
    (vault_p.parent / "restore-assembly-x").mkdir()

    qtbot.addWidget(MainWindow(AuthService(vault_p, sidecar_p)))
    files = {p.name for p in vault_p.parent.iterdir()}
    assert {n: (vault_p.parent / n).read_bytes() for n in original} == original
    assert "vault.db.mycopy.old" in files
    assert "restore-assembly-x" not in files, "the broken restore's folder goes"


def test_FIBR0575_a_lone_file_is_never_called_safe_to_delete():
    """The start leaves a lone database alone because it may be the user's own, and
    then told them to remove it."""
    from finbreak.ui.main_window import broken_vault_text

    text = broken_vault_text(VaultStateError("one file"))
    assert "one file" in text
    assert "Do not delete" in text and "start over" not in text, text


def test_FIBR0576_an_unreadable_folder_is_reported_not_raised(
    qtbot, tmp_path, monkeypatch
):
    from finbreak.services import backup
    from finbreak.ui import main_window

    window, _service, dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    before = _files(dest)
    told: list[str] = []
    monkeypatch.setattr(
        main_window.QMessageBox, "warning", lambda _p, _t, text: told.append(text)
    )

    def refuse(*_a):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as scoped:
        scoped.setattr(backup, "old_copy_sets", refuse)
        window._on_restore_requested()
    assert len(told) == 1 and "folder" in told[0], told
    assert _files(dest) == before


def _crash_a_first_restore(qtbot, tmp_path, monkeypatch):
    """Stop a first restore dead between its two installs, as a killed process
    would: no undo runs and nothing is tidied. Returns the data directory."""
    from finbreak.services import backup

    window, _service, dest = _restore_window(qtbot, tmp_path, over_a_vault=False)

    class Killed(BaseException):
        pass

    def die(*_a):
        raise Killed

    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, _BREAKS["sidecar install"])
        scoped.setattr(BackupService, "_undo_install", die)
        scoped.setattr(backup.shutil, "rmtree", lambda *a, **k: None)
        with pytest.raises(Killed):
            window._on_restore_requested()
    window._teardown_dialog()  # its Cancel would raise over the lone database
    assert (dest / "vault.db").exists() and not (dest / "vault.kdf.json").exists()
    return dest


def test_FIBR0575_a_first_restore_that_crashed_is_finished_at_the_next_start(
    qtbot, tmp_path, monkeypatch
):
    """It left the restored database without its sidecar, and every start then
    refused with "incomplete or corrupt". The sidecar is still in the assembly
    folder, so the start can finish the job."""
    from finbreak.ui.main_window import MainWindow

    dest = _crash_a_first_restore(qtbot, tmp_path, monkeypatch)
    service = AuthService(dest / "vault.db", dest / "vault.kdf.json")
    window = MainWindow(service)
    qtbot.addWidget(window)

    assert isinstance(window._dialog, UnlockDialog)
    assert sorted(p.name for p in dest.iterdir()) == ["vault.db", "vault.kdf.json"]
    assert service.unlock(bytearray(_M2, "utf-8")), "the restored vault opens"
    names = service.vault.connection.execute("SELECT name FROM accounts").fetchall()
    assert ("From the backup",) in names
    service.lock()


@pytest.mark.parametrize("why", ["no assembly", "two assemblies", "whole assembly"])
def test_FIBR0575_a_lone_database_that_may_be_the_users_is_left_alone(
    qtbot, tmp_path, monkeypatch, why
):
    """Only a crashed first restore may be finished. Any other lone database
    could be the user's own, so the start refuses and touches nothing."""
    import shutil

    from finbreak.ui.main_window import MainWindow

    dest = _crash_a_first_restore(qtbot, tmp_path, monkeypatch)
    if why == "no assembly":
        for folder in dest.glob("restore-assembly-*"):
            shutil.rmtree(folder)
    elif why == "two assemblies":
        shutil.copytree(
            *[next(dest.glob("restore-assembly-*")), dest / "restore-assembly-2"]
        )
    else:  # a crash before the database left it: not this database's sidecar
        folder = next(dest.glob("restore-assembly-*"))
        (folder / "vault.db").write_bytes(b"another restore's database")
    before = sorted(p.relative_to(dest) for p in dest.rglob("*"))
    database = (dest / "vault.db").read_bytes()

    with pytest.raises(VaultStateError):
        MainWindow(AuthService(dest / "vault.db", dest / "vault.kdf.json"))
    assert sorted(p.relative_to(dest) for p in dest.rglob("*")) == before
    assert (dest / "vault.db").read_bytes() == database


def test_FIBR0575_a_disk_error_during_a_restore_does_not_blame_the_password(
    qtbot, tmp_path, monkeypatch
):
    """An I/O or permission error while installing said to check the file and the
    backup password, when both were right."""
    from finbreak.ui import main_window

    window, _service, _dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    told: list[str] = []
    monkeypatch.setattr(
        main_window.QMessageBox, "warning", lambda _p, _t, text: told.append(text)
    )
    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, _BREAKS["database install"])
        window._on_restore_requested()
    assert len(told) == 1 and "password" not in told[0], told
    assert "folder" in told[0], told
    assert isinstance(window._dialog, BackupRestoreDialog), "still open to retry"


@pytest.mark.parametrize("answer", ["Cancel", "Yes"])
def test_FIBR0576_a_restore_asks_before_it_deletes_an_older_vault(
    qtbot, tmp_path, monkeypatch, answer
):
    """A second restore deleted the vault the first one had set aside, often the
    user's original, without a word."""
    from finbreak.ui import main_window

    window, service, dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    older = [
        dest / f"{name}.20250101T000000000000.old"
        for name in ("vault.db", "vault.kdf.json")
    ]
    for path in older:
        path.write_bytes(b"the user's original")
    before = {p.name: p.read_bytes() for p in dest.iterdir()}
    button = main_window.QMessageBox.StandardButton
    asked: list[tuple] = []

    def ask(*args):
        asked.append(args)
        assert {p.name: p.read_bytes() for p in dest.iterdir()} == before
        return getattr(button, answer)

    monkeypatch.setattr(main_window.QMessageBox, "warning", ask)
    window._on_restore_requested()

    assert len(asked) == 1, asked
    assert str(dest) in asked[0][2], "it says what to copy to keep the older vault"
    assert asked[0][-1] == button.Cancel, "Enter must not delete it"
    if answer == "Cancel":
        assert {p.name: p.read_bytes() for p in dest.iterdir()} == before
        assert window._dialog._source_field.text(), "still open, still filled in"
    else:
        assert not any(path.exists() for path in older)
        assert window._dialog is None and service.vault.is_open, "restored"
        service.lock()


def test_FIBR0576_a_first_restore_over_a_vault_asks_nothing(
    qtbot, tmp_path, monkeypatch
):
    from finbreak.ui import main_window

    window, service, _dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    monkeypatch.setattr(
        main_window.QMessageBox, "warning", lambda *a: pytest.fail(str(a[1:3]))
    )
    window._on_restore_requested()
    assert service.vault.is_open, "restored"
    service.lock()


def test_FIBR0570_an_orphan_that_cannot_be_removed_closes_finbreak(
    qtbot, tmp_path, monkeypatch
):
    """With no old vault, that was reported as an ordinary failure, and Cancel
    then raised out of the slot."""
    from pathlib import Path

    from finbreak.ui import main_window

    window, _service, dest = _restore_window(qtbot, tmp_path, over_a_vault=False)
    window.show()
    told: list[str] = []
    for box in ("warning", "critical"):
        monkeypatch.setattr(
            main_window.QMessageBox, box, lambda _p, _t, text: told.append(text)
        )
    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if self == dest / "vault.db":
            raise OSError(5, "Input/output error")
        return real_unlink(self, *a, **k)

    with monkeypatch.context() as scoped:
        _refuse_replace(scoped, _BREAKS["sidecar install"])
        scoped.setattr(Path, "unlink", unlink)
        window._on_restore_requested()

    assert len(told) == 1 and str(dest / "vault.db") in told[0], told
    assert "previous data" not in told[0], "there is no old vault to point at"
    assert window._dialog is None and window.isHidden()


def test_FIBR0572_a_restore_failure_shows_with_the_normal_pointer(
    qtbot, tmp_path, monkeypatch
):
    """The message opened inside the except arm, so the wait cursor stayed up
    until it was dismissed."""
    from PySide6.QtWidgets import QApplication

    from finbreak.errors import BackupError, BackupMemoryError, BackupStorageError
    from finbreak.ui import main_window

    window, _service, _dest = _restore_window(qtbot, tmp_path, over_a_vault=False)
    cursors: list[object] = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "warning",
        lambda *a: cursors.append(QApplication.overrideCursor()),
    )
    for error in (BackupStorageError, BackupMemoryError, BackupError):

        def fails(*a, error=error, **k):
            raise error("no")

        monkeypatch.setattr(BackupService, "restore_backup", fails)
        window._on_restore_requested()
    assert cursors == [None, None, None]


def test_FIBR0572_an_export_failure_shows_with_the_normal_pointer(
    qtbot, paths, monkeypatch
):
    """The backup export and the PDF report share the shape, so both are here."""
    from PySide6.QtWidgets import QApplication, QFileDialog

    from finbreak.errors import (
        BackupDestinationError,
        BackupError,
        BackupMemoryError,
    )
    from finbreak.services.pdf_export import PdfExportService
    from finbreak.ui import main_window

    auth = _seeded(paths)
    window = main_window.MainWindow(auth)
    qtbot.addWidget(window)
    window._enter_unlocked()
    out = paths[0].parent / "x.out"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), ""))
    )
    cursors: list[object] = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "warning",
        lambda *a: cursors.append(QApplication.overrideCursor()),
    )
    window._open_backup_export()
    for error in (BackupDestinationError, BackupMemoryError, BackupError, OSError):

        def fails(*a, error=error, **k):
            raise error("no")

        monkeypatch.setattr(BackupService, "export_backup", fails)
        window._on_backup_export_requested()
    monkeypatch.setattr(PdfExportService, "export", fails)
    window._teardown_dialog()
    window._open_export()
    window._on_export_requested()
    assert cursors == [None] * 5
    auth.lock()


def test_FIBR0572_a_finished_restore_stays_in_the_status_bar(qtbot, tmp_path):
    """ "Unlocked" replaced it in the same call."""
    window, service, _dest = _restore_window(qtbot, tmp_path, over_a_vault=False)
    window._on_restore_requested()
    assert window.statusBar().currentMessage() == "Backup restored"
    service.lock()


def test_FIBR0394_restore_clears_the_replaced_vaults_hint_and_lockout(qtbot, tmp_path):
    """A restore always sets a NEW master password (INV-3), so the window.ini
    hint and unlock-throttle count belong to a password that no longer opens the
    vault. Start over clears these "vault-coupled" keys; restore kept them, so the
    unlock screen offered the old password's hint."""
    from datetime import UTC, datetime

    from finbreak.ui._password_hint import read_hint, write_hint
    from finbreak.ui._unlock_throttle import UnlockThrottle
    from finbreak.ui.main_window import MainWindow

    fbk = _make_fbk(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    service = AuthService(dest / "vault.db", dest / "vault.kdf.json")
    write_hint("the old vault's hint")
    UnlockThrottle().record_failure(datetime.now(UTC))
    assert read_hint() and UnlockThrottle().load().fail_count == 1, "precondition"

    window = MainWindow(service)
    qtbot.addWidget(window)
    window._open_restore()
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(fbk))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)
    window._on_restore_requested()

    assert service._key is not None, "precondition: the restore succeeded"
    assert read_hint() == ""
    assert UnlockThrottle().load().fail_count == 0
    service.lock()


# --------------------------------------------------------------------------- #
# INV-5/D4 — an interrupted restore is reconciled at next launch, not a dead-end
# --------------------------------------------------------------------------- #
def test_interrupted_restore_recovers_old_pair_at_launch(qtbot, tmp_path):
    from finbreak.ui.main_window import MainWindow

    dest = tmp_path / "dest"
    dest.mkdir()
    vault_p, sidecar_p = dest / "vault.db", dest / "vault.kdf.json"
    # Simulate a crash between the two install os.replace calls: the NEW vault.db
    # is installed but the sidecar isn't (a mixed live state), and the original
    # pair sits in timestamped *.old copies (the move-aside completed).
    original_auth = AuthService(vault_p, sidecar_p)
    original_auth.first_run(bytearray(b"the original master"), "USD")
    original_auth.lock()
    original_vault_bytes = vault_p.read_bytes()
    original_sidecar_bytes = sidecar_p.read_bytes()
    vault_p.rename(dest / "vault.db.20260101T000000.old")
    sidecar_p.rename(dest / "vault.kdf.json.20260101T000000.old")
    vault_p.write_bytes(b"a half-installed new vault with no sidecar yet")  # orphan

    service = AuthService(vault_p, sidecar_p)
    window = MainWindow(service)  # must NOT hard-error on the mixed state
    qtbot.addWidget(window)

    # The original pair is recovered into place, and the app lands on unlock (which
    # carries the restore affordance — no dead-end).
    assert vault_p.read_bytes() == original_vault_bytes, (
        "the original vault is recovered"
    )
    assert sidecar_p.read_bytes() == original_sidecar_bytes, "the original sidecar too"
    assert isinstance(window._dialog, UnlockDialog), "lands on unlock, not a hard error"
    assert service.unlock(bytearray(b"the original master")) is True
    service.lock()


def test_interrupted_restore_recovers_the_wal_siblings_too(qtbot, tmp_path):
    """INV-18 — the recovery path carries the original's WAL siblings back.

    ``_install`` moves them ASIDE with the database and says why: a restored
    database installed beside a WAL belonging to a DIFFERENT database under a
    DIFFERENT key. Only that half was fixed under FIBR-0310 P5. Without the
    move-BACK the recovered original loses any committed-but-not-checkpointed
    tail -- the user's most recent transactions, gone silently, which is why
    this was raised to HIGH on the threat model (FIBR-0313 H4).

    Asserts the bytes arrive and the stale orphan is gone, never that a
    particular loop runs. ``mutation_probe`` is what proves it bites: with the
    ``JOURNAL_SUFFIXES`` half of the reconcile loop removed, the whole backup
    suite stayed green until this test existed.
    """
    from finbreak.ui.main_window import MainWindow

    dest = tmp_path / "dest"
    dest.mkdir()
    vault_p, sidecar_p = dest / "vault.db", dest / "vault.kdf.json"
    original_auth = AuthService(vault_p, sidecar_p)
    original_auth.first_run(bytearray(b"the original master"), "USD")
    original_auth.lock()

    stamp = "20260101T000000"
    # The committed-but-uncheckpointed tail. Distinct per sibling so a fix that
    # moved the wrong one back cannot pass.
    wal_bytes = b"the original's committed WAL frames"
    shm_bytes = b"the original's shared-memory index"
    (dest / f"vault.db.{stamp}.old-wal").write_bytes(wal_bytes)
    (dest / f"vault.db.{stamp}.old-shm").write_bytes(shm_bytes)
    vault_p.rename(dest / f"vault.db.{stamp}.old")
    sidecar_p.rename(dest / f"vault.kdf.json.{stamp}.old")
    # The aborted restore's own orphans, which must NOT survive: they belong to
    # a different database under a different key.
    vault_p.write_bytes(b"a half-installed new vault with no sidecar yet")
    (dest / "vault.db-wal").write_bytes(b"the aborted restore's WAL")

    service = AuthService(vault_p, sidecar_p)
    window = MainWindow(service)
    qtbot.addWidget(window)

    live_wal = dest / "vault.db-wal"
    live_shm = dest / "vault.db-shm"
    got_wal = live_wal.read_bytes() if live_wal.exists() else "absent"
    got_shm = live_shm.read_bytes() if live_shm.exists() else "absent"
    assert got_wal == wal_bytes, (
        "INV-18: the original's WAL must travel back with its database. Left "
        "behind, the recovered vault silently loses every transaction still in "
        "the journal, and the aborted restore's own WAL is left beside it.\n"
        f"  expected: vault.db-wal holding {wal_bytes!r}\n"
        f"  actual:   {got_wal!r}"
    )
    assert got_shm == shm_bytes, (
        "INV-18: the -shm sibling travels back on the same terms as the -wal.\n"
        f"  expected: vault.db-shm holding {shm_bytes!r}\n"
        f"  actual:   {got_shm!r}"
    )
    assert service.unlock(bytearray(b"the original master")) is True, (
        "precondition: the recovered pair must still open, or the assertions "
        "above proved nothing about a usable vault"
    )
    service.lock()


def test_interrupted_restore_clears_an_orphan_wal_the_original_lacked(qtbot, tmp_path):
    """INV-18, the other side: where the original had NO journal, the aborted
    restore's must not be left behind.

    A checkpointed original has no ``-wal`` to carry back, so the move-back
    loop takes its other branch and must REMOVE the live one instead. What is
    sitting there belongs to a different database under a different key, and
    SQLite would try to replay it against the recovered vault. `mutation_probe`
    found this branch uncovered by the leg above, which plants both.
    """
    from finbreak.ui.main_window import MainWindow

    dest = tmp_path / "dest"
    dest.mkdir()
    vault_p, sidecar_p = dest / "vault.db", dest / "vault.kdf.json"
    original_auth = AuthService(vault_p, sidecar_p)
    original_auth.first_run(bytearray(b"the original master"), "USD")
    original_auth.lock()

    stamp = "20260101T000000"
    vault_p.rename(dest / f"vault.db.{stamp}.old")  # no .old-wal beside it
    sidecar_p.rename(dest / f"vault.kdf.json.{stamp}.old")
    vault_p.write_bytes(b"a half-installed new vault with no sidecar yet")
    (dest / "vault.db-wal").write_bytes(b"the aborted restore's WAL, wrong key")

    service = AuthService(vault_p, sidecar_p)
    window = MainWindow(service)
    qtbot.addWidget(window)

    live_wal = dest / "vault.db-wal"
    assert not live_wal.exists(), (
        "INV-18: an orphan journal from the aborted restore must be removed "
        "when the recovered original has none of its own -- it belongs to a "
        "different database under a different key.\n"
        "  expected: no vault.db-wal beside the recovered vault\n"
        f"  actual:   present, holding {live_wal.read_bytes()!r}"
    )
    assert service.unlock(bytearray(b"the original master")) is True, (
        "precondition: the recovered pair must still open"
    )
    service.lock()


@pytest.mark.parametrize("wal_moved", [True, False], ids=["wal-aside", "wal-live"])
def test_interrupted_restore_recovers_a_db_moved_aside_without_its_sidecar(
    qtbot, tmp_path, wal_moved
):
    """FIBR-0383: a crash between ``_install``'s database and sidecar move-aside
    leaves the database under a stamp the sidecar never got. There is no common
    stamp, so nothing recovered it, and ``run()`` told the user to remove the
    files holding their vault. Recover the database; keep the live sidecar.

    ``wal-live`` is the earlier crash point, before the journal moved: the live
    ``-wal`` is the original's own and must survive the recovery. An older
    complete pair is planted too — recovering THAT instead puts a stale sidecar
    over the live one and leaves the newest database aside."""
    from finbreak.ui.main_window import MainWindow

    dest = tmp_path / "dest"
    dest.mkdir()
    vault_p, sidecar_p = dest / "vault.db", dest / "vault.kdf.json"
    older = AuthService(vault_p, sidecar_p)
    older.first_run(bytearray(b"an older master"), "USD")
    older.lock()
    vault_p.rename(dest / "vault.db.20250101T000000.old")
    sidecar_p.rename(dest / "vault.kdf.json.20250101T000000.old")

    original = AuthService(vault_p, sidecar_p)
    original.first_run(bytearray(b"the original master"), "USD")
    original.lock()
    original_db = vault_p.read_bytes()
    original_sidecar = sidecar_p.read_bytes()
    wal_bytes = b"the original's committed WAL frames"
    stamp = "20260101T000000"
    vault_p.rename(dest / f"vault.db.{stamp}.old")
    if wal_moved:
        (dest / f"vault.db.{stamp}.old-wal").write_bytes(wal_bytes)
    else:
        (dest / "vault.db-wal").write_bytes(wal_bytes)

    service = AuthService(vault_p, sidecar_p)
    window = MainWindow(service)
    qtbot.addWidget(window)

    got = vault_p.read_bytes() if vault_p.exists() else "absent"
    assert got == original_db, (
        "FIBR-0383: the database moved aside without its sidecar must come back.\n"
        f"  actual: vault.db {'absent' if got == 'absent' else 'holds other bytes'}"
    )
    assert sidecar_p.read_bytes() == original_sidecar, "the live sidecar is kept"
    live_wal = dest / "vault.db-wal"
    assert (live_wal.read_bytes() if live_wal.exists() else None) == wal_bytes, (
        "the original's journal ends up beside it, whichever side it was on"
    )
    assert isinstance(window._dialog, UnlockDialog), "lands on unlock"
    assert service.unlock(bytearray(b"the original master")) is True
    service.lock()


# --------------------------------------------------------------------------- #
# Review fixes — UI robustness
# --------------------------------------------------------------------------- #
def test_open_restore_tears_down_originating_dialog(qtbot, paths):
    from finbreak.ui.main_window import MainWindow

    auth = _seeded(paths)
    auth.lock()
    window = MainWindow(auth)
    qtbot.addWidget(window)
    qtbot.wait(10)  # let the deferred show fire
    unlock_dialog = window._dialog
    assert isinstance(unlock_dialog, UnlockDialog) and unlock_dialog.isVisible()

    window._open_restore()
    assert isinstance(window._dialog, BackupRestoreDialog), "restore takes the slot"
    assert not unlock_dialog.isVisible(), (
        "the originating unlock dialog is torn down, not left modal over the new one"
    )


def test_export_recovers_cursor_on_engine_error(qtbot, paths, monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
    from sqlcipher3.dbapi2 import DatabaseError

    from finbreak.ui.main_window import MainWindow

    auth = _seeded(paths)
    window = MainWindow(auth)
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._open_backup_export()
    export = window._dialog
    assert isinstance(export, BackupExportDialog)
    export._password.setText(_BACKUP_PW)
    export._confirm.setText(_BACKUP_PW)

    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(paths[0].parent / "x.fbk"), "")),
    )
    warned: list[int] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **k: warned.append(1))
    )

    def boom(self, dest, pw, **k):
        raise DatabaseError("disk full while sqlcipher_export ran")

    monkeypatch.setattr(BackupService, "export_backup", boom)

    window._on_backup_export_requested()
    assert warned == [1], "a SQLCipher engine error is caught and warned, not crashed"
    assert QApplication.overrideCursor() is None, "the wait cursor is always restored"
    auth.lock()


def test_FIBR0394_an_auto_lock_inside_the_save_picker_ends_the_backup(
    qtbot, paths, monkeypatch
):
    """The save picker runs a nested event loop, so the idle auto-lock can fire
    inside it; the backup must then stop quietly, not warn over the lock screen."""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from finbreak.ui.main_window import MainWindow
    from finbreak.ui.unlock import UnlockDialog

    auth = _seeded(paths)
    window = MainWindow(auth)
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._open_backup_export()
    export = window._dialog
    assert isinstance(export, BackupExportDialog)
    export._password.setText(_BACKUP_PW)
    export._confirm.setText(_BACKUP_PW)
    out = paths[0].parent / "x.fbk"

    def _locks_while_open(*a, **k):
        window._lock()  # the idle timer fires while the picker is up
        return str(out), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(_locks_while_open))
    warned: list[int] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **k: warned.append(1))
    )

    window._on_backup_export_requested()
    assert warned == [], "no backup error over the lock screen"
    assert not out.exists()
    assert isinstance(window._dialog, UnlockDialog)


def test_FIBR0404_saving_over_the_vault_is_not_called_too_large(
    qtbot, paths, monkeypatch
):
    """Picking the live vault file as the backup's destination is refused, but
    the window showed the one export BackupError message it knew: "this vault is
    too large to back up". The user is owed the real reason."""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from finbreak.ui.main_window import MainWindow

    auth = _seeded(paths)
    window = MainWindow(auth)
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._open_backup_export()
    export = window._dialog
    assert isinstance(export, BackupExportDialog)
    export._password.setText(_BACKUP_PW)
    export._confirm.setText(_BACKUP_PW)
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(paths[0]), "")),
    )
    warned: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda _parent, _title, text, *a, **k: warned.append(text)),
    )

    window._on_backup_export_requested()

    assert len(warned) == 1
    assert "too large" not in warned[0], warned[0]
    assert "vault itself" in warned[0], warned[0]
    auth.lock()


def test_INV14_export_dialog_handles_oversized_db_without_crashing(
    qtbot, paths, monkeypatch
):
    """FIBR-0313 M1(c) — once export_backup refuses an over-cap intermediate DB it
    raises BackupError, and _on_backup_export_requested's except tuple
    (VaultLockedError, OSError, ValueError, DatabaseError) does not name it:
    BackupError is a sibling FinbreakError, not a subclass of any of those, so it
    would escape the Qt slot uncaught rather than being shown with its own
    message. The generic "choose another location and try again" copy is also
    wrong for this refusal — no other location makes an over-cap vault fit."""
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

    from finbreak.errors import BackupError
    from finbreak.ui.main_window import MainWindow

    auth = _seeded(paths)
    window = MainWindow(auth)
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._open_backup_export()
    export = window._dialog
    assert isinstance(export, BackupExportDialog)
    export._password.setText(_BACKUP_PW)
    export._confirm.setText(_BACKUP_PW)

    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(paths[0].parent / "x.fbk"), "")),
    )
    warned: list[tuple] = []

    def _record_warning(*a, **k):
        warned.append(a)
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "warning", staticmethod(_record_warning))

    def boom(self, dest, pw, **k):
        raise BackupError("intermediate vault.db exceeds MAX_BACKUP_DB_BYTES")

    monkeypatch.setattr(BackupService, "export_backup", boom)

    try:
        window._on_backup_export_requested()
    except BackupError:
        pytest.fail(
            "expected: BackupError caught inside _on_backup_export_requested and "
            "shown via QMessageBox.warning with its own message. "
            "actual: BackupError escaped the Qt slot uncaught."
        )
    assert warned, "expected: QMessageBox.warning called once. actual: not called."
    message = warned[0][-1] if warned[0] else ""
    assert "choose another location" not in str(message).lower(), (
        "expected: an over-cap refusal gets its own message. "
        f"actual: the generic 'choose another location' copy was shown: {message!r}"
    )
    assert QApplication.overrideCursor() is None, "the wait cursor is always restored"
    auth.lock()


def test_reconcile_pairs_old_files_by_stamp(qtbot, tmp_path):
    from finbreak.ui.main_window import MainWindow

    dest = tmp_path / "dest"
    dest.mkdir()
    vp, sp = dest / "vault.db", dest / "vault.kdf.json"
    orig = AuthService(vp, sp)
    orig.first_run(bytearray(b"orig master"), "USD")
    orig.lock()
    ovb, osb = vp.read_bytes(), sp.read_bytes()

    # A stale UNPAIRED db-old at a LATER stamp (from a prior mixed restore), plus the
    # real paired original at an EARLIER stamp. Reconcile must pair by shared stamp,
    # not pick db[-1] (the stale T2) with sidecar[-1] (T1) — that would mismatch.
    (dest / "vault.db.20260102T000000.old").write_bytes(b"stale unpaired newer db-old")
    vp.rename(dest / "vault.db.20260101T000000.old")
    sp.rename(dest / "vault.kdf.json.20260101T000000.old")
    vp.write_bytes(b"a half-installed orphan with no sidecar")  # mixed live state

    service = AuthService(vp, sp)
    window = MainWindow(service)
    qtbot.addWidget(window)

    assert vp.read_bytes() == ovb, "recovered the correctly-paired original vault.db"
    assert sp.read_bytes() == osb, "recovered its matching sidecar (same stamp)"
    assert service.unlock(bytearray(b"orig master")) is True, "the recovered pair opens"
    service.lock()


# --------------------------------------------------------------------------- #
# FIBR-0033 — backup verify: Settings affordance, dialog rendering, and wiring
# --------------------------------------------------------------------------- #
def test_settings_exposes_verify_backup(qtbot, paths):
    auth = _seeded(paths)
    try:
        dialog = SettingsDialog(auth, "ZAR")
        qtbot.addWidget(dialog)
        assert dialog._verify_backup.objectName() == "settings_verify_backup"
        fired: list[int] = []
        dialog.verify_backup_requested.connect(lambda: fired.append(1))
        dialog._verify_backup.click()
        assert fired == [1], "the button requests a backup verify"
    finally:
        auth.lock()


def test_verify_dialog_renders_success(qtbot):
    from finbreak.ui.backup_verify import BackupVerifyDialog

    dialog = BackupVerifyDialog()
    qtbot.addWidget(dialog)
    dialog.show_result(
        VerifyResult(
            ok=True,
            schema_version=10,
            table_counts={"transactions": 3, "accounts": 1},
            reason=None,
        )
    )
    text = dialog._result.text()
    assert "10" in text, "the as-migrated schema version is shown"
    assert "3" in text and "transactions" in text, "a friendly transaction count shows"
    assert "accounts" in text, "other tables show as the raw table: count list"


def test_FIBR0404_one_transaction_is_not_transactions(qtbot, translate_one):
    """The count line was tr("{n} transactions."), which has no plural form, so
    a backup holding one read "1 transactions.". A catalog can only fix that
    for a %n string."""
    from finbreak.ui.backup_verify import BackupVerifyDialog

    translate_one("BackupVerifyDialog", "%Ln transaction(s).", "%Ln transaction.")
    dialog = BackupVerifyDialog()
    qtbot.addWidget(dialog)
    dialog.show_result(
        VerifyResult(
            ok=True, schema_version=10, table_counts={"transactions": 1}, reason=None
        )
    )
    assert "1 transaction." in dialog._result.text(), dialog._result.text()


def test_verify_dialog_renders_failure(qtbot):
    from finbreak.ui.backup_verify import BackupVerifyDialog

    dialog = BackupVerifyDialog()
    qtbot.addWidget(dialog)
    dialog.show_result(
        VerifyResult(
            ok=False, schema_version=None, table_counts=None, reason="wrong_password"
        )
    )
    text = dialog._result.text()
    assert text, "a failure reason is shown"
    assert "password" in text.lower(), "the wrong-password reason names the password"


def test_verify_wiring_runs_service_and_renders(qtbot, paths, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from finbreak.ui.backup_verify import BackupVerifyDialog
    from finbreak.ui.main_window import MainWindow

    auth = _seeded(paths)
    window = MainWindow(auth)
    qtbot.addWidget(window)
    window._enter_unlocked()

    # The Settings "Verify backup…" signal opens the verify dialog.
    window._open_settings()
    assert isinstance(window._dialog, SettingsDialog)
    window._dialog.verify_backup_requested.emit()
    dialog = window._dialog
    assert isinstance(dialog, BackupVerifyDialog), "verify signal opens the dialog"

    dialog._source_field.setText(str(paths[0].parent / "backup.fbk"))
    dialog._backup_password.setText(_BACKUP_PW)

    calls: list[tuple] = []
    result = VerifyResult(
        ok=True, schema_version=10, table_counts={"transactions": 0}, reason=None
    )

    def fake_verify(self, src, pw, **k):
        calls.append((src, pw))
        return result

    monkeypatch.setattr(BackupService, "verify_backup", fake_verify)

    dialog.verify_requested.emit()  # the dialog asks the shell to verify

    assert len(calls) == 1, "the shell invokes BackupService.verify_backup once"
    assert str(calls[0][0]) == str(paths[0].parent / "backup.fbk")
    assert calls[0][1] == _BACKUP_PW
    assert "10" in dialog._result.text(), "the VerifyResult is rendered in the dialog"
    assert QApplication.overrideCursor() is None, "the wait cursor is always restored"
    auth.lock()


def test_FIBR0327_a_failed_recovery_routes_rather_than_crashing_startup(
    qtbot, tmp_path, monkeypatch
):
    """FIBR-0327 — the recovery runs inside ``MainWindow.__init__``, on a vault
    that is mid-surgery, and its ``os.replace`` calls were unguarded.

    A read-only or full data directory therefore made an OSError the app's whole
    startup: unlaunchable, with a traceback, at the moment the user most needs it
    to say something useful. Leaving the mixed pair alone instead routes to
    ``run()``'s ``VaultStateError`` branch, which names the situation.

    ``os.replace`` either renames or does nothing, so the ``*.old`` copies survive
    a failed run and a retry once the directory is writable recovers then. That is
    asserted, because a recovery that half-happens is worse than one that does
    not.
    """
    import finbreak.ui.main_window as mw

    dest = tmp_path / "dest"
    dest.mkdir()
    vault_p, sidecar_p = dest / "vault.db", dest / "vault.kdf.json"
    original_auth = AuthService(vault_p, sidecar_p)
    original_auth.first_run(bytearray(b"the original master"), "USD")
    original_auth.lock()
    original_vault_bytes = vault_p.read_bytes()
    old_db = dest / "vault.db.20260101T000000.old"
    old_sidecar = dest / "vault.kdf.json.20260101T000000.old"
    vault_p.rename(old_db)
    sidecar_p.rename(old_sidecar)
    vault_p.write_bytes(b"a half-installed new vault with no sidecar yet")

    def refuse(*_args, **_kwargs):
        raise OSError(30, "Read-only file system")

    # A scoped patch, never monkeypatch.undo(): undo() also lifts the autouse
    # window_ini redirect, and the MainWindow below then writes the real INI.
    with monkeypatch.context() as scoped:
        scoped.setattr(mw.os, "replace", refuse)
        service = AuthService(vault_p, sidecar_p)
        with pytest.raises(VaultStateError):
            mw.MainWindow(service)  # the mixed pair is reported, not a traceback

    assert old_db.exists() and old_sidecar.exists(), (
        "FIBR-0327: a failed recovery must leave the *.old copies intact, or the "
        "retry has nothing to recover from"
    )

    # The retry, once the directory is writable again, still recovers.
    window = mw.MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(window)
    assert vault_p.read_bytes() == original_vault_bytes


def test_a_blocked_recovery_tells_the_user_why_and_not_to_delete(
    qtbot, tmp_path, monkeypatch, app_run_isolation
):
    """Full audit 2026-09-27 row 37 (delivery A3) — the startup message for a
    restore the app could not finish undoing.

    It was the generic mixed-pair text: "incomplete or corrupt … Remove the partial
    data files to start over". That says nothing about an interrupted restore or a
    folder that cannot be written, and its advice steers the user to delete data
    that a retry would recover. Driven through the real ``run()`` and
    ``MainWindow``, with only ``os.replace`` refused, so the test sees what the
    user sees.
    """
    import finbreak.ui.main_window as mw
    from finbreak import app as app_mod

    dest = tmp_path / "dest"
    dest.mkdir()
    vault_p, sidecar_p = dest / "vault.db", dest / "vault.kdf.json"
    original_auth = AuthService(vault_p, sidecar_p)
    original_auth.first_run(bytearray(b"the original master"), "USD")
    original_auth.lock()
    vault_p.rename(dest / "vault.db.20260101T000000.old")
    sidecar_p.rename(dest / "vault.kdf.json.20260101T000000.old")
    vault_p.write_bytes(b"a half-installed new vault with no sidecar yet")

    def refuse(*_args, **_kwargs):
        raise OSError(30, "Read-only file system")

    shown: list[str] = []
    with monkeypatch.context() as scoped:
        scoped.setattr(mw.os, "replace", refuse)
        scoped.setattr(app_mod.paths, "vault_path", lambda: vault_p)
        scoped.setattr(app_mod.paths, "sidecar_path", lambda: sidecar_p)
        scoped.setattr(
            app_mod.single_instance, "another_instance_is_running", lambda _n: False
        )
        scoped.setattr(
            app_mod.QMessageBox,
            "critical",
            lambda _parent, _title, text, *a, **k: shown.append(text),
        )
        assert app_mod.run([]) == 1

    assert len(shown) == 1
    message = shown[0]
    assert "restor" in message.lower(), message  # says a restore was interrupted
    assert str(dest) in message, message  # says where the kept copies are
    # Not only the ".old" files: a sidecar already back, and journals kept as
    # ".old-wal", do not end in ".old" (FIBR-0575).
    assert "every file" in message and ".old" not in message, message
    assert "delete" in message.lower(), message
    assert "start over" not in message.lower(), message
    assert "remove" not in message.lower(), message


def test_the_recovered_original_pair_is_made_durable(qtbot, tmp_path, monkeypatch):
    """FIBR-0314 — the interrupted-restore recovery must fsync its directory.

    ``_reconcile_interrupted_restore`` is the ONLY path that exists to recover
    from a crashed restore, and it ended in bare ``os.replace`` calls. The rename
    is atomic, but POSIX does not guarantee the directory ENTRY it creates reaches
    stable storage — so a power loss just after the recovery could revert it, on
    the one path whose whole job is surviving one.

    Same rule as ``backup._install`` (M2) and
    ``vault_migration.restore_rollback_copy`` (M3), which already call
    ``crypto.fsync_dir``. This was the last site in that family; the bullet had
    expected FIBR-0313 H4 to carry it, and H4 landed as FIBR-0318 without it.

    Records the real ``os.fsync`` and filters to THIS vault's directory by
    ``(st_dev, st_ino)``, so an unrelated flush elsewhere in startup cannot
    satisfy it. Asserts ordering — the flush must come after the last rename,
    since flushing before it commits nothing.
    """
    import os
    import stat
    from pathlib import Path

    from finbreak.ui.main_window import MainWindow

    dest = tmp_path / "dest"
    dest.mkdir()
    vault_p, sidecar_p = dest / "vault.db", dest / "vault.kdf.json"
    original_auth = AuthService(vault_p, sidecar_p)
    original_auth.first_run(bytearray(b"the original master"), "USD")
    original_auth.lock()
    # The interrupted-restore signature: a mixed live pair over complete *.old.
    vault_p.rename(dest / "vault.db.20260101T000000.old")
    sidecar_p.rename(dest / "vault.kdf.json.20260101T000000.old")
    vault_p.write_bytes(b"a half-installed new vault with no sidecar yet")

    st = os.stat(dest)
    dest_id = (st.st_dev, st.st_ino)
    events: list[tuple[str, str]] = []
    real_replace, real_fsync = os.replace, os.fsync

    def recording_replace(src, dst, **kwargs):  # type: ignore[no-untyped-def]
        if Path(dst).parent == dest:
            events.append(("replace", Path(dst).name))
        return real_replace(src, dst, **kwargs)

    def recording_fsync(fd):  # type: ignore[no-untyped-def]
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == dest_id:
            events.append(("fsync_dir", "data dir"))
        return real_fsync(fd)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "replace", recording_replace)
        scoped.setattr(os, "fsync", recording_fsync)
        window = MainWindow(AuthService(vault_p, sidecar_p))
        qtbot.addWidget(window)

    replaces = [i for i, event in enumerate(events) if event[0] == "replace"]
    assert replaces, (
        "precondition: the reconcile must actually have renamed something into "
        "this directory, or there is no durability to assert.\n"
        f"  actual event order: {events}"
    )
    assert vault_p.read_bytes() != b"a half-installed new vault with no sidecar yet", (
        "precondition: the orphan must have been replaced by the recovered "
        "original, or the reconcile did not do its job and this leg is vacuous."
    )
    last_replace = replaces[-1]
    assert any(
        i > last_replace
        for i, event in enumerate(events)
        if event == ("fsync_dir", "data dir")
    ), (
        "FIBR-0314: the recovered pair's renames must be flushed to their "
        "directory, or a power loss just after the one recovery path that "
        "exists can revert it. A flush BEFORE the last rename commits nothing, "
        "so the order is part of the assertion.\n"
        f"  expected: a data-directory fsync after index {last_replace}\n"
        f"  actual event order: {events}"
    )


@pytest.mark.parametrize("field", ["_source_field", "_backup_password"])
def test_FIBR0499_a_verdict_is_cleared_when_its_inputs_change(qtbot, field):
    """A verdict sat on after the user picked another file, so the dialog said
    "Backup is readable" beside a file nobody had checked."""
    from finbreak.ui.backup_verify import BackupVerifyDialog

    dialog = BackupVerifyDialog()
    qtbot.addWidget(dialog)
    dialog._source_field.setText("/backups/a.fbk")
    dialog._backup_password.setText(_BACKUP_PW)
    dialog.show_result(
        VerifyResult(ok=True, schema_version=10, table_counts={}, reason=None)
    )
    assert dialog._result.text(), "precondition: a verdict is showing"

    getattr(dialog, field).setText("something else")

    assert dialog._result.text() == "", (
        f"changing {field} left the previous verdict showing.\n"
        f"  actual: {dialog._result.text()!r}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0580 — start-time recovery says what it did
# --------------------------------------------------------------------------- #
def _notice(window) -> str:
    from PySide6.QtWidgets import QLabel

    assert isinstance(window._dialog, UnlockDialog)
    label = window._dialog.findChild(QLabel, "unlock_notice")
    assert label is not None
    return "" if label.isHidden() else label.text()


def test_FIBR0580_a_recovered_vault_says_which_password_opens_it(qtbot, tmp_path):
    """The old vault came back with no word, so the new password looked wrong."""
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, _original = _broken_off(qtbot, tmp_path, older_set=False)
    window = MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(window)
    text = _notice(window)
    assert "before the last restore" in text and "master password" in text, text
    assert "restore your backup again" in text, text

    window._show_unlock()
    assert _notice(window) == text, "kept until a vault is open"
    again = MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(again)
    assert _notice(again) == text, "a user who is refused may well restart finbreak"

    again._service.unlock(bytearray(_PW))
    again._on_recovery_unlocked()  # opened, though its new password is still owed
    again._lock()
    assert _notice(again) == ""
    last = MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(last)
    assert _notice(last) == "", "nor at the next start"


def test_FIBR0580_a_finished_first_restore_names_the_new_password(
    qtbot, tmp_path, monkeypatch
):
    from finbreak.ui.main_window import MainWindow

    dest = _crash_a_first_restore(qtbot, tmp_path, monkeypatch)
    service = AuthService(dest / "vault.db", dest / "vault.kdf.json")
    window = MainWindow(service)
    qtbot.addWidget(window)
    text = _notice(window)
    assert "new master password" in text, text

    assert service.unlock(bytearray(_M2, "utf-8"))
    window._enter_unlocked()
    window._lock()
    assert _notice(window) == "", "said once, not at every lock"


def test_FIBR0580_a_later_restore_ends_the_notice(qtbot, tmp_path, monkeypatch):
    """It names the old vault's password, which a finished restore replaces."""
    from finbreak.ui import main_window

    fbk = _make_fbk(tmp_path)
    vault_p, sidecar_p, _original = _broken_off(qtbot, tmp_path, older_set=False)
    window = main_window.MainWindow(AuthService(vault_p, sidecar_p))
    qtbot.addWidget(window)
    assert _notice(window), "precondition: recovery ran"
    window._open_restore()
    dialog = window._dialog
    assert isinstance(dialog, BackupRestoreDialog)
    dialog._source_field.setText(str(fbk))
    dialog._backup_password.setText(_BACKUP_PW)
    dialog._new_master.setText(_M2)
    dialog._confirm_master.setText(_M2)
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *a: None)
    monkeypatch.setattr(window, "_unlock_restored", lambda _password: False)
    window._on_restore_requested()
    assert _notice(window) == ""


def test_FIBR0580_an_ordinary_start_says_nothing(qtbot, paths):
    from finbreak.ui.main_window import MainWindow

    _seeded(paths).lock()
    window = MainWindow(AuthService(*paths))
    qtbot.addWidget(window)
    assert _notice(window) == ""


# --------------------------------------------------------------------------- #
# FIBR-0577 — the copy kept from before an upgrade
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("names", "asks"),
    [
        (["vault.db.pre-v2", "vault.kdf.json.pre-v2"], True),
        (["vault.db.pre-v2"], False),  # half a pair opens nothing
        (["vault.db.migrating"], True),  # its key is in the live sidecar
    ],
    ids=["whole pair", "half a pair", "half-done upgrade"],
)
def test_FIBR0577_a_restore_asks_before_it_deletes_the_pre_upgrade_copy(
    qtbot, tmp_path, monkeypatch, names, asks
):
    """A finished restore deletes the pair an upgrade kept, and with a damaged live
    vault that can be the only good copy."""
    from finbreak.ui import main_window

    window, service, dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    for name in names:
        (dest / name).write_bytes(b"the vault before the upgrade")
    before = _files(dest)
    asked: list[str] = []

    def ask(_parent, _title, text, *_a):
        asked.append(text)
        return main_window.QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(main_window.QMessageBox, "warning", ask)
    window._on_restore_requested()
    if asks:
        assert len(asked) == 1 and str(dest) in asked[0], asked
        assert _files(dest) == before
    else:
        assert asked == []
        service.lock()


# --------------------------------------------------------------------------- #
# FIBR-0578 — a rollback journal belongs to its database
# --------------------------------------------------------------------------- #
def _hot_journal(folder) -> bytes:
    """The journal of another plain database whose process died mid-write."""
    from sqlcipher3 import dbapi2

    folder.mkdir()
    conn = dbapi2.connect(str(folder / "other.db"))
    conn.execute("CREATE TABLE t(x)")
    conn.executemany("INSERT INTO t VALUES (?)", [("x" * 900,) for _ in range(200)])
    conn.commit()
    conn.execute("PRAGMA cache_size = 1")  # spills, which syncs the journal
    conn.execute("UPDATE t SET x = 'y' || x")
    data = (folder / "other.db-journal").read_bytes()
    conn.rollback()
    conn.close()
    assert data[:8] == bytes.fromhex("d9d505f920a163d7"), "precondition: it is hot"
    return data


def test_FIBR0578_a_leftover_journal_does_not_damage_the_restored_vault(
    qtbot, tmp_path, monkeypatch
):
    from finbreak.ui import main_window

    told: list[str] = []
    monkeypatch.setattr(
        main_window.QMessageBox, "warning", lambda _p, _t, text: told.append(text)
    )
    window, service, dest = _restore_window(qtbot, tmp_path, over_a_vault=True)
    journal = _hot_journal(tmp_path / "other")
    (dest / "vault.db-journal").write_bytes(journal)
    window._on_restore_requested()

    assert told == [] and service.vault.is_open, "the restored vault opens"
    names = service.vault.connection.execute("SELECT name FROM accounts").fetchall()
    assert ("From the backup",) in names
    service.lock()
    kept = [p for p in dest.iterdir() if p.name.endswith(".old-journal")]
    assert [p.read_bytes() for p in kept] == [journal], "moved with its own database"


def test_FIBR0578_recovery_brings_the_journal_back(qtbot, tmp_path):
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, original = _broken_off(qtbot, tmp_path, older_set=False)
    dest = vault_p.parent
    (dest / "vault.db.20260101T000000000000.old-journal").write_bytes(b"its journal")
    (dest / "vault.db-journal").write_bytes(b"the half-installed one's")
    qtbot.addWidget(MainWindow(AuthService(vault_p, sidecar_p)))
    files = _files(dest)
    assert {n: files[n] for n in original} == original
    assert files["vault.db-journal"] == b"its journal"


def test_FIBR0578_recovery_sets_a_stray_journal_aside(qtbot, tmp_path):
    from finbreak.ui.main_window import MainWindow

    vault_p, sidecar_p, _original = _broken_off(qtbot, tmp_path, older_set=False)
    dest = vault_p.parent
    (dest / "vault.db-journal").write_bytes(b"the half-installed one's")
    qtbot.addWidget(MainWindow(AuthService(vault_p, sidecar_p)))
    assert not (dest / "vault.db-journal").exists()
    kept = [
        n for n, data in _files(dest).items() if data == b"the half-installed one's"
    ]
    assert len(kept) == 1 and kept[0].endswith(".aside"), kept


def test_FIBR0578_the_pre_upgrade_copy_is_not_put_beside_a_stray_journal(paths):
    from finbreak.services import vault_migration

    vault_p, sidecar_p = paths
    for path in paths:
        path.write_bytes(b"live")
        path.with_name(path.name + ".pre-v2").write_bytes(b"copy")
    vault_p.with_name("vault.db-journal").write_bytes(b"the live one's")
    vault_migration.restore_rollback_copy(vault_p, sidecar_p)
    assert _files(vault_p.parent) == {"vault.db": b"copy", "vault.kdf.json": b"copy"}


def test_FIBR0587_a_damaged_backup_is_said_to_be_damaged(qtbot, tmp_path, monkeypatch):
    """ "Check the file and the backup password" sent the user to retype a
    password that was right."""
    from finbreak.errors import BackupDamagedError
    from finbreak.services import backup
    from finbreak.ui import main_window
    from finbreak.ui.main_window import MainWindow

    fbk = _make_fbk(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    window = MainWindow(AuthService(dest / "vault.db", dest / "vault.kdf.json"))
    qtbot.addWidget(window)
    window._open_restore()
    restore = window._dialog
    assert isinstance(restore, BackupRestoreDialog)
    restore._source_field.setText(str(fbk))
    restore._backup_password.setText(_BACKUP_PW)
    restore._new_master.setText(_M2)
    restore._confirm_master.setText(_M2)

    def damaged(*_args, **_kwargs):
        raise BackupDamagedError("a page is damaged")

    monkeypatch.setattr(backup.BackupService, "restore_backup", damaged)
    shown: list[str] = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "warning",
        lambda _parent, _title, text, *_a, **_k: shown.append(text),
    )

    window._on_restore_requested()

    assert len(shown) == 1 and "damaged" in shown[0], shown
    assert "password" not in shown[0], shown
    assert window._dialog is restore, "the dialog stays open for another backup"
