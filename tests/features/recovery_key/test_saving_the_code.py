"""INV-28 — "Save to a file" never leaves the user a saved code that opens nothing.

Why this exists: Save runs BEFORE Keep or Decline, and it suggested the same
file name every time. On Settings' Replace and on the post-recovery offer, a
user could save over the file holding their LIVE code, then press "Keep my
existing recovery code" — the old code stayed live and its only saved copy now
held a code no slot opens. First run had the same shape: Save, then Decline,
left a file holding a dead code. And the write truncated the file before
writing it, so a failure part-way left neither code (full audit 2026-09-27,
code lane 15; FIBR-0367 row 35).

So: a Decline after a Save asks first, and "Keep the new code" makes the saved
file the working one; the suggested name carries the day; the file is replaced
whole or not at all.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from _recovery_helpers import (
    MASTER_PASSWORD,
    code_secret,
    create_vault,
    opens_with,
    read_v2_sidecar,
    unwrap_slot,
)
from PySide6.QtWidgets import QMessageBox

from finbreak import crypto
from finbreak.services.auth import AuthService
from finbreak.services.recovery_code import generate_code
from finbreak.ui import recovery_key as recovery_module
from finbreak.ui.recovery_key import RecoveryCodeDialog, build_recovery_offer

pytestmark = pytest.mark.features


@pytest.fixture
def service(paths: tuple[Path, Path]) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    create_vault(svc, MASTER_PASSWORD)  # first run: no recovery slot yet
    yield svc
    svc.lock()


def _save_to(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    monkeypatch.setattr(
        recovery_module.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(target), "")),
    )


def _offer_saved_to(
    qtbot: Any, service: AuthService, monkeypatch: Any, target: Path
) -> tuple[RecoveryCodeDialog, str]:
    code = generate_code()
    dialog = build_recovery_offer(service, code)
    qtbot.addWidget(dialog)
    dialog.show()
    _save_to(monkeypatch, target)
    dialog._save()
    assert target.read_text(encoding="utf-8") == code + "\n", (
        "precondition: Save must have written the code"
    )
    return dialog, code


def _capture_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A real warning box blocks a headless run until the test times out."""
    titles: list[str] = []
    monkeypatch.setattr(
        recovery_module.QMessageBox,
        "warning",
        staticmethod(lambda _parent, title, _text: titles.append(title)),
    )
    return titles


def _decline_check(dialog: RecoveryCodeDialog) -> QMessageBox | None:
    return dialog.findChild(QMessageBox, "recovery_code_decline_check")


def _press(box: QMessageBox, label_part: str) -> None:
    for button in box.buttons():
        if label_part.lower() in button.text().lower():
            button.click()
            return
    raise AssertionError(
        f"no button containing {label_part!r}: {[b.text() for b in box.buttons()]}"
    )


def test_declining_after_a_save_asks_first(
    qtbot: Any, service: AuthService, monkeypatch: Any, tmp_path: Path
) -> None:
    target = tmp_path / "code.txt"
    dialog, _code = _offer_saved_to(qtbot, service, monkeypatch, target)
    finished: list[int] = []
    dialog.finished.connect(finished.append)

    dialog.reject()  # the Decline button, Escape and the window [X] all land here

    box = _decline_check(dialog)
    assert box is not None and box.isVisible(), (
        "declining after a Save went straight through, leaving a saved file "
        "that holds a code which will open nothing"
    )
    assert str(target) in box.text(), "the question must name the saved file"
    assert finished == [], "the offer must still be open while the user decides"


def test_keeping_the_new_code_makes_the_saved_file_the_working_one(
    qtbot: Any,
    service: AuthService,
    monkeypatch: Any,
    tmp_path: Path,
    paths: tuple[Path, Path],
) -> None:
    target = tmp_path / "code.txt"
    dialog, _code = _offer_saved_to(qtbot, service, monkeypatch, target)
    dialog.reject()
    box = _decline_check(dialog)
    assert box is not None, "precondition: the question must be asked"

    _press(box, "keep the new code")

    saved = target.read_text(encoding="utf-8").strip()
    vault_path, sidecar_path = paths
    key = unwrap_slot(code_secret(saved), read_v2_sidecar(sidecar_path), "recovery")
    assert opens_with(vault_path, sidecar_path, key), (
        "after 'Keep the new code', the code in the saved file must open the vault"
    )


