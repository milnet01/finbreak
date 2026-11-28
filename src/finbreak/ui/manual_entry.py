"""ManualEntryDialog — add one transaction (FIBR-0051 D3).

The Account/Date/Amount/Description form lifted out of the old ``MainWindow``,
now a modal ``QDialog`` opened by the ``Manual entry`` action. On **Add** it calls
the unchanged ``TransactionService.add_transaction``; a reused ``parse_transaction``
``ValueError`` (invalid amount/description) is shown in-dialog and the dialog
stays open (INV-9). On a successful Add it emits ``committed`` — the shell shows a
fresh Home + updates the status count — and the shell closes it. Shown
non-blocking (``setModal(True)`` + ``show()``) and tracked by the shell so an
auto-lock closes it before the vault shuts (INV-4b).
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from finbreak.datetime_format import today_qdate
from finbreak.errors import VaultLockedError
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.transactions import TransactionService
from finbreak.ui._amount import parse_amount_input
from finbreak.ui.user_text import user_text


class ManualEntryDialog(QDialog):
    committed = Signal()

    def __init__(self, service: AuthService, parent: QWidget | None = None):
        super().__init__(parent)
        self._transactions = TransactionService(service.vault)
        self._accounts = AccountService(service.vault)
        self.setWindowTitle(self.tr("Add transaction"))

        self._account = QComboBox()
        for account in self._accounts.list_accounts():
            self._account.addItem(account.name, account.id)
        self._date = QDateEdit(today_qdate())
        self._date.setCalendarPopup(True)
        # Unambiguous ISO-style YYYY/MM/DD, not the locale's ambiguous M/D/YY.
        # Date *input* stays fixed; the user-configurable *display* format shipped
        # in FIBR-0083 (Settings), which owns this now (not FIBR-0014).
        self._date.setDisplayFormat("yyyy/MM/dd")
        self._amount = QLineEdit()
        # The example is NOT tr()-able (FIBR-0216), and it stays "-12.34" now that
        # `parse_amount_input` accepts the locale form too (FIBR-0219). The hint
        # and the parser must not be able to disagree: the C form is accepted
        # under EVERY locale (FIBR-0219 INV-3), so this one literal is honest
        # everywhere, while a translated "z. B. -12,34" would promise a shape the
        # parser refuses under en_US. An example of a machine-readable format is
        # data, like a currency code (coding.md § 5.2); the label beside it
        # carries the translatable words.
        self._amount.setPlaceholderText("-12.34")
        self._description = QLineEdit()
        self._error = QLabel()
        # PlainText: an error can quote text the user or a statement supplied.
        self._error.setTextFormat(Qt.TextFormat.PlainText)

        form = QFormLayout()
        form.addRow(self.tr("Account"), self._account)
        form.addRow(self.tr("Date"), self._date)
        form.addRow(self.tr("Amount"), self._amount)
        _add_hint(
            form,
            self._amount,
            self.tr(
                "Money in is a plain number. Money out starts with a minus sign (-)."
            ),
        )
        form.addRow(self.tr("Description"), self._description)
        _add_hint(
            form,
            self._description,
            self.tr("What it was for: the shop, the bill, or who paid you."),
        )

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._add_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._add_button.setText(self.tr("Add"))
        # Ok drives _on_add (which keeps the dialog open on error / emits committed
        # on success), NOT accept() — the shell owns the close on committed.
        buttons.accepted.connect(self._on_add)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._error)
        layout.addWidget(buttons)

    @Slot()
    def _on_add(self) -> None:
        self._error.clear()
        account_id = self._account.currentData()
        if account_id is None:  # no account (empty picker) — a defensive UI guard,
            # unreachable on any open vault (≥1 account always exists, INV-9).
            self._error.setText(self.tr("Create an account first."))
            return
        occurred_on = self._date.date().toString(Qt.DateFormat.ISODate)
        try:
            self._transactions.add_transaction(
                account_id,
                occurred_on,
                # The ONE locale-aware seam (FIBR-0219). It hands `add_transaction`
                # a Decimal, which passes straight through to the unchanged,
                # C-locale-only `parse_transaction` — every other rejection (zero,
                # non-finite, over-precise, past the 64-bit bound) stays single-homed
                # there, and its ValueError contract is what the handler below reads.
                parse_amount_input(self._amount.text()),
                self._description.text(),
            )
        except VaultLockedError:
            # add_transaction reads the vault (the currency exponent) before
            # parsing; an auto-lock while this dialog is open would otherwise
            # crash the slot. Return silently, like every peer handler. (H2)
            return
        except ValueError as exc:
            self._error.setText(user_text(exc))
            return
        self.committed.emit()


def _add_hint(form: QFormLayout, field: QWidget, text: str) -> None:
    """A short, always-visible line under ``field`` saying what it wants
    (FIBR-0049). A placeholder alone vanishes once typing starts; the same words
    go to the field's accessible description so a screen reader hears them.
    It goes in the field column only: ``addRow("", hint)`` would add an empty
    label a screen reader could announce."""
    label = QLabel(text)
    label.setWordWrap(True)
    field.setAccessibleDescription(text)
    form.setWidget(form.rowCount(), QFormLayout.ItemRole.FieldRole, label)
