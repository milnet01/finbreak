"""First-run dialog — set the master password + base currency (FIBR-0004 INV-5).

The password is entered twice; a mismatch, an empty password, or an unsupported
currency is a form-boundary error that creates no vault and derives no key. On
success the vault is created, the app is left unlocked, and ``completed`` fires.

Re-homed from a full-screen ``QWidget`` into a non-blocking application-modal
``QDialog`` shown over the window (FIBR-0051 D2). Cancel / window-close fires
``reject()`` (the shell then quits — no vault can exist). While a derivation is in
flight (``self._worker is not None``) **all three dismissal routes no-op** — Cancel
is disabled and ``reject()`` / ``closeEvent`` return early — so the parented
``DeriveWorker`` ``QThread`` is never deleted mid-run (INV-2f).
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finbreak.datetime_format import system_timezone_id
from finbreak.errors import PasswordEmptyError, PasswordMismatchError
from finbreak.models import KdfParams, NegativeStyle
from finbreak.services.auth import (
    CURRENCY_EXPONENTS,
    DATETIME_SYSTEM,
    AmountPrefs,
    AuthService,
    DateTimePrefs,
)
from finbreak.services.password_strength import assess
from finbreak.ui._datetime_prefs import (
    populate_datetime_combos,
    read_datetime_prefs,
    system_date_sample_label,
    system_time_sample_label,
    timezone_field_names_a_zone,
)
from finbreak.ui._worker import DeriveWorker, settle

log = logging.getLogger(__name__)


class FirstRunDialog(QDialog):
    completed = Signal()
    # The freshly generated recovery code, handed to the shell for § 4.5 step
    # 8's one-time display. Emitted immediately BEFORE `completed`, and only
    # once the vault exists. Nothing retains it — INV-5 forbids the app keeping
    # it — so this signal is the only route by which anything can learn it.
    recovery_code_ready = Signal(str)
    # A translated warning: the vault was created but its display prefs were
    # not written. Emitted before `completed`, for the shell to show once open.
    prefs_not_saved = Signal(str)
    # "Restore from a backup instead" — a user with an existing `.fbk` restores it
    # rather than creating a fresh vault (FIBR-0014 INV-8/D5). The shell owns it.
    restore_requested = Signal()

    def __init__(self, service: AuthService, parent: QWidget | None = None):
        super().__init__(parent)
        self._service = service
        self._worker: DeriveWorker | None = None
        self._pending_params: KdfParams | None = None
        self._pending_currency = ""
        self.setWindowTitle(self.tr("Create your vault"))

        self._password = QLineEdit()
        self._password.setEchoMode(QLineEdit.EchoMode.Password)
        # ADVISORY only (security-model T2) -- it never blocks a password, and
        # validate_first_run is unchanged. T2 credited the app with this and
        # nothing implemented it.
        self._strength = QLabel()
        self._strength.setObjectName("passwordStrength")
        self._strength.setWordWrap(True)
        self._strength.setTextFormat(Qt.TextFormat.PlainText)
        self._password.textChanged.connect(self._update_strength)
        self._confirm = QLineEdit()
        self._confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self._currency = QComboBox()
        self._currency.addItems(list(CURRENCY_EXPONENTS))

        # The FIBR-0083 timezone / date / time controls, pre-filled with the
        # detected "system" defaults (there is no vault to read yet — D6). The
        # System-default label is the only tr()-wrapped text (INV-7).
        self._timezone = QComboBox()
        self._timezone.setObjectName("first_run_timezone")
        self._date_format = QComboBox()
        self._date_format.setObjectName("first_run_date_format")
        self._time_format = QComboBox()
        self._time_format.setObjectName("first_run_time_format")
        populate_datetime_combos(
            self._timezone,
            self._date_format,
            self._time_format,
            system_tz_label=self.tr("System default ({detected})").format(
                detected=system_timezone_id()
            ),
            system_date_label=self.tr("System default ({detected})").format(
                detected=system_date_sample_label()
            ),
            system_time_label=self.tr("System default ({detected})").format(
                detected=system_time_sample_label()
            ),
            current=DateTimePrefs(DATETIME_SYSTEM, DATETIME_SYSTEM, DATETIME_SYSTEM),
        )

        # The FIBR-0105 amount-display controls, pre-filled with the defaults (no
        # vault to read yet — INV-7): minus + colour on. Same idiom as Settings.
        self._amount_negative = QComboBox()
        self._amount_negative.setObjectName("first_run_amount_negative")
        self._amount_negative.addItem(self.tr("Minus (-)"), NegativeStyle.MINUS)
        self._amount_negative.addItem(self.tr("Brackets ( )"), NegativeStyle.BRACKETS)
        self._amount_colour = QCheckBox(self.tr("Colour amounts red/green"))
        self._amount_colour.setObjectName("first_run_amount_colour")
        self._amount_colour.setChecked(True)

        self._submit = QPushButton(self.tr("Create vault"))
        self._error = QLabel()
        self._restore_button = QPushButton(self.tr("Restore from a backup instead…"))
        self._restore_button.setObjectName("first_run_restore")
        self._restore_button.setFlat(True)

        form = QFormLayout()
        form.addRow(self.tr("Master password"), self._password)
        form.addRow("", self._strength)
        form.addRow(self.tr("Confirm password"), self._confirm)
        form.addRow(self.tr("Base currency"), self._currency)
        form.addRow(self.tr("Time zone"), self._timezone)
        form.addRow(self.tr("Date format"), self._date_format)
        form.addRow(self.tr("Time format"), self._time_format)
        form.addRow(self.tr("Negative amounts"), self._amount_negative)
        form.addRow("", self._amount_colour)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                self.tr(
                    "finbreak will give you a recovery code once your vault "
                    "exists — keep it somewhere safe and it can unlock your "
                    "vault if you ever forget this password. If you lose both, "
                    "your data cannot be recovered."
                )
            )
        )
        layout.addLayout(form)
        layout.addWidget(self._submit)
        layout.addWidget(self._error)
        layout.addWidget(self._restore_button)
        layout.addWidget(buttons)

        self._submit.clicked.connect(self._on_submit)
        self._restore_button.clicked.connect(self.restore_requested)

    def _set_busy(self, busy: bool) -> None:
        # Disabling Cancel (with the reject()/closeEvent guards below) is what
        # keeps a dismissal from deleting the parented worker mid-run (INV-2f).
        self._submit.setEnabled(not busy)
        self._cancel.setEnabled(not busy)
        self._restore_button.setEnabled(not busy)  # dismissal-like route (INV-2f)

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
    def _update_strength(self, text: str) -> None:
        """Show the advisory band. Never disables anything (security-model T2)."""
        result = assess(text)
        self._strength.setText(result.advice)
        self._strength.setProperty("strength", result.strength.value)

    def _on_submit(self) -> None:
        if self._worker is not None:
            return  # a derivation is already in flight — ignore repeat submits
        self._error.clear()
        currency = self._currency.currentText()
        password = bytearray(self._password.text().encode("utf-8"))
        confirm = bytearray(self._confirm.text().encode("utf-8"))
        try:
            self._service.validate_first_run(password, confirm, currency)
        except PasswordEmptyError:
            self._error.setText(self.tr("The password must not be empty."))
            return
        except PasswordMismatchError:
            self._error.setText(self.tr("The two passwords do not match."))
            return
        except ValueError:  # the currency, which the drop-down already limits
            log.warning("first-run details refused", exc_info=True)
            self._error.setText(
                self.tr("Those details can't be used. Please check them and try again.")
            )
            return
        if not timezone_field_names_a_zone(self._timezone):  # INV-10, FIBR-0435
            self._error.setText(
                self.tr(
                    "That time zone isn't one finbreak recognises. "
                    "Choose one from the time zone list."
                )
            )
            return

        # validate_first_run wiped the buffers above; re-encode a fresh one for
        # the derivation (the QLineEdit str is the unavoidable best-effort leak).
        self._pending_params = self._service.new_params()
        self._pending_currency = currency
        derive_password = bytearray(self._password.text().encode("utf-8"))
        self._password.clear()
        self._confirm.clear()
        self._set_busy(True)

        worker = DeriveWorker(derive_password, self._pending_params, self)  # Qt owns it
        worker.done.connect(self._on_derived)
        worker.failed.connect(self._on_failure)
        worker.finished.connect(worker.deleteLater)  # no leaked QThread per attempt
        self._worker = worker
        worker.start()

    @Slot(object)
    def _on_derived(self, raw: bytearray) -> None:
        settle(self._worker)
        self._worker = None
        self._set_busy(False)  # every worker-clearing path re-enables Cancel (D2)
        params = self._pending_params
        currency = self._pending_currency
        self._pending_params = None  # consumed — don't leave stale state on a retry
        self._pending_currency = ""
        if params is None:  # _on_submit always sets it before start — defensive
            raw[:] = bytes(len(raw))  # nothing takes the key over: wipe it
            return
        try:
            code = self._service.complete_first_run(raw, params, currency)
        except Exception:  # vault creation failed — surface, don't crash
            # In translated words; the exception's own text is English, so it
            # goes to the log rather than into a tr() sentence (FIBR-0395).
            log.warning("vault creation failed", exc_info=True)
            self._error.setText(self._creation_failed_text())
            return
        # The vault now exists, so the display prefs are written here (D6) — and
        # outside the creation guard: a failed write here is not a failed
        # creation. Reporting it as one would drop the recovery code unseen and
        # leave a dialog whose retry refuses an existing vault (FIBR-0367 row
        # 33). Each write is tried on its own; unwritten prefs read back as
        # their defaults.
        unsaved: Exception | None = None
        try:
            self._service.set_datetime_prefs(
                read_datetime_prefs(
                    self._timezone, self._date_format, self._time_format
                )
            )
        except Exception as exc:
            unsaved = exc
        try:
            self._service.set_amount_prefs(
                AmountPrefs(
                    self._amount_negative.currentData(),
                    self._amount_colour.isChecked(),
                )
            )
        except Exception as exc:
            unsaved = unsaved or exc
        if unsaved is not None:
            log.warning("first-run display settings not saved: %s", unsaved)
            # Before `completed`, like the code below, so the shell holds it.
            self.prefs_not_saved.emit(
                self.tr(
                    "Your display settings could not be saved, so the defaults "
                    "are in use. You can set them again in Settings."
                )
            )
        # § 4.5 step 8 is the SHELL's, and the code is handed over here — after
        # the vault exists, because a code displayed for a vault whose creation
        # then failed is a code the user has carefully stored for nothing. This
        # dialog does not show it itself: it is about to be torn down and its
        # children with it. Emitted BEFORE `completed`, so the shell is holding
        # the code by the time it enters the unlocked state.
        self.recovery_code_ready.emit(code)
        self.completed.emit()

    @Slot(object)
    def _on_failure(self, exc: object) -> None:
        settle(self._worker)
        self._worker = None
        self._set_busy(False)
        log.warning("first-run key derivation failed: %s", exc)
        self._error.setText(self._creation_failed_text())

    def _creation_failed_text(self) -> str:
        return self.tr("Could not create the vault. Please try again.")