def test_declining_anyway_writes_no_slot(
    qtbot: Any, service: AuthService, monkeypatch: Any, tmp_path: Path
) -> None:
    dialog, _code = _offer_saved_to(qtbot, service, monkeypatch, tmp_path / "c.txt")
    finished: list[int] = []
    dialog.finished.connect(finished.append)
    dialog.reject()
    box = _decline_check(dialog)
    assert box is not None, "precondition: the question must be asked"

    _press(box, "decline anyway")

    assert finished == [0], "Decline anyway must close the offer as declined"
    assert not service.has_recovery_key(), "Decline must write no recovery slot"


def test_go_back_leaves_the_offer_open(
    qtbot: Any, service: AuthService, monkeypatch: Any, tmp_path: Path
) -> None:
    dialog, _code = _offer_saved_to(qtbot, service, monkeypatch, tmp_path / "c.txt")
    finished: list[int] = []
    dialog.finished.connect(finished.append)
    dialog.reject()
    box = _decline_check(dialog)
    assert box is not None, "precondition: the question must be asked"

    _press(box, "go back")

    assert finished == [], "Go back must return to the code, deciding nothing"
    assert dialog.isVisible()
    assert not service.has_recovery_key()


def test_declining_without_a_save_asks_nothing(
    qtbot: Any, service: AuthService
) -> None:
    dialog = build_recovery_offer(service, "ABCD-EFGH-JKMN-PQRS-TVWX-YZ01-2345")
    qtbot.addWidget(dialog)
    finished: list[int] = []
    dialog.finished.connect(finished.append)
    dialog.show()

    dialog.reject()

    assert _decline_check(dialog) is None
    assert finished == [0]


