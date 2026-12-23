"""Unlock dialog — password → (worker derives) → open vault (FIBR-0004 INV-6).

A wrong password and a tampered vault are deliberately indistinguishable here:
both surface as a failed unlock, because without the correct key the app cannot
tell them apart (the HMAC that would prove tamper is itself keyed).

Re-homed from a full-screen ``QWidget`` into a non-blocking application-modal
``QDialog`` shown over the window (FIBR-0051 D2). It keeps ``unlocked`` /
``unlock_failed``; the shell connects ``unlocked`` → the unlocked shell, and on
``unlock_failed`` the dialog stays open for a retry. Cancel / window-close fires
``reject()`` (the shell leaves the locked shell on screen). While a derivation is
in flight **all three dismissal routes no-op** (Cancel disabled, ``reject()`` /
``closeEvent`` return early) so the parented ``DeriveWorker`` ``QThread`` is never
deleted mid-run (INV-2f).
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime

from PySide6.QtCore import QCoreApplication, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from finbreak.datetime_format import format_timestamp
from finbreak.errors import (
    KdfPolicyError,
    NoRecoveryKeyError,
    RollbackAvailableError,
    SchemaVersionError,
    VaultStateError,
)
from finbreak.services.auth import AuthService
from finbreak.services.recovery_code import decode, normalise, verify_check_symbol
from finbreak.ui._amount import format_count
from finbreak.ui._password_hint import read_hint
from finbreak.ui._unlock_throttle import (
    UnlockThrottle,
    derivation_failed_message,
)
from finbreak.ui._worker import DeriveWorker, settle
from finbreak.ui.icons import icon
from finbreak.ui.recovery_key import RecoveryCodeField
from finbreak.vault import DamagedDatabaseError

log = logging.getLogger(__name__)

# These four are FUNCTIONS rather than string constants, and that is what makes
# them translatable. `self.tr(SOME_CONSTANT)` extracts to nothing — measured
# 2026-08-25, pyside6-lupdate reads only literal arguments — so as constants
# these four shipped as permanently untranslatable text (FIBR-0310 R3). A
# function keeps the single copy the sharing needs while putting a literal where
# lupdate can see it; the context is spelled to match `UnlockDialog.tr`.


def _pairing_broken() -> str:
    """A credential unwrapped its slot and the key still did not open the
    database (§ 6). Single-homed: both routes render the same words."""
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak unlocked this vault's key record, but the vault file itself "
        "could not be opened — the two do not belong together, or the vault file "
        "is damaged. If you have a backup, restore it.",
    )


def _vault_file_damaged() -> str:
    """The key fits, so nothing is said of a mismatch."""
    return QCoreApplication.translate(
        "UnlockDialog",
        "This vault's file is damaged, so finbreak could not open it. If you "
        "have a backup, restore it.",
    )


def _state_error_text(fault: VaultStateError) -> str:
    if isinstance(fault.__cause__, DamagedDatabaseError):
        return _vault_file_damaged()
    return _pairing_broken()


# § 13.3's terminal branch, where a verified pre-upgrade copy is beside the
# vault. Offering it is "the whole return on D8" — the alternative is the
# refusal above, with the user's own vault sitting in the same folder.
def _recovery_slot_damaged() -> str:
    """The recovery slot is malformed — NOT "you have no recovery code".

    A user holding a code they saved would read that as having imagined setting
    one. The master password still works, because a damaged optional slot no
    longer bars it (FIBR-0310 R5), so the sentence points there.
    """
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak's record of your recovery code is damaged, so it cannot be "
        "used. Your master password still opens this vault — use that, then set "
        "a new recovery code in Settings.",
    )


def _no_recovery_code() -> str:
    """The vault has no recovery slot. Single-homed: the check before the code
    is derived and the one after it render the same words."""
    return QCoreApplication.translate(
        "UnlockDialog",
        "This vault has no recovery code set, so it can only be "
        "unlocked with its master password.",
    )


def _rollback_title() -> str:
    return QCoreApplication.translate(
        "UnlockDialog", "Restore the copy from before the update?"
    )


def _rollback_offer(taken_at: str | None) -> str:
    """The copy can sit beside a working vault for weeks, so the offer says when
    it was taken and that anything since is lost (FIBR-0019 INV-15). The date is
    in the operating system's zone and format: the user's own display settings
    are inside the vault, which is still locked."""
    if taken_at is None:
        return QCoreApplication.translate(
            "UnlockDialog",
            "finbreak could not open this vault, but it kept a copy of it from "
            "before the last update finished — and your password opens that "
            "copy.\n\n"
            "Restore it? Your accounts and transactions come back as they were "
            "when that copy was taken, and finbreak will ask for your password "
            "again to open them. Anything you added or changed after that is "
            "lost — a backup newer than the copy keeps it.\n\n"
            "Nothing is deleted if you say No — you can do this next time instead.",
        )
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak could not open this vault, but it kept a copy of it from "
        "{date}, before the last update finished — and your password opens that "
        "copy.\n\n"
        "Restore it? Your accounts and transactions come back as they were on "
        "{date}, and finbreak will ask for your password again to open them. "
        "Anything you added or changed after that is lost — a backup newer than "
        "that keeps it.\n\n"
        "Nothing is deleted if you say No — you can do this next time instead.",
    ).format(date=format_timestamp(taken_at, "system", "system", "system"))


def _disk_refused() -> str:
    """A full, read-only or failing disk, or another program's lock, reaches the
    unlock slot as an OSError, from § 13.3's ladder or from opening the vault,
    which can write too.
    FIBR-0019 § 6's crash table asks for that state to be reported so the user
    can free space and retry, which is why this says what failed rather than
    pointing at a restore (FIBR-0337 M7, FIBR-0581)."""
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak could not open this vault, because a file could not be read "
        "or written — the disk may be full, read-only or failing, or another "
        "program may be using the vault. Free some space, close other programs "
        "and try again.",
    )


def _settings_file_damaged() -> str:
    """The KDF sidecar is missing, malformed or below the strength floor — NOT
    a wrong password. Single-homed: the params load and the post-derivation
    slot read both render the same words."""
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak can't read this vault's security-settings file "
        "(it's missing or damaged), so it can't be unlocked. If you "
        "have a backup of your vault folder, restore it.",
    )


def _unreadable_settings_file(fault: KdfPolicyError, damaged: str) -> str:
    """``damaged``, unless the machine stopped the read: the sidecar reader
    raises that as a file it cannot read, with the cause attached (FIBR-0588)."""
    cause = fault.__cause__
    if isinstance(cause, MemoryError):
        return _short_of_memory()
    if isinstance(cause, PermissionError):
        return _not_permitted()
    if isinstance(cause, OSError) and not isinstance(cause, FileNotFoundError):
        return _disk_refused()
    return damaged


def _not_permitted() -> str:
    """Freeing space does not help here, so it is not the disk message."""
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak could not open this vault, because it is not allowed to read "
        "one of the vault's files. Check the permissions of your vault folder, "
        "then try again.",
    )


def _short_of_memory() -> str:
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak could not open this vault, because the computer seems "
        "to be short of memory. Close other programs and try again.",
    )


def _rollback_restored() -> str:
    return QCoreApplication.translate(
        "UnlockDialog",
        "The copy from before the update has been restored. Enter your password "
        "again to open it.",
    )


class UnlockDialog(QDialog):
    unlocked = Signal()
    # A RECOVERY unlock — deliberately distinct from `unlocked` so the shell
    # routes to the forced new-password step instead of the main window
    # (FIBR-0019 § 4.6 step 4 / D6). A user arriving this way has, by
    # construction, no working password; leaving them unlocked with no way back
    # in tomorrow reproduces the problem one day later.
    recovery_unlocked = Signal()
    # The dialog's observable "that attempt failed" event. **Nothing in the
    # shell connects it and nothing should**: a failed unlock is entirely this
    # dialog's business — it sets the error text and stays open for a retry —
    # so a shell slot would have no work to do. It is emitted on every branch
    # that refused an ATTEMPT, each one beside the message it pairs with, which
    # is what lets a test assert the branch it drove. The recovery route's
    # check-symbol branch is the one exclusion, and a deliberate one: § 4.6 does
    # not count a typo as an attempt, so a consumer counting this signal must
    # not see one. Kept deliberately rather than
    # deleted (FIBR-0310 P10); FIBR-0051 D2 says the re-homed dialog keeps it.
    unlock_failed = Signal()
    # "Forgot password? Restore from a backup" — the shell owns the pre-login
    # restore flow (FIBR-0014 INV-8/D5).
    restore_requested = Signal()
    # "Forgot password? Start over…" — the shell owns the destructive reset flow
    # (FIBR-0030 § 3.1); like restore, the dialog only emits, holds no service ref.
    start_over_requested = Signal()

    def __init__(
        self, service: AuthService, parent: QWidget | None = None, *, notice: str = ""
    ):
        super().__init__(parent)
        self._service = service
        # What the shell did to the vault at start-up (FIBR-0580). Its own label:
        # the user needs it most after a refused password, which clears `_error`.
        self._notice = QLabel(notice)
        self._notice.setObjectName("unlock_notice")
        self._notice.setWordWrap(True)
        self._notice.setTextFormat(Qt.TextFormat.PlainText)
        self._notice.setVisible(bool(notice))
        self._worker: DeriveWorker | None = None
        # Failed-unlock backoff (FIBR-0095). The count/last-fail live in the
        # plaintext window.ini; the 1-Hz timer only drives the label — every real
        # submit re-reads remaining() from the file (D4, the file is authoritative).
        self._throttle = UnlockThrottle()
        self._remaining_seconds = 0
        self._countdown = QTimer(self)
        self._countdown.setInterval(1000)
        self._countdown.timeout.connect(self._tick_countdown)
        self.setWindowTitle(self.tr("Unlock finbreak"))

        self._password = QLineEdit()
        self._password.setEchoMode(QLineEdit.EchoMode.Password)
        self._password.setPlaceholderText(self.tr("Master password"))
        # A placeholder vanishes as soon as the user types and is not a reliable
        # accessible-name source, so a screen reader announces an unnamed box on
        # the one screen nobody gets past without it (WCAG 1.3.1/3.3.2). Neither
        # field here sits in a QFormLayout, so nothing else names them
        # (FIBR-0328).
        self._password.setAccessibleName(self.tr("Master password"))
        # The field last submitted, which gets the focus back afterwards.
        self._attempted: QLineEdit = self._password
        self._unlock_button = QPushButton(self.tr("Unlock"))
        self._error = QLabel()
        self._restore_button = QPushButton(
            self.tr("Forgot password? Restore from a backup…")
        )
        self._restore_button.setObjectName("unlock_restore")
        self._restore_button.setFlat(True)
        # The more drastic option — always present (a user with no hint and no
        # password must still reach it), so it can't be gated on any stored state.
        self._start_over_button = QPushButton(self.tr("Forgot password? Start over…"))
        self._start_over_button.setObjectName("unlock_start_over")
        self._start_over_button.setFlat(True)

        # The recovery route (§ 4.6). Built unconditionally so the seam always
        # exists, and SHOWN only where `slots.recovery` is on disk: a vault whose
        # owner declined or removed the key must not be offered a route it does
        # not have (§ 6). Both routes share one throttle and one failure path —
        # a recovery route outside FIBR-0095's backoff would be a way around it.
        self._recovery_code = RecoveryCodeField()
        self._recovery_code.setPlaceholderText(self.tr("Recovery code"))
        self._recovery_code.setAccessibleName(self.tr("Recovery code"))
        self._recovery_button = QPushButton(
            self.tr("Forgot password? Use your recovery code")
        )
        self._recovery_button.setObjectName("unlock_recovery")
        self._recovery_button.setFlat(True)
        # Hidden by default, shown on request to check what was typed (user
        # decision 2026-12-03, FIBR-0505).
        self._show_code = QToolButton()
        self._show_code.setObjectName("unlock_show_recovery_code")
        self._show_code.setCheckable(True)
        self._show_code.toggled.connect(self._on_show_code)
        self._on_show_code(False)
        offer_recovery = self._service.has_recovery_key()
        self._show_code.setVisible(offer_recovery)
        self._recovery_code.setVisible(offer_recovery)
        self._recovery_button.setVisible(offer_recovery)

        # Optional password hint (FIBR-0029 § 3.3). Read ONCE at build, pre-unlock,
        # needing no key (INV-3). Only add the reveal-on-click affordance when a
        # hint is actually set — no button when there is nothing to show (INV-1).
        # The hint is display-only: revealing it never touches the password field,
        # the throttle, or the unlock result (INV-9).
        hint = read_hint()
        self._hint_button: QPushButton | None = None
        self._hint_label: QLabel | None = None
        if hint.strip():
            self._hint_button = QPushButton(self.tr("Show hint"))
            self._hint_button.setObjectName("unlock_show_hint")
            self._hint_button.setFlat(True)
            self._hint_label = QLabel(hint)
            self._hint_label.setObjectName("unlock_hint_text")
            self._hint_label.setWordWrap(True)
            # PlainText, never the default AutoText: the hint comes from plaintext
            # window.ini, which anyone with the user's files can write, and Qt's
            # guess would draw markup in it on the pre-unlock screen (audit row 36).
            self._hint_label.setTextFormat(Qt.TextFormat.PlainText)
            self._hint_label.hide()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self._notice)
        layout.addWidget(QLabel(self.tr("Enter your master password to unlock.")))
        layout.addWidget(self._password)
        layout.addWidget(self._unlock_button)
        layout.addWidget(self._error)
        if self._hint_button is not None and self._hint_label is not None:
            layout.addWidget(self._hint_button)
            layout.addWidget(self._hint_label)
            self._hint_button.clicked.connect(self._reveal_hint)
        # Before restore: recovering with a code you kept costs nothing, where
        # restoring loses everything since the backup was taken.
        code_row = QHBoxLayout()
        code_row.addWidget(self._recovery_code)
        code_row.addWidget(self._show_code)
        layout.addLayout(code_row)
        layout.addWidget(self._recovery_button)
        layout.addWidget(self._restore_button)
        # After (below) restore — it is the more drastic escape hatch (§ 3.1).
        layout.addWidget(self._start_over_button)
        layout.addWidget(buttons)

        self._unlock_button.clicked.connect(self._on_unlock)
        self._password.returnPressed.connect(self._on_unlock)
        self._recovery_button.clicked.connect(self._on_recovery_unlock)
        self._recovery_code.returnPressed.connect(self._on_recovery_unlock)
        self._restore_button.clicked.connect(self.restore_requested)
        self._start_over_button.clicked.connect(self.start_over_requested)

    @Slot()
    def _reveal_hint(self) -> None:
        # Display-only: show the pre-read hint and retire the button (INV-9).
        if self._hint_label is not None:
            self._hint_label.show()
        if self._hint_button is not None:
            self._hint_button.hide()

    @Slot(bool)
    def _on_show_code(self, shown: bool) -> None:
        self._recovery_code.set_shown(shown)
        self._show_code.setIcon(icon("hide" if shown else "show"))
        label = (
            self.tr("Hide the recovery code")
            if shown
            else self.tr("Show the recovery code")
        )
        self._show_code.setToolTip(label)
        self._show_code.setAccessibleName(label)

    def is_deriving(self) -> bool:
        """True while a derivation runs, when no dismissal may delete the
        dialog (INV-2f). The shell's Quit and window close ask before tearing it
        down."""
        return self._worker is not None

    def reject(self) -> None:
        if self._worker is not None:
            return  # a derivation is in flight — Escape / Cancel no-op (INV-2f)
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._worker is not None:
            event.ignore()  # the window [X] mid-derivation is a no-op too (INV-2f)
            return
        super().closeEvent(event)

    @Slot()
    def _on_unlock(self) -> None:
        if self._worker is not None:
            return  # a derivation is already in flight — ignore repeat submits
        self._attempted = self._password
        # Authoritative backoff gate (FIBR-0095 D3): recomputed from window.ini on
        # every submit, so a backgrounded/unreliable timer can never grant an
        # attempt early. While a delay is owed, refuse without deriving.
        remaining = self._throttle.remaining(datetime.now(UTC))
        if remaining > 0:
            self._start_countdown(remaining)
            return
        self._end_countdown()
        try:
            params = self._service.load_params()
        except KdfPolicyError as exc:
            # NOT a wrong password — no password has been checked yet. The KDF
            # sidecar is missing / malformed / below the pinned strength floor.
            # Give it its own message (like SchemaVersionError) so a user with
            # the *correct* password isn't told to re-check it forever. Only the
            # HMAC-tamper case is meant to be indistinguishable from a wrong
            # password (security-model), not this. (indie-review M-auth1)
            self._error.setText(
                _unreadable_settings_file(exc, _settings_file_damaged())
            )
            self.unlock_failed.emit()
            return

        password = bytearray(self._password.text().encode("utf-8"))
        self._password.clear()
        self._set_busy(True)

        worker = DeriveWorker(password, params, self)  # parented — Qt owns it
        worker.done.connect(self._on_derived)
        worker.failed.connect(self._on_failure)
        worker.finished.connect(worker.deleteLater)  # no leaked QThread per attempt
        self._worker = worker
        worker.start()

    def _set_busy(self, busy: bool) -> None:
        # Disable the field + Cancel too (not just the submit button): a second
        # Enter can't re-enter _on_unlock and orphan the running worker, and a
        # dismissal can't delete the parented worker mid-run (INV-2f).
        self._unlock_button.setEnabled(not busy)
        self._password.setEnabled(not busy)
        self._cancel.setEnabled(not busy)
        # Restore is a dismissal-like route (it tears down this dialog); disable it
        # mid-derivation too so the parented worker is never deleted under it.
        self._restore_button.setEnabled(not busy)
        # Start over is the same kind of dismissal-like route — no reset while a
        # derivation runs (FIBR-0030 § 3.1 / INV-9).
        self._start_over_button.setEnabled(not busy)
        # The recovery route submits into the same single-worker slot, so it is
        # locked out for exactly as long as the password route is.
        self._recovery_button.setEnabled(not busy)
        self._recovery_code.setEnabled(not busy)
        self._show_code.setEnabled(not busy)
        if not busy:
            self._attempted.setFocus()

    @Slot()
    def _on_recovery_unlock(self) -> None:
        """The § 4.6 recovery route — the counterpart of :meth:`_on_unlock`.

        Differs from the password route in exactly two places: which slot the
        derived key unwraps, and the local check-symbol test below. Everything
        else — the authoritative backoff gate, the single-worker guard, the
        failure recording — is shared, because a recovery route outside
        FIBR-0095's throttle would be an unthrottled guessing oracle (INV-10).
        """
        if self._worker is not None:
            return  # a derivation is already in flight — ignore repeat submits
        self._attempted = self._recovery_code
        remaining = self._throttle.remaining(datetime.now(UTC))
        if remaining > 0:
            self._start_countdown(remaining)
            return
        self._end_countdown()

        # A bad check symbol proves a TYPO, not a guess, so it is reported at
        # once and is NOT counted as an unlock attempt (§ 4.6). It is a usability
        # device and carries no security weight — a code that passes it is still
        # decided by the unwrap, and by nothing else (INV-6).
        normalised = normalise(self._recovery_code.text())
        if not verify_check_symbol(normalised):
            self._error.setText(
                self.tr(
                    "That recovery code has a typo in it. Check it against the "
                    "copy you saved and try again."
                )
            )
            return
        try:
            params = self._service.recovery_params()
        except KdfPolicyError as exc:
            # Told apart from "no recovery code" deliberately: the slot IS on
            # disk and its record is malformed, which is a different thing to
            # say and a different thing to do about it (FIBR-0310 R5).
            self._error.setText(
                _unreadable_settings_file(exc, _recovery_slot_damaged())
            )
            self.unlock_failed.emit()
            return
        except VaultStateError:
            self._error.setText(_no_recovery_code())
            self.unlock_failed.emit()
            return

        # Argon2id eats the DECODED 17-byte payload, never the text (§ 4.3) —
        # the same input generation used, or a correctly transcribed code would
        # derive a different key and be refused.
        secret = bytearray(decode(normalised))
        self._recovery_code.clear()
        self._show_code.setChecked(False)
        self._set_busy(True)

        worker = DeriveWorker(secret, params, self)  # parented — Qt owns it
        worker.done.connect(self._on_recovery_derived)
        worker.failed.connect(self._on_recovery_failure)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    @Slot(object)
    def _on_recovery_derived(self, raw: bytearray) -> None:
        settle(self._worker)
        self._worker = None
        self._set_busy(False)
        try:
            unlocked = self._service.complete_recovery_unlock(raw)
        except KdfPolicyError as exc:
            # `recovery_params` above already refuses a malformed slot, so this
            # is the file changing under us between the two calls. Guarded all
            # the same: letting it out of a Qt slot is the crash class FIBR-0065
            # exists to stop.
            self._error.setText(
                _unreadable_settings_file(exc, _recovery_slot_damaged())
            )
            self.unlock_failed.emit()
            return
        except NoRecoveryKeyError:
            # The recovery slot went between `recovery_params` and here. Not a
            # wrong code, so the throttle is not charged (FIBR-0499).
            self._error.setText(_no_recovery_code())
            self.unlock_failed.emit()
            return
        except SchemaVersionError:
            self._error.setText(
                self.tr(
                    "This vault was created by a newer version of finbreak. "
                    "Please update finbreak to open it."
                )
            )
            self.unlock_failed.emit()
            return
        except VaultStateError as exc:
            # No rollback arm: § 13.3's ladder, which raises that offer, runs
            # from the master slot alone (see `_offer_rollback`).
            self._error.setText(_state_error_text(exc))
            self.unlock_failed.emit()
            return
        except OSError:
            log.exception("the disk refused during the recovery unlock")
            self._error.setText(_disk_refused())
            self.unlock_failed.emit()
            return
        except MemoryError:
            self._out_of_memory()
            return
        if unlocked:
            self._throttle.reset()  # a correct code clears the counter (INV-5)
            # NOT `unlocked`: D6 requires a new master password before the main
            # window is reachable, and the shell routes on this signal.
            self.recovery_unlocked.emit()
        else:
            self._show_failure(recovery=True)

    @Slot(object)
    def _on_derived(self, raw: bytearray) -> None:
        settle(self._worker)
        self._worker = None
        self._set_busy(False)
        try:
            unlocked = self._service.complete_unlock(raw)
        except RollbackAvailableError as offer:
            # BEFORE the VaultStateError arm below, which is its base class:
            # this is the same broken pairing plus a pre-upgrade copy that
            # opens, and § 13.3 says the app offers it rather than hiding it.
            self._offer_rollback(offer)
            return
        except KdfPolicyError as exc:
            # A failed key-envelope migration can leave the sidecar unreadable,
            # and the file can change between the params load and the slot
            # read. The recovery route guards the same case: out of a Qt slot
            # it is the crash class FIBR-0065 exists to stop. Not a wrong
            # password, so the throttle is left alone.
            self._error.setText(
                _unreadable_settings_file(exc, _settings_file_damaged())
            )
            self.unlock_failed.emit()
            return
        except VaultStateError as exc:
            # The slot unwrapped but SQLCipher refused the DEK: the sidecar and
            # the database are from different vaults, or the database is damaged.
            # Give it its own message — it is indistinguishable to the user from
            # a wrong password, and the consequences differ absolutely, so the
            # destructive reset is never suggested from this state (§ 6).
            self._error.setText(_state_error_text(exc))
            self.unlock_failed.emit()
            return
        except SchemaVersionError:
            # A vault written by a newer build — distinct from a wrong password,
            # so it gets its own message rather than the generic failure.
            self._error.setText(
                self.tr(
                    "This vault was created by a newer version of finbreak. "
                    "Please update finbreak to open it."
                )
            )
            self.unlock_failed.emit()
            return
        except OSError:
            # § 13.3's ladder writes — the rollback copy, the replacement
            # database, the sidecar — and so can opening the vault, so a full,
            # read-only or failing disk arrives here.
            # Not a failed attempt, so the throttle is left alone, for the
            # reason the VaultStateError arm above does not call
            # `_show_failure` (FIBR-0337 M7).
            log.exception("the disk refused during the unlock")
            self._error.setText(_disk_refused())
            self.unlock_failed.emit()
            return
        except MemoryError:
            self._out_of_memory()
            return
        if unlocked:
            self._throttle.reset()  # a correct password clears the counter (INV-5)
            self.unlocked.emit()
        else:
            self._show_failure()

    def _offer_rollback(self, offer: RollbackAvailableError) -> None:
        """§ 13.3's terminal branch, made offerable (FIBR-0307 finding 7).

        Reachable from the PASSWORD route only, and not by omission:
        ``_unlock_through_slot`` enters § 13.3's ladder from the master slot
        alone, because every branch below the first needs KEK-master. So the
        recovery route never reaches the terminal branch and its
        ``VaultStateError`` arm is the correct outcome there. That used to rest
        on a migration-pending sidecar carrying ``slots.master`` alone, which
        nothing enforced (FIBR-0337 M1).

        The question blocks, which is safe for the same reason
        ``main_window``'s one surviving ``exec()`` is: this runs only from the
        unlock dialog, so the vault is LOCKED and FIBR-0065's auto-lock-under-
        a-nested-loop class cannot fire behind it.

        Declining changes nothing on disk. Only S6, "start over" and a restore,
        which asks first (FIBR-0577), remove the copy, so the offer is still
        there at the next unlock.
        """
        answer = QMessageBox.question(
            self,
            _rollback_title(),
            _rollback_offer(offer.taken_at),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._error.setText(_state_error_text(offer))
            self.unlock_failed.emit()
            return
        try:
            self._service.restore_pre_upgrade_copy()
        except OSError:
            # The copy could not be moved into place — a full or read-only
            # disk. Nothing partial is left that the ladder cannot pick up
            # (restore_rollback_copy's order is what guarantees that), so the
            # honest report is the refusal, not a claim that it worked.
            log.exception("restoring the pre-upgrade copy failed")
            self._error.setText(_disk_refused())
            self.unlock_failed.emit()
            return
        self._error.setText(_rollback_restored())
        # Not `unlocked`: the vault is v1 again and still shut. The user types
        # their password once more and takes the ordinary v1 route (D2).
        self.unlock_failed.emit()

    @Slot(object)
    def _on_failure(self, exc: object) -> None:
        self._derivation_failed(exc)

    @Slot(object)
    def _on_recovery_failure(self, exc: object) -> None:
        """:meth:`_on_failure`'s counterpart for the recovery route.

        A separate slot rather than a remembered flag: the worker knows which
        credential it derived, and the connection is made where that is still
        in scope, so nothing has to survive between starting the worker and its
        failure (FIBR-0313 M5). Both now say the same thing, which names no
        credential (INV-20).
        """
        self._derivation_failed(exc)

    def _derivation_failed(self, exc: object) -> None:
        """The derivation itself raised — never a wrong credential, since a
        wrong one derives a key that simply does not open the vault. Out of
        memory for Argon2id, or cost parameters it refuses. So it is logged,
        reported as what it is, and NOT charged to the throttle: charging it
        told a user with the correct password to re-check it, with a growing
        lockout and nothing logged (FIBR-0367 audit row 32)."""
        settle(self._worker)
        self._worker = None
        self._set_busy(False)
        log.error(
            "key derivation failed",
            exc_info=exc if isinstance(exc, BaseException) else None,
        )
        self._error.setText(derivation_failed_message())
        self.unlock_failed.emit()

    def _out_of_memory(self) -> None:
        """Too little memory to open the vault with the key derived. It says
        nothing about the credential or the file, so it is not charged to the
        throttle, and the words name no credential (INV-20, FIBR-0571)."""
        log.exception("opening the vault ran out of memory")
        self._error.setText(_short_of_memory())
        self.unlock_failed.emit()

    def _show_failure(self, *, recovery: bool = False) -> None:
        # Record the failure, then start the countdown to the freshly-owed delay
        # (FIBR-0095 D3). A recorded failure always owes a delay (>= 1 s), so the
        # countdown message replaces the generic one — which is also why the
        # credential-specific branch below is reached only when the persisted
        # state did not survive its write (an unwritable window.ini), and never
        # on a working install.
        #
        # `recovery` is which credential was being tried. The sentence below
        # named the password unconditionally, and a recovery-code user has none
        # to check by construction (§ 4.6 / D6) — so it sent them to a control
        # that cannot help, on a screen that also offers a destructive reset
        # (FIBR-0313 M5). The countdown message is credential-neutral and is
        # shared unchanged.
        now = datetime.now(UTC)
        self._throttle.record_failure(now)
        remaining = self._throttle.remaining(now)
        if remaining > 0:
            self._start_countdown(remaining)
        elif recovery:
            self._error.setText(
                self.tr("Could not unlock. Check your recovery code and try again.")
            )
        else:
            self._error.setText(
                self.tr("Could not unlock. Check your password and try again.")
            )
        self.unlock_failed.emit()

    def _set_submit_enabled(self, enabled: bool) -> None:
        # The countdown affordance toggles ONLY the submit controls, of BOTH
        # routes: they share the backoff (INV-10). Cancel and Restore stay usable
        # so the owner can always leave the dialog. (Those two
        # are disabled *only* while a worker derives, via _set_busy — FIBR-0004
        # INV-2f; the cosmetic backoff countdown must not re-disable them.)
        self._unlock_button.setEnabled(enabled)
        self._password.setEnabled(enabled)
        self._recovery_button.setEnabled(enabled)
        self._recovery_code.setEnabled(enabled)
        self._show_code.setEnabled(enabled)

    def _start_countdown(self, remaining: float) -> None:
        """Show "Try again in N s", disable submit, and tick the label down to 0
        (D4 — cosmetic; the file is authoritative)."""
        self._remaining_seconds = math.ceil(remaining)
        self._show_code.setChecked(False)  # it cannot be hidden during the wait
        self._set_submit_enabled(False)
        # Disabling the field passes the focus on, to a button a stray key presses.
        focused = self.focusWidget()
        if focused is not None:
            focused.clearFocus()
        self._update_countdown_label()
        self._countdown.start()

    def _tick_countdown(self) -> None:
        self._remaining_seconds -= 1
        if self._remaining_seconds <= 0:
            self._end_countdown()  # re-enable submit; the next submit re-checks
            # Not where the user has moved on to another button meanwhile.
            if self.focusWidget() is None:
                self._attempted.setFocus()
            return
        self._update_countdown_label()

    def _end_countdown(self) -> None:
        """At zero, and when an attempt passes the gate first: the label rounds
        the wait up, so the timer can still be running then, and its last tick
        would enable the submit controls under the derivation (FIBR-0505)."""
        self._countdown.stop()
        self._set_submit_enabled(True)
        self._error.clear()

    def _update_countdown_label(self) -> None:
        self._error.setText(
            self.tr("Could not unlock. Try again in {seconds}s.").format(
                seconds=format_count(self._remaining_seconds)
            )
        )
