"""CreateAccountDialog — make an account from what a statement printed (FIBR-0086).

A small ``QDialog`` (one dialog per file, like ``ui/account_picker``): name, type,
account number and bank, each prefilled where the statement's own header says it,
and every field still editable. The import wizard opens it from the ``no_match``
outcome, where the statement carries a number no configured account has, and from
``wrong_bank``, where only another bank's accounts carry it (FIBR-0284).

The dialog is "dumb" — it takes prefill strings and hands back the entered values.
``store_created_account`` does the ``AccountService`` write for both callers, the
single-file wizard and the batch review, so the two say the same thing about what
was stored (FIBR-0502). All strings are translated and every widget sits in a
layout manager (coding.md § 5.2).
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from finbreak.importers.base import SourceAccountHint
from finbreak.models import Account, AccountType
from finbreak.services.account_match import match_account
from finbreak.services.accounts import AccountService
from finbreak.ui._widgets import select_combo_data

# The statement layout family, where it determines the account type. ``A`` is
# absent deliberately: it spans current, savings AND revolving credit, so it
# yields no type and the user picks (FIBR-0086 §4.6).
_FAMILY_TYPES = {
    "B": AccountType.HOME_LOAN.value,
    "D": AccountType.INVESTMENT.value,
}


class CreateAccountDialog(QDialog):
    def __init__(
        self,
        *,
        number: str,
        name: str | None = None,
        family: str | None = None,
        bank: str | None = None,
        banks: Sequence[str] = (),
        currencies: Sequence[str] = (),
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Create account from statement"))

        # As PRINTED, not the normalised match key — storage keeps what the
        # statement said, and every comparison normalises both sides at match
        # time, so a stored "11 222 333 4" still matches a later statement
        # printing "112223334" (FIBR-0086 §4.6).
        self._number = QLineEdit(number)
        self._number.setAccessibleName(self.tr("Account number"))

        # Only family A prints a product name before the label; B and D print
        # nothing there, so the box is left empty rather than prefilled with a
        # stray fragment.
        self._name = QLineEdit(name or "")
        self._name.setAccessibleName(self.tr("Account name"))

        # The bank the statement's reader named, where it named one (FIBR-0284).
        self._bank = QLineEdit(bank or "")
        self._bank.setAccessibleName(self.tr("Bank"))
        self._bank.setPlaceholderText(self.tr("Optional"))
        completer = QCompleter(list(banks), self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._bank.setCompleter(completer)

        # The account's currency (FIBR-0087 § 4.8). The caller passes the
        # vault's choices, base first, so the dialog starts at the base.
        self._currency = QComboBox()
        self._currency.setAccessibleName(self.tr("Currency"))
        for code in currencies:
            self._currency.addItem(code, code)

        self._type = QComboBox()
        self._type.setAccessibleName(self.tr("Account type"))
        for token, label in {
            AccountType.CURRENT.value: self.tr("Current"),
            AccountType.SAVINGS.value: self.tr("Savings"),
            AccountType.CREDIT_CARD.value: self.tr("Credit card"),
            AccountType.PERSONAL_LOAN.value: self.tr("Personal loan"),
            AccountType.HOME_LOAN.value: self.tr("Home loan"),
            AccountType.INVESTMENT.value: self.tr("Investment"),
            AccountType.OTHER.value: self.tr("Other"),
        }.items():
            self._type.addItem(label, token)
        inferred = _FAMILY_TYPES.get(family or "")
        if inferred is not None:
            select_combo_data(self._type, inferred)
        else:
            # FIBR-0086 § 4.6: where the family does not determine the type (A
            # spans current, savings and revolving credit) the user picks. The
            # combo otherwise fell to its first entry, Current, so an OK without
            # looking filed the account as one (FIBR-0407).
            self._type.insertItem(0, self.tr("— choose a type —"), None)
            self._type.setCurrentIndex(0)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(self._type.currentData() is not None)
        self._type.currentIndexChanged.connect(
            lambda _index: ok.setEnabled(self._type.currentData() is not None)
        )

        form = QFormLayout()
        form.addRow(self.tr("Name"), self._name)
        form.addRow(self.tr("Type"), self._type)
        form.addRow(self.tr("Account number"), self._number)
        form.addRow(self.tr("Bank"), self._bank)
        form.addRow(self.tr("Currency"), self._currency)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def entered_name(self) -> str:
        return self._name.text()

    def accept(self) -> None:
        # No route past the type choice, the OK button's included (FIBR-0407).
        if self._type.currentData() is None:
            return
        super().accept()

    def entered_type(self) -> str:
        account_type: str = self._type.currentData()
        return account_type

    def entered_number(self) -> str:
        return self._number.text()

    def entered_bank(self) -> str:
        return self._bank.text()

    def entered_currency(self) -> str:
        """The chosen code; "" only when the caller passed no choices."""
        return str(self._currency.currentData() or "")


def store_created_account(
    accounts: AccountService,
    dialog: CreateAccountDialog,
    hint: SourceAccountHint | None,
) -> tuple[Account, str]:
    """Store the account the user accepted in ``dialog``, and return it with the
    sentence saying what was stored.

    The sentence reports what was STORED, not what the statement printed: the
    number and bank boxes are editable, and clearing the number stores none.
    Whether later statements like ``hint`` will file themselves into the new
    account is asked of the matcher rather than assumed (FIBR-0086 INV-18).
    Claiming a match the statement does not make would promise filing that
    cannot happen.

    Raises what ``AccountService`` raises; nothing is stored when
    ``add_account`` does.
    """
    account = accounts.add_account(
        dialog.entered_name(),
        dialog.entered_type(),
        account_number=dialog.entered_number(),
        bank=dialog.entered_bank(),
        currency=dialog.entered_currency() or None,
    )
    files_itself = (
        hint is not None
        and match_account(hint, accounts.list_accounts()).account_id == account.id
    )
    if files_itself:
        note = QCoreApplication.translate(
            "CreateAccountDialog",
            "Matched account number {number} printed on this statement.",
        ).format(number=account.account_number)
    elif not account.account_number:
        note = QCoreApplication.translate(
            "CreateAccountDialog",
            "Created {name}. It has no account number, so future statements "
            "will not file themselves.",
        ).format(name=account.name)
    else:
        note = QCoreApplication.translate(
            "CreateAccountDialog",
            "Created {name}. Its account number or bank differs from this "
            "statement's, so future statements will not file themselves.",
        ).format(name=account.name)
    return account, note