def test_the_suggested_file_name_carries_the_day(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same fixed name every time made the live code's file the default
    target of every later save."""
    suggested: list[str] = []

    def capture(*args: Any, **_kwargs: Any) -> tuple[str, str]:
        suggested.append(args[2])
        return "", ""  # the user cancels

    monkeypatch.setattr(
        recovery_module.QFileDialog, "getSaveFileName", staticmethod(capture)
    )
    monkeypatch.setattr(recovery_module, "app_today", lambda: date(2031, 1, 2))
    dialog = RecoveryCodeDialog("ABCD-EFGH-JKMN-PQRS-TVWX-YZ01-2345")
    qtbot.addWidget(dialog)
    dialog._save()

    assert suggested == ["finbreak-recovery-code-2031-01-02.txt"]


def test_a_failed_write_leaves_the_existing_file_whole(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Truncate-then-write: a failure part-way lost the file's old contents,
    which may be the user's only copy of the code that works."""
    target = tmp_path / "code.txt"
    target.write_text("THE-CODE-THAT-WORKS\n", encoding="utf-8")
    _save_to(monkeypatch, target)

    real_fdopen = os.fdopen

    class _FailingHandle:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def __enter__(self) -> _FailingHandle:
            return self

        def __exit__(self, *exc: Any) -> None:
            self._handle.close()

        def write(self, _text: str) -> int:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(
        os,
        "fdopen",
        lambda fd, *a, **k: _FailingHandle(real_fdopen(fd, *a, **k)),
    )
    warnings = _capture_warnings(monkeypatch)
    dialog = RecoveryCodeDialog("ABCD-EFGH-JKMN-PQRS-TVWX-YZ01-2345")
    qtbot.addWidget(dialog)
    dialog._save()

    assert warnings, "precondition: the write must actually have failed"
    assert target.read_text(encoding="utf-8") == "THE-CODE-THAT-WORKS\n", (
        "a failed save destroyed the file it was saving over"
    )
    assert sorted(p.name for p in tmp_path.iterdir()) == ["code.txt"], (
        "a failed save left a partial file behind"
    )


@pytest.mark.skipif(os.name != "posix", reason="symlinks are a POSIX question here")
def test_a_leftover_temp_link_is_removed_never_written_through(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The code goes through a temp file beside the chosen name, and a crashed
    save leaves one. Something at such a name, a link included, must be
    removed by the next save and never written through: that would put the
    code in someone else's file."""
    target = tmp_path / "code.txt"
    decoy = tmp_path / "someone-elses-file.txt"
    decoy.write_text("not the user's\n", encoding="utf-8")
    leftover = tmp_path / "code.txt.0123456789abcdef.tmp"
    leftover.symlink_to(decoy)
    _save_to(monkeypatch, target)
    warnings = _capture_warnings(monkeypatch)

    code = "ABCD-EFGH-JKMN-PQRS-TVWX-YZ01-2345"
    dialog = RecoveryCodeDialog(code)
    qtbot.addWidget(dialog)
    dialog._save()

    assert warnings == [], f"a leftover must be cleared, not refused: {warnings}"
    assert decoy.read_text(encoding="utf-8") == "not the user's\n"
    assert not leftover.is_symlink(), "the leftover outlived the save"
    assert target.read_text(encoding="utf-8") == code + "\n"
    assert not target.is_symlink()
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name != "posix", reason="symlinks are a POSIX question here")
def test_a_link_planted_at_the_temp_name_is_refused(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The temp name is random (FIBR-0544); it is pinned here to the name a
    link was planted at, as someone who guessed it in a shared directory
    would. The save must fail, never redirect the code into another file."""
    target = tmp_path / "code.txt"
    decoy = tmp_path / "someone-elses-file.txt"
    decoy.write_text("not the user's\n", encoding="utf-8")
    (tmp_path / ("code.txt." + "0" * 16 + ".tmp")).symlink_to(decoy)
    _save_to(monkeypatch, target)
    warnings = _capture_warnings(monkeypatch)
    monkeypatch.setattr(crypto.secrets, "token_hex", lambda _n: "0" * 16)

    dialog = RecoveryCodeDialog("ABCD-EFGH-JKMN-PQRS-TVWX-YZ01-2345")
    qtbot.addWidget(dialog)
    dialog._save()

    assert decoy.read_text(encoding="utf-8") == "not the user's\n", (
        "the code was written through a link planted at the temp name"
    )
    assert warnings, "the save must be refused and the user told"
    assert not target.exists()


# --------------------------------------------------------------------------- #
# FIBR-0395 — a failure is told in translated words, never in the exception's
# own English text (design.md § i18n). The marker stands in for that text.
# --------------------------------------------------------------------------- #
_RAW = "RAW-ENGLISH-EXCEPTION-TEXT"


def _capture_warning_texts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    texts: list[str] = []
    monkeypatch.setattr(
        recovery_module.QMessageBox,
        "warning",
        staticmethod(lambda _parent, _title, text: texts.append(text)),
    )
    return texts


def test_FIBR0395_a_failed_save_names_no_raw_error(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fail(target: Path, code: str) -> None:
        raise OSError(_RAW)

    monkeypatch.setattr(recovery_module, "_write_code_file", _fail)
    _save_to(monkeypatch, tmp_path / "code.txt")
    texts = _capture_warning_texts(monkeypatch)
    dialog = RecoveryCodeDialog("ABCD-EFGH-JKMN-PQRS-TVWX-YZ01-2345")
    qtbot.addWidget(dialog)
    dialog._save()

    assert len(texts) == 1 and "could not write" in texts[0]
    assert _RAW not in texts[0]


def test_FIBR0395_a_failed_keep_names_no_raw_error(
    service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(self: AuthService, code: str) -> None:
        raise RuntimeError(_RAW)

    monkeypatch.setattr(AuthService, "add_recovery_key", _fail)
    texts = _capture_warning_texts(monkeypatch)
    assert recovery_module.keep_recovery_code(service, generate_code()) is False

    assert len(texts) == 1 and "recovery code" in texts[0]
    assert _RAW not in texts[0]


def test_FIBR0395_a_failed_new_password_names_no_raw_error(
    qtbot: Any, service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(self: AuthService, password: bytearray) -> None:
        raise RuntimeError(_RAW)

    monkeypatch.setattr(AuthService, "set_master_password", _fail)
    dialog = recovery_module.NewMasterPasswordDialog(service)
    qtbot.addWidget(dialog)
    dialog._password.setText("a new password")
    dialog._confirm.setText("a new password")
    dialog._on_submit()

    shown = dialog._error.text()
    assert "could not be set" in shown.lower()
    assert _RAW not in shown
