"""The two dialogs the recovery key needs (FIBR-0019 § 4.5 step 8, § 4.6 step 4).

Both are here rather than in ``first_run.py`` because neither belongs to first
run alone: the code display is shown at vault creation, after a migration (D7)
and by Settings' **Add** / **Replace** (§ 4.7), and the new-password step is
reached only from a recovery unlock (D6) — which is not first run either.

``RecoveryCodeDialog`` shows the code **once**. Nothing retains it — INV-5
forbids the app persisting it of its own accord, and the single exception is the
file the user names here, at the moment of display. That is the user storing
their own credential, not the app keeping it, and the difference between the two
is what INV-5 is about.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSize, Qt, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QGuiApplication,
    QKeyEvent,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finbreak.crypto import fsync_dir, replace_owner_only
from finbreak.datetime_format import today as app_today
from finbreak.errors import VaultLockedError
from finbreak.services.auth import DEFAULT_CLIPBOARD_CLEAR_SECONDS, AuthService
from finbreak.services.recovery_code import CODE_SYMBOLS, format_code, generate_code
from finbreak.ui._clipboard import ClipboardAutoClear
from finbreak.ui._unlock_throttle import (
    CHECK_FAULTS,
    UnlockThrottle,
    check_fault_message,
    refused_message,
)
from finbreak.ui._widgets import PasswordStrengthLabel

# ``QObject.tr`` needs an instance and several helpers here are module-level
# functions, so their strings go through ``QCoreApplication.translate`` with an
# explicit context. BOTH arguments are written out at every call. Measured
# 2026-08-25: pyside6-lupdate extracts neither a constant context nor a call
# routed through a wrapper function, so the one-argument `_tr` helper this
# replaces produced an empty catalog for all eight of its sites (FIBR-0310 R3).

# Every key that would select text in the recovery-code display. Standard keys
# rather than literal chords, so each platform's own binding is the one matched.
_SELECTING_KEYS = (
    QKeySequence.StandardKey.SelectAll,
    QKeySequence.StandardKey.SelectNextChar,
    QKeySequence.StandardKey.SelectPreviousChar,
    QKeySequence.StandardKey.SelectNextWord,
    QKeySequence.StandardKey.SelectPreviousWord,
    QKeySequence.StandardKey.SelectStartOfLine,
    QKeySequence.StandardKey.SelectEndOfLine,
    QKeySequence.StandardKey.SelectStartOfBlock,
    QKeySequence.StandardKey.SelectEndOfBlock,
    QKeySequence.StandardKey.SelectStartOfDocument,
    QKeySequence.StandardKey.SelectEndOfDocument,
    QKeySequence.StandardKey.SelectNextLine,
    QKeySequence.StandardKey.SelectPreviousLine,
    QKeySequence.StandardKey.SelectNextPage,
    QKeySequence.StandardKey.SelectPreviousPage,
)


log = logging.getLogger(__name__)


class RecoveryCodeDialog(QDialog):
    """Show a freshly generated recovery code, with **Keep** and **Decline**.

    Emits ``accepted`` for Keep and ``rejected`` for Decline; the slot write
    hangs off the first, via :func:`build_recovery_offer`. Nothing is written on
    Decline — § 4.5 defers the recovery-slot write to step 9 precisely so
    declining writes nothing rather than writing and then deleting, which would
    put a declined code's slot on disk in a file INV-12 asserts does not carry
    one.

    Shown by the caller, never with ``exec()``: see :func:`build_recovery_offer`.
    """

    # Emitted once the recovery slot has actually been WRITTEN — deliberately
    # not `accepted`, which fires on the button. :func:`build_recovery_offer`
    # is what emits it, because it is what performs the write
    # (FIBR-0307 finding 13).
    saved = Signal()

    def __init__(
        self,
        code: str,
        parent: QWidget | None = None,
        *,
        clipboard: ClipboardAutoClear | None = None,
        replacing: bool = False,
    ):
        super().__init__(parent)
        self._code = code
        # Where Save wrote the code, so a Decline after it can say so.
        self._saved_to: str | None = None
        self._decline_confirmed = False
        # Copy goes through the auto-clear guard, as a transaction description
        # already does (FIBR-0032) — and this is the most sensitive thing the
        # app copies, since it opens the vault on its own.
        #
        # Ownership decides whether the clear ever happens, and the rule is the
        # same whoever builds the guard: it must outlive this dialog. An
        # INJECTED guard keeps the owner its caller gave it. One built here is
        # owned by our parent — the application object where there is none, as
        # build_recovery_offer does it — never by the dialog. A guard parented
        # to the dialog puts its clear timer under a widget every caller
        # deleteLater()s the moment the user answers, so the timer dies with it
        # and a vault-opening code stays on the clipboard (FIBR-0310 R1; INV-21
        # for this branch, which kept the broken shape after R1 fixed the
        # injected one).
        if clipboard is None:
            owner: QObject | None = parent or QGuiApplication.instance()
            self._clipboard = ClipboardAutoClear(
                QGuiApplication.clipboard(),
                seconds_provider=lambda: DEFAULT_CLIPBOARD_CLEAR_SECONDS,
                parent=owner,
            )
            # Retired with the dialog, as build_recovery_offer retires the one
            # it injects; otherwise each dialog leaves a QObject and a QTimer
            # under the owner for the session (FIBR-0497).
            self.destroyed.connect(self._clipboard.retire)
        else:
            self._clipboard = clipboard
        self.setWindowTitle(self.tr("Your recovery code"))

        explanation = QLabel(
            self.tr(
                "This code can unlock your vault if you ever forget your master "
                "password. It is shown once and finbreak does not keep a copy — "
                "write it down or save it somewhere safe, away from this "
                "computer.\n\nIf you lose both your password and this code, your "
                "data cannot be recovered."
            )
        )
        explanation.setWordWrap(True)

        self._display = QLineEdit(code)
        self._display.setObjectName("recovery_code_display")
        self._display.setReadOnly(True)
        self._display.setCursorPosition(0)
        # Shown once and never again, so a reader that cannot announce it costs
        # the user the code itself. Read-only and not in a QFormLayout, so it
        # has neither a placeholder nor a buddy label to fall back on
        # (FIBR-0328).
        self._display.setAccessibleName(self.tr("Your recovery code"))
        # The code leaves this field through `_copy` and nowhere else, because
        # that is the one route the auto-clear guard sees (security-model T13).
        # Read-only still lets the user SELECT, and on X11 a selection is copied
        # to PRIMARY, which nothing clears; Ctrl+C and the context menu's Copy
        # are Qt's own copy, around the guard (FIBR-0367 row 34). So no user
        # selection may form. It stays a QLineEdit rather than a QLabel: the
        # caret lets a screen reader read the code character by character, and
        # FIBR-0328 needs it announced.
        self._display.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self._display.installEventFilter(self)

        copy_button = QPushButton(self.tr("Copy"))
        copy_button.setObjectName("recovery_code_copy")
        save_button = QPushButton(self.tr("Save to a file…"))
        save_button.setObjectName("recovery_code_save")
        row = QHBoxLayout()
        row.addWidget(copy_button)
        row.addWidget(save_button)

        buttons = QDialogButtonBox()
        keep = buttons.addButton(
            self.tr("I've saved it — Keep"), QDialogButtonBox.ButtonRole.AcceptRole
        )
        keep.setObjectName("recovery_code_keep")
        # Two branches, because declining does two different things. With no
        # code on disk it leaves the user without one; over an existing slot —
        # § 4.7's Replace, and the post-recovery regeneration offer — it keeps
        # the old code live. One string for both was true of the first and false
        # of the rest, on the button whose job is saying what pressing it does
        # (FIBR-0337 L7).
        decline = buttons.addButton(
            self.tr("Keep my existing recovery code")
            if replacing
            else self.tr("Don't set up a recovery code"),
            QDialogButtonBox.ButtonRole.RejectRole,
        )
        decline.setObjectName("recovery_code_decline")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(explanation)
        layout.addWidget(self._display)
        layout.addLayout(row)
        layout.addWidget(buttons)

        copy_button.clicked.connect(self._copy)
        save_button.clicked.connect(self._save)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """Keep every user gesture on the code display from selecting it.

        Every mouse button event is swallowed. The click still focuses the
        field, because QApplication gives click focus before any filter runs,
        so the caret stays reachable. The release matters as much as the drag:
        on X11 QLineEdit copies an existing selection — the Copy button's
        highlight — to PRIMARY on release. Every selecting key is swallowed, and
        the copy and cut keys go through :meth:`_copy`.
        """
        if watched is not self._display:
            return super().eventFilter(watched, event)
        kind = event.type()
        if kind in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonRelease,
        ):
            return True
        if kind == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if event.matches(QKeySequence.StandardKey.Copy) or event.matches(
                QKeySequence.StandardKey.Cut
            ):
                self._copy()
                return True
            if any(event.matches(key) for key in _SELECTING_KEYS):
                return True
        return super().eventFilter(watched, event)

    def _copy(self) -> None:
        self._display.selectAll()  # visible feedback that the field was taken
        self._clipboard.copy(self._code)

    def _save(self) -> None:
        # Dated, so the default target is never the file an earlier save made —
        # which on Replace holds the code that still works (FIBR-0367 row 35).
        path, _filter = QFileDialog.getSaveFileName(
            self,
            self.tr("Save your recovery code"),
            f"finbreak-recovery-code-{app_today().isoformat()}.txt",
            self.tr("Text files (*.txt)"),
        )
        if not path:
            return
        try:
            _write_code_file(Path(path), self._code)
        except OSError as exc:
            # Translated words only; the OS text is English (FIBR-0395).
            log.warning("could not save the recovery code file: %s", exc)
            QMessageBox.warning(
                self,
                self.tr("Could not save the file"),
                self.tr(
                    "finbreak could not write that file. Choose another folder "
                    "and try again."
                ),
            )
            return
        self._saved_to = path

    def reject(self) -> None:
        """Decline — but not past a saved file without saying what it holds.

        Save runs before Keep or Decline. Declining after it leaves the file
        holding a code no slot opens, and on Replace that file may be the one
        that held the code which still works. So ask, and let "Keep the new
        code" make the saved file the working one. Decline, Escape and the
        window [X] all arrive here.

        Non-blocking, like every other dialog in the shell: ``exec()`` would
        spin a nested loop inside the handler that called this.
        """
        if self._saved_to is None or self._decline_confirmed:
            super().reject()
            return
        box = QMessageBox(self)
        box.setObjectName("recovery_code_decline_check")
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("You saved this code"))
        box.setText(
            self.tr(
                "You saved this code to:\n{path}\n\nIf you decline it, that file "
                "holds a code that will not open your vault. If the file used to "
                "hold a code that works, that copy is gone — keeping the new code "
                "is how you keep a saved code that works."
            ).format(path=self._saved_to)
        )
        keep = box.addButton(
            self.tr("Keep the new code"), QMessageBox.ButtonRole.AcceptRole
        )
        decline = box.addButton(
            self.tr("Decline anyway"), QMessageBox.ButtonRole.DestructiveRole
        )
        back = box.addButton(self.tr("Go back"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep)
        box.setEscapeButton(back)

        def answered(button: object) -> None:
            if button is keep:
                self.accept()
            elif button is decline:
                self._decline_confirmed = True
                self.reject()

        box.buttonClicked.connect(answered)
        box.open()


def _write_code_file(target: Path, code: str) -> None:
    """Replace ``target`` with the code whole, or leave it as it was.

    Truncating the file and then writing it lost the old contents on any failure
    in between, and the file being saved over may hold the only copy of the code
    that works. Owner-only, like every other secret-bearing write in the app
    (coding.md § 7): the code opens the vault on its own.
    ``crypto.replace_owner_only`` gives both. The folder is flushed too, or a
    power loss could bring back an old code the vault no longer accepts.
    """
    data = (code + "\n").encode("utf-8")
    replace_owner_only(target, lambda handle: handle.write(data))
    fsync_dir(target.parent)


class RecoveryCodeField(QLineEdit):
    """Where a recovery code is typed. Masked, since the code opens the vault on
    its own (FIBR-0497), until ``set_shown(True)``.

    While shown, no selection can form: on X11 one is copied to PRIMARY, which
    nothing clears, and Ctrl+C would copy it around the auto-clear guard
    (security-model T13). A masked QLineEdit does neither.
    """

    def __init__(self) -> None:
        super().__init__()
        self.selectionChanged.connect(self._drop_selection)
        self.set_shown(False)

    def set_shown(self, shown: bool) -> None:
        # Empties the undo history: an undo puts an earlier code back selected,
        # without the signal that would drop the selection.
        self.setText(self.text())
        mode = QLineEdit.EchoMode
        self.setEchoMode(mode.Normal if shown else mode.Password)
        # setEchoMode(Normal) drops these; a shown code is no less secret to an
        # on-screen keyboard that learns words.
        self.setInputMethodHints(
            self.inputMethodHints()
            | Qt.InputMethodHint.ImhSensitiveData
            | Qt.InputMethodHint.ImhNoPredictiveText
        )
        self._drop_selection()  # one made while masked

    def sizeHint(self) -> QSize:
        """Wide enough to show a whole code, which is shown to be checked."""
        hint = super().sizeHint()
        sample = format_code("N" * CODE_SYMBOLS)  # N: a wide symbol
        text = self.fontMetrics().horizontalAdvance(sample)
        return QSize(max(hint.width(), text + hint.height()), hint.height())

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def _drop_selection(self) -> None:
        if self.echoMode() == QLineEdit.EchoMode.Normal and self.hasSelectedText():
            self.deselect()


class NewMasterPasswordDialog(QDialog):
    """§ 4.6 step 4 / D6 — set a new master password after a recovery unlock.

    Not dismissable: a user who arrived by the recovery route has, by
    construction, no working password, and leaving them unlocked with no way
    back in tomorrow reproduces the problem one day later. The re-wrap is 32
    bytes — the DEK does not change and nothing is re-encrypted.
    """

    def __init__(self, service: AuthService, parent: QWidget | None = None):
        super().__init__(parent)
        self._service = service
        self.setWindowTitle(self.tr("Choose a new master password"))

        explanation = QLabel(
            self.tr(
                "You unlocked finbreak with your recovery code. Choose a new "
                "master password now — your old one no longer works."
            )
        )
        explanation.setWordWrap(True)

        self._password = QLineEdit()
        self._password.setObjectName("new_master_password")
        self._password.setEchoMode(QLineEdit.EchoMode.Password)
        self._password.setPlaceholderText(self.tr("New master password"))
        # As in unlock.py: a placeholder is not an accessible name, and these two
        # are laid out directly rather than through a QFormLayout (FIBR-0328).
        self._password.setAccessibleName(self.tr("New master password"))
        strength = PasswordStrengthLabel(self._password, "new_master_password_strength")
        self._confirm = QLineEdit()
        self._confirm.setObjectName("new_master_password_confirm")
        self._confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self._confirm.setAccessibleName(self.tr("Confirm new master password"))
        self._confirm.setPlaceholderText(self.tr("Confirm new master password"))
        self._error = QLabel()
        self._submit = QPushButton(self.tr("Set password"))
        self._submit.setObjectName("new_master_password_submit")

        layout = QVBoxLayout(self)
        layout.addWidget(explanation)
        layout.addWidget(self._password)
        layout.addWidget(strength)
        layout.addWidget(self._confirm)
        layout.addWidget(self._submit)
        layout.addWidget(self._error)

        self._submit.clicked.connect(self._on_submit)
        self._confirm.returnPressed.connect(self._on_submit)

        # D6 refuses Escape and the window [X], which leaves no way out at all
        # when `set_master_password` fails persistently — a disk that will not
        # take the re-wrap, say. The app must still be quittable, and an
        # application-modal dialog blocks the window's own Quit shortcut, so
        # this one carries its own (FIBR-0313 L10).
        #
        # Ctrl+Q literally, NOT StandardKey.Quit: Qt resolves a standard key
        # through the platform's binding scheme, and only the KDE and Gnome
        # schemes give Ctrl+Q. The fallback scheme — everything else, Windows
        # included — gives `Exit`, a hardware key no ordinary keyboard carries,
        # so the dialog's only exit did not exist there (FIBR-0337 H2). The
        # portable spelling maps Ctrl to Command on macOS, which is that
        # platform's standard anyway.
        quit_shortcut = QShortcut(QKeySequence("Ctrl+Q"), self)
        quit_shortcut.activated.connect(self._quit_application)

    def _quit_application(self) -> None:
        """Leave by quitting the APP — which is not dismissing this dialog.

        ``done()`` rather than ``reject()``: the override below makes reject a
        no-op, and the modal grab has to go before the window can close, since
        this dialog is not the last window and ``quitOnLastWindowClosed``
        cannot fire while it is up. Nothing is connected to ``rejected``, so
        the workspace stays withheld and D6 holds — the user comes back to the
        same recovery route, with the vault exactly as they left it.

        Through the window's ``close()``, never ``QApplication.quit()``: quit
        exits the loop with no ``QCloseEvent``, so neither the geometry save
        nor the update-worker drain would run (the reason File > Quit is wired
        to ``close()``).
        """
        parent = self.parentWidget()
        window = parent.window() if parent is not None else None
        self.done(QDialog.DialogCode.Rejected)
        if window is not None:
            window.close()
        else:
            QApplication.quit()

    def reject(self) -> None:
        # Escape and Cancel are no-ops: there is no working password to fall
        # back to, so there is nothing to dismiss TO (D6).
        return

    def closeEvent(self, event: QCloseEvent) -> None:
        # The window [X] too. QDialog's own closeEvent routes through reject(),
        # which is already a no-op above — this is belt and braces, and it is
        # the same posture UnlockDialog takes while a derivation is in flight.
        event.ignore()

    def _on_submit(self) -> None:
        password = self._password.text()
        if not password:
            self._error.setText(self.tr("The password must not be empty."))
            return
        if password != self._confirm.text():
            self._error.setText(self.tr("The two passwords do not match."))
            return
        buffer = bytearray(password.encode("utf-8"))
        try:
            self._service.set_master_password(buffer)
        except VaultLockedError:
            # The vault is OPEN while this dialog is shown, so the idle timer is
            # live. MainWindow._lock closes the dialog before it locks the vault
            # and shows the unlock screen, and it closes it with deleteLater(),
            # so a submit already queued still arrives here with the service
            # locked. Fail closed and silently, as the three sibling routes do:
            # nothing was set, and the broad arm below would render the
            # exception's own wording onto a dialog already being torn down
            # (FIBR-0310 P12).
            return
        except Exception:  # a failed re-wrap must not close this dialog
            log.warning("setting the new master password failed", exc_info=True)
            self._error.setText(
                self.tr("The password could not be set. Please try again.")
            )
            return
        finally:
            buffer[:] = bytes(len(buffer))
        self._password.clear()
        self._confirm.clear()
        self.accept()


def keep_recovery_code(
    service: AuthService, code: str, parent: QWidget | None = None
) -> bool:
    """§ 4.5 step 9 — the user pressed **Keep**, so write ``slots.recovery``.

    Declining is simply never calling this. The envelope is built either way
    (INV-12), so adding a recovery key later is a re-wrap of 32 bytes and never
    a re-encrypt.

    ``parent`` is the window, not the dialog that raised this: that dialog is on
    its way out by the time Keep is acted on, and a warning parented to a dying
    widget goes nowhere.
    """
    try:
        service.add_recovery_key(code)
    except VaultLockedError:
        # An idle auto-lock between the offer and Keep. The other three § 4.7
        # routes all fail closed and SILENTLY here, and this one did not: the
        # broad arm below caught it and raised a warning box saying "the vault
        # is locked" -- on a window the shell is already swapping for the unlock
        # screen, and in the words of an internal exception (FIBR-0310 P12).
        return False
    except Exception:  # a failed re-wrap must be visible, not silent
        log.warning("storing the recovery code failed", exc_info=True)
        QMessageBox.warning(
            parent,
            QCoreApplication.translate(
                "RecoveryKey", "Could not save the recovery code"
            ),
            QCoreApplication.translate(
                "RecoveryKey",
                "finbreak could not store your recovery code. Please try again.",
            ),
        )
        return False
    return True


def build_recovery_offer(
    service: AuthService, code: str, parent: QWidget | None = None
) -> RecoveryCodeDialog:
    """The § 4.5 step 8 display, wired to step 9 and **not shown yet**.

    The caller shows it, through the shell's own non-blocking dialog slot, for a
    reason this module got wrong once: ``exec()`` spins a nested event loop
    inside whatever signal handler called it — which is what the shell's whole
    dialog posture exists to avoid (FIBR-0051 D2) — and headless there is nobody
    to dismiss it, so the first-run suite hung outright rather than failing.

    One implementation for all three callers: vault creation, the
    post-migration offer (D7), and Settings' Add / Replace (§ 4.7). The same
    display, the same two ways out, and the same one write.

    Whether a slot already exists is read HERE rather than taken as an argument:
    this function holds the service, and a flag would be one more thing a caller
    could pass wrongly. It decides only the decline button's wording, which
    differs because declining does (FIBR-0337 L7).
    """

    def clear_seconds() -> int:
        try:
            chosen = service.clipboard_clear_seconds()
        except VaultLockedError:
            # An idle auto-lock between opening this dialog and pressing Copy.
            # The guard still has to arm, so fall back to the default rather
            # than raise out of the copy handler.
            chosen = DEFAULT_CLIPBOARD_CLEAR_SECONDS
        # "Never" (0) does not apply to THIS copy. A recovery code opens the
        # vault exactly as the master password does (security-model asset A8),
        # and never-clearing leaves it in a clipboard that KDE Klipper and GNOME
        # persist TO DISK -- which leaves the memory-only carve-out INV-3c is
        # written around. The setting was designed for an amount or a
        # description (FIBR-0032), the least sensitive things the app copies.
        #
        # Only 0 is overridden: every non-zero choice the user made, including
        # the 10s floor of the settings enum, is a real auto-clear and is
        # honoured as chosen.
        if chosen <= 0:
            return DEFAULT_CLIPBOARD_CLEAR_SECONDS
        return chosen

    # The guard outlives the dialog on purpose. Both callers deleteLater() the
    # dialog as soon as the user answers, which is well inside the clear
    # timeout, so a guard owned by the dialog would be destroyed with its timer
    # still pending and never clear (FIBR-0310 R1). Own it from the window
    # instead — the application object where there is no window, so the guard
    # always has an owner that outlasts the copy.
    clipboard_owner: QObject | None = parent or QGuiApplication.instance()
    guard = ClipboardAutoClear(
        QGuiApplication.clipboard(),
        seconds_provider=clear_seconds,
        parent=clipboard_owner,
    )
    dialog = RecoveryCodeDialog(
        code, parent, clipboard=guard, replacing=service.has_recovery_key()
    )
    # Outlive the dialog, but not the guard's own last job: Settings' Add /
    # Replace builds one of these per invocation, and an owner that lasts the
    # session then accumulates a QObject + QTimer each time (FIBR-0313 L9).
    dialog.destroyed.connect(guard.retire)

    def keep() -> None:
        # `saved` only where the write actually happened: `keep_recovery_code`
        # warns on a failed re-wrap and returns False, and a caller hanging a
        # "saved" message off `accepted` reported success over that warning
        # (FIBR-0307 finding 13).
        if keep_recovery_code(service, code, parent):
            dialog.saved.emit()

    dialog.accepted.connect(keep)
    return dialog


def _confirm_master_password(service: AuthService, parent: QWidget | None) -> bool:
    """Gate a slot change on the current master password (§ 4.7).

    Matches how FIBR-0029's hint dialog authorises a within-session change: the
    KDF buffer is wiped in a ``finally``, and the plaintext ``str`` the widget
    already produced is immutable and falls out of scope for GC — the same
    acknowledged residual, not a new one.
    """
    text, accepted = QInputDialog.getText(
        parent,
        QCoreApplication.translate("RecoveryKey", "Confirm your master password"),
        QCoreApplication.translate(
            "RecoveryKey", "Enter your master password to change your recovery code."
        ),
        QLineEdit.EchoMode.Password,
    )
    if not accepted:
        return False
    buffer = bytearray(text.encode("utf-8"))
    try:
        # Under the unlock backoff: this is the same password, checked inside
        # an unlocked session (FIBR-0497).
        result = UnlockThrottle().check(
            lambda: service.verify_password(buffer), lambda: datetime.now(UTC)
        )
        if result.passed:
            return True
    except CHECK_FAULTS as exc:
        log.warning("the password check could not run", exc_info=True)
        fault = check_fault_message(exc)
        title = QCoreApplication.translate(
            "RecoveryKey", "Could not check your password"
        )
        QMessageBox.warning(parent, title, fault)
        return False
    except VaultLockedError:
        # `QInputDialog.getText` spins a nested event loop, so the auto-lock
        # timer fires INSIDE it and `verify_password` then reads a locked
        # vault. Fail closed and silently, as settings.py does: nothing was
        # authorised, and the shell is already tearing this dialog down for
        # the unlock screen, so a warning would land on a dying widget
        # (FIBR-0307 finding 12).
        return False
    finally:
        buffer[:] = bytes(len(buffer))
    if result.refused_for:  # the password was never looked at
        title = QCoreApplication.translate("RecoveryKey", "Please wait")
        message = refused_message(result.refused_for)
    else:
        title = QCoreApplication.translate("RecoveryKey", "Wrong password")
        message = QCoreApplication.translate(
            "RecoveryKey", "That password is not correct."
        )
    QMessageBox.warning(parent, title, message)
    return False


def build_add_or_replace_offer(
    service: AuthService, parent: QWidget | None = None
) -> RecoveryCodeDialog | None:
    """§ 4.7 **Add** and **Replace** — they are the same act.

    Replacing writes a new slot over the old one, which invalidates the previous
    code by destroying the only copy of the DEK it wrapped. Both are a re-wrap
    of 32 bytes: the database is never touched.

    ``None`` when the master-password gate was cancelled or failed; otherwise a
    dialog for the caller to show.
    """
    if not _confirm_master_password(service, parent):
        return None
    return build_recovery_offer(service, generate_code(), parent)


def remove_recovery_key(service: AuthService, parent: QWidget | None = None) -> bool:
    """§ 4.7 **Remove**, behind a confirmation that says what is given up.

    Plainly, because it is not recoverable by any other route: after this the
    master password is the only thing that opens the vault, and forgetting it
    means the backup-restore and start-over paths and nothing else.
    """
    answer = QMessageBox.question(
        parent,
        QCoreApplication.translate("RecoveryKey", "Remove your recovery code?"),
        QCoreApplication.translate(
            "RecoveryKey",
            "Your recovery code will stop working immediately, and the copy you "
            "saved will be useless.\n\nAfter this, your master password is the "
            "only thing that can open your vault. If you forget it, your data "
            "cannot be recovered — restoring a backup or starting over would be "
            "the only options left.",
        ),
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
        return False
    if not _confirm_master_password(service, parent):
        return False
    try:
        service.remove_recovery_key()
    except VaultLockedError:
        # The confirmation above blocks, so an idle auto-lock can land between
        # it and this call. Nothing was removed; report that rather than raise
        # out of the slot (FIBR-0307 finding 12).
        return False
    except Exception:  # as keep_recovery_code: a failed write must be visible
        log.warning("removing the recovery code failed", exc_info=True)
        QMessageBox.warning(
            parent,
            QCoreApplication.translate(
                "RecoveryKey", "Could not remove the recovery code"
            ),
            QCoreApplication.translate(
                "RecoveryKey",
                "finbreak could not remove your recovery code, so it still works. "
                "Please try again.",
            ),
        )
        return False
    return True
