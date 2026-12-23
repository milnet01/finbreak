"""Accounts manager screen — a sortable table plus an add/edit form
(FIBR-0005 INV-7, FIBR-0113, FIBR-0283).

All strings go through ``tr()`` and every widget sits in a Qt layout manager, so
the screen is translation-ready and RTL-safe (coding.md § 5.2). The type picker
carries the stored ``AccountType`` token as item data behind a translated label,
so the DB stays language-neutral (D5).

Row identity goes through ``_table_state``: the visual row is **not** an index
into ``self._rows`` once the user sorts, so every handler resolves its target
via ``selected_index`` and the fill tags each row with its insertion index.
"""

from __future__ import annotations

from PySide6.QtCore import QStringListModel, Qt, QTimer, Signal, Slot
from PySide6.QtGui import Qt as QtGuiNamespace
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QCompleter,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from finbreak.errors import FinbreakError, VaultLockedError
from finbreak.models import (
    Account,
    AccountReconciliation,
    AccountType,
    ReconciliationStatus,
)
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.currency import account_currency, account_currency_choices
from finbreak.services.reconciliation import ReconciliationService
from finbreak.services.transactions import (
    TransactionService,
    read_base_currency,
    read_minor_unit_exponent,
    to_display_decimal,
)
from finbreak.text import NUMBER_MASK
from finbreak.ui._amount import _format_amount
from finbreak.ui._table_state import (
    SortableItem,
    enable_sorting,
    fill_guard,
    remember_columns,
    select_by_index,
    selected_index,
    tag_row,
)
from finbreak.ui._widgets import select_combo_data
from finbreak.ui.user_text import user_text


def _as_typed(text: str) -> str:
    """*text* escaped for a static ``QMessageBox``, which guesses rich text and
    has no PlainText switch: an account name can come from a statement header
    (FIBR-0493). Normal white space, so the line still wraps."""
    return QtGuiNamespace.convertFromPlainText(text, Qt.WhiteSpaceMode.WhiteSpaceNormal)


# Bank is appended as logical 5 and shown second (FIBR-0283 § 4.4): a saved
# layout keys each column by its logical index, so inserting it at 1 would hand
# Type's saved width and sort to Bank.
_COL_NAME, _COL_TYPE, _COL_NUMBER, _COL_NOTE, _COL_STATUS, _COL_BANK = range(6)
# Appended last, after Bank, so a six-column saved layout restores with every
# old column unchanged (FIBR-0087 § 4.8, FIBR-0283 § 4.4's measurement).
_COL_CURRENCY = 6

# Status-column sort key: a severity RANK, so clicking the header groups the
# accounts that need attention rather than ordering marker strings by codepoint
# (which would put an empty cell first and a 🔑-only cell last — both wrong).
_RANK_OFF, _RANK_QUIET, _RANK_RECONCILED = 0, 1, 2

# How long a reveal lasts before it re-masks itself (FIBR-0198 D3). A COPIED
# literal, not `= DEFAULT_CLIPBOARD_CLEAR_SECONDS`: importing it would pull
# services/auth.py into this module and make this window track a change to that
# default, which is exactly the tracking that decision rules out. The value is
# inherited from the app's other "sensitive thing visible for a bounded time"
# control (FIBR-0032's clipboard auto-clear) rather than invented.
_REVEAL_SECONDS = 30


def _mask_account_number(value: str | None) -> str:
    """Display form: a mask plus the last 4 characters for a value longer than
    4; a bare mask for a value of 1-4 characters (its "last 4" would be all of
    it); an empty cell when there is no number at all.

    The exposure defended against is shoulder-surfing and screenshots, not
    storage — the value already sits inside the SQLCipher vault (FIBR-0113 D2).
    This is for the **table cell** only, because a ``QTableWidgetItem`` has no
    echo mode; the form field is masked by ``QLineEdit`` echo mode instead and
    always carries the RAW stored value, or an Update would write ``"•••• 7890"``
    back into the vault as the account number.
    """
    if not value:
        return ""
    return f"{NUMBER_MASK} {value[-4:]}" if len(value) > 4 else NUMBER_MASK


# Marks a combo entry added for one account's stored value.
_UNOFFERED_ROLE = Qt.ItemDataRole.UserRole + 1


def _drop_unoffered(combo: QComboBox) -> None:
    """Remove the entry ``_show_stored`` added; the first entry is then shown if
    that one was."""
    last = combo.count() - 1
    if combo.itemData(last, _UNOFFERED_ROLE):
        was_shown = combo.currentIndex() == last
        combo.removeItem(last)
        if was_shown:
            combo.setCurrentIndex(0)


def _show_stored(combo: QComboBox, value: str) -> None:
    """Select ``value``. One the app does not offer, written outside it, is listed
    while its account is shown: leaving the last account's value up let Update
    store that one (FIBR-0492). The service refuses to save it."""
    if combo.currentData() == value:
        return
    _drop_unoffered(combo)
    if combo.findData(value) < 0:
        combo.addItem(value, value)
        combo.setItemData(combo.count() - 1, True, _UNOFFERED_ROLE)
    select_combo_data(combo, value)


class AccountsWidget(QWidget):
    done = Signal()

    def __init__(
        self,
        service: AuthService,
        parent: QWidget | None = None,
        *,
        show_done: bool = True,
    ):
        super().__init__(parent)
        self._accounts = AccountService(service.vault)
        # The per-account balance-reconciliation health check (FIBR-0177 D6). The
        # vault is kept so ``_refresh`` can read the money-display exponent (from the
        # connection) + the base currency, which each row's own currency falls back
        # to, to render an "off by" magnitude (FIBR-0087 INV-13).
        self._vault = service.vault
        self._reconciliation = ReconciliationService(service.vault)

        self.setWindowTitle(self.tr("Accounts"))

        # Token -> translated label, in a fixed order; the label is display-only,
        # the token (itemData) is what is stored (D5).
        self._type_labels = {
            AccountType.CURRENT.value: self.tr("Current"),
            AccountType.SAVINGS.value: self.tr("Savings"),
            AccountType.CREDIT_CARD.value: self.tr("Credit card"),
            AccountType.PERSONAL_LOAN.value: self.tr("Personal loan"),
            AccountType.HOME_LOAN.value: self.tr("Home loan"),
            AccountType.INVESTMENT.value: self.tr("Investment"),
            AccountType.OTHER.value: self.tr("Other"),
        }

        # Parallel row state, initialised BEFORE the table is built and its
        # selection signal connected, so a signal emitted during construction or
        # the first fill cannot reach an unset attribute. ``_with_pw`` is a
        # separate member because the has-a-saved-password flag deliberately
        # does NOT live on ``Account`` (FIBR-0193 INV-4 keeps the credential out
        # of every listing) — dropping it silently disables the Forget gating.
        self._rows: list[Account] = []
        self._with_pw: set[int] = set()

        self._table = QTableWidget(0, 7)
        # A distinct objectName so remember_columns keys this table uniquely and
        # it cannot cross-corrupt another table's saved layout (FIBR-0012).
        self._table.setObjectName("accounts_table")
        self._table.setHorizontalHeaderLabels(
            [
                self.tr("Name"),
                self.tr("Type"),
                self.tr("Account number"),
                self.tr("Note"),
                self.tr("Status"),
                self.tr("Bank"),
                self.tr("Currency"),
            ]
        )
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        enable_sorting(self._table)  # click a header to sort; second click toggles
        # Before remember_columns, so "Bank second" is both the first-run layout
        # and the one Reset layout restores. A five-column saved layout, once
        # restored, leaves Bank at the end instead (§ 4.4, measured).
        self._table.horizontalHeader().moveSection(_COL_BANK, 1)
        remember_columns(self._table)  # persist column widths/order across sessions

        self._name = QLineEdit()
        self._name.setPlaceholderText(self.tr("Account name"))
        # A placeholder vanishes once the user types and is not a reliable
        # accessible-name source; set an explicit accessible name so a screen
        # reader announces both fields (WCAG 1.3.1/3.3.2). (indie-review M-dlg3)
        self._name.setAccessibleName(self.tr("Account name"))
        self._account_number = QLineEdit()
        self._account_number.setPlaceholderText(self.tr("Account number (optional)"))
        self._account_number.setAccessibleName(self.tr("Account number"))
        # Masked on the form by echo mode, since selecting a row populates it —
        # a plain field would put the number on screen whenever anyone clicks an
        # account, defeating D2 on the same screen that masks the column. Still
        # fully editable, exactly like any password box.
        self._account_number.setEchoMode(QLineEdit.EchoMode.Password)
        self._note = QLineEdit()
        self._note.setPlaceholderText(self.tr("Note (optional)"))
        self._note.setAccessibleName(self.tr("Note"))
        self._bank = QLineEdit()
        self._bank.setPlaceholderText(self.tr("Bank (optional)"))
        self._bank.setAccessibleName(self.tr("Bank"))
        # Suggests the banks already recorded plus KNOWN_BANKS; the model is
        # refilled in _refresh, so a newly typed bank is offered next time.
        self._bank_completer = QCompleter(self)
        self._bank_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._bank.setCompleter(self._bank_completer)
        # The account's currency (FIBR-0087 § 4.8): base first, so Add starts
        # there. Disabled on a selected account that is in use, whose currency
        # is locked.
        self._currency = QComboBox()
        self._currency.setAccessibleName(self.tr("Currency"))
        for code in account_currency_choices(service.vault.connection):
            self._currency.addItem(code, code)
        # Session-scoped reveal: constructed unchecked, written to no store.
        # A lock needs no extra code to reset it — MainWindow._lock() destroys
        # the workspace and the next unlock builds a fresh widget (FIBR-0198 D2).
        self._reveal = QCheckBox(self.tr("Show account numbers"))
        self._reveal_timer = QTimer(self)  # parented — dies with the widget
        self._reveal_timer.setSingleShot(True)
        self._reveal_timer.setInterval(_REVEAL_SECONDS * 1000)
        # Precise, not Qt's default Coarse: a coarse timer may shift its deadline
        # by up to 5% to coalesce wakeups, so the re-mask could land up to ~1.5s
        # LATE and `remainingTime()` legitimately reads above the interval
        # (measured: 12 of 25 reads once the event loop has registered it). This
        # is a bound on how long a sensitive value stays on screen, so it should
        # mean what it says; the cost for one 30-second single-shot is nil.
        self._reveal_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._reveal_timer.timeout.connect(self._on_reveal_timeout)
        self._type = QComboBox()
        self._type.setAccessibleName(self.tr("Account type"))
        for token, label in self._type_labels.items():
            self._type.addItem(label, token)
        self._add_button = QPushButton(self.tr("Add"))
        self._update_button = QPushButton(self.tr("Update selected"))
        self._delete_button = QPushButton(self.tr("Delete selected"))
        # Clears the selected account's remembered statement PDF password (FIBR-0128).
        # Disabled until a selected account actually has one saved; never reveals it.
        self._forget_pw_button = QPushButton(self.tr("Forget statement password"))
        # Selection-dependent from the start: nothing is selected on a fresh
        # build, so these must not begin life clickable (FIBR-0204).
        self._update_button.setEnabled(False)
        self._delete_button.setEnabled(False)
        self._forget_pw_button.setEnabled(False)
        # The "back to Home" Done button is meaningless when this widget is a
        # permanent tab, so it is not built when show_done=False (FIBR-0052
        # INV-12); the `done` signal stays (unfired) so no caller/test breaks.
        self._done_button = QPushButton(self.tr("Done")) if show_done else None
        self._error = QLabel()
        # PlainText, never the default AutoText: an error can quote an account
        # name, and a name can come from a statement header (FIBR-0493).
        self._error.setTextFormat(Qt.TextFormat.PlainText)

        # Two rows: Name + Type + Bank above, Account number + Note below with the
        # two buttons at the end. Inline on the tab, not a dialog — it preserves the
        # type-a-name-and-hit-Add flow (D3).
        add_row = QGridLayout()
        add_row.addWidget(self._name, 0, 0)
        add_row.addWidget(self._type, 0, 1)
        add_row.addWidget(self._bank, 0, 2)
        add_row.addWidget(self._currency, 0, 3)
        add_row.addWidget(self._account_number, 1, 0)
        add_row.addWidget(self._note, 1, 1)
        add_row.addWidget(self._add_button, 1, 2)
        add_row.addWidget(self._update_button, 1, 3)

        actions = QHBoxLayout()
        actions.addWidget(self._delete_button)
        actions.addWidget(self._forget_pw_button)
        actions.addStretch()
        if self._done_button is not None:
            actions.addWidget(self._done_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self._table)
        layout.addWidget(self._reveal)  # its own row, between table and form
        layout.addLayout(add_row)
        layout.addWidget(self._error)
        layout.addLayout(actions)

        self._add_button.clicked.connect(self._on_add)
        self._update_button.clicked.connect(self._on_update)
        self._delete_button.clicked.connect(self._on_delete)
        self._forget_pw_button.clicked.connect(self._on_forget_password)
        if self._done_button is not None:
            self._done_button.clicked.connect(self.done)
        # Selecting an account loads every input, so the same form serves
        # both Add (nothing selected) and Update (D8 — the seeded Default
        # account is renamed / retyped here).
        self._table.itemSelectionChanged.connect(self._on_selection_changed)
        self._reveal.toggled.connect(self._on_reveal_toggled)

        self._refresh()

    def _selected_account(self) -> Account | None:
        """The selected row's ``Account``, resolved through the row tag rather
        than the visual row — the two diverge the moment the user sorts."""
        index = selected_index(self._table)
        return self._rows[index] if index is not None else None

    def _apply_selection_gating(self) -> None:
        """Enable the selection-dependent buttons for the current selection.

        Update and Delete need a selected account; Forget additionally needs that
        account to have a saved statement password (FIBR-0128 D3).

        Update and Delete used to be gated on nothing at all, so after a refill —
        which clears the selection, since the table repopulates inside
        ``fill_guard`` — they stayed clickable and their handlers hit
        ``if account is None: return`` and did nothing. Silently: no change, no
        error, and the form still full of the account's details, because this
        helper deliberately never touches the form so a ``_refresh()`` cannot wipe
        in-progress typing. The only cue was an unhighlighted row. The other four
        tabs all re-run their gating slot at the end of a refill; Accounts was the
        outlier (FIBR-0204).

        Gating ONLY. Called from ``_on_selection_changed`` and ``_refresh``;
        FIBR-0198's reveal handler is the third site, and it is the one that makes
        a separate helper necessary rather than tidy, because it fires with a
        selection LIVE.
        """
        account = self._selected_account()
        self._update_button.setEnabled(account is not None)
        self._delete_button.setEnabled(account is not None)
        self._forget_pw_button.setEnabled(
            account is not None and account.id in self._with_pw
        )

    @Slot()
    def _on_reveal_timeout(self) -> None:
        """Re-mask on expiry by unchecking the box, so the re-mask travels the
        same path as a manual uncheck and has one implementation. (Calling this
        on an already-unchecked box emits nothing and is harmless.)"""
        self._reveal.setChecked(False)

    @Slot(bool)
    def _on_reveal_toggled(self, revealed: bool) -> None:
        """The one handler that owns the reveal transition, over both surfaces.

        The order is partly forced: step 1 must precede step 4, because the
        selected id has to be captured before ``_refresh()`` replaces
        ``self._rows``, and steps 4 → 5 → 6 must run in that sequence.
        """
        # (1) capture the selection before _refresh() replaces self._rows
        account = self._selected_account()
        selected_id = None if account is None else account.id
        currency_locked = not self._currency.isEnabled()
        type_shown, currency_shown = (
            self._type.currentData(),
            self._currency.currentData(),
        )
        # (2) the form field's echo mode — the ExportDialog._on_show_toggled
        # idiom. This is the ONLY thing that changes it (INV-3).
        self._account_number.setEchoMode(
            QLineEdit.EchoMode.Normal if revealed else QLineEdit.EchoMode.Password
        )
        # (3) restart (not extend) the single-shot timer, or cancel it
        if revealed:
            self._reveal_timer.start()
        else:
            self._reveal_timer.stop()
        # (4) re-render both surfaces; clear-then-fill leaves no selection
        self._refresh()
        # (5) restore the selection WITHOUT waking _on_selection_changed, which
        # would repopulate every input from storage over a half-typed edit
        # (INV-4). The unblock is in a finally: a raise between the two would
        # leave the table permanently deaf to selection.
        if selected_id is not None:
            self._table.blockSignals(True)
            try:
                self._select_account(selected_id)
            finally:
                self._table.blockSignals(False)
        # (6) what step 5 suppressed that still has to happen. The refill let go of
        # the account's currency lock and of any value the app does not offer, and
        # the same account is selected again (FIBR-0492).
        self._apply_selection_gating()
        self._set_currency_locked(currency_locked)
        _show_stored(self._type, type_shown)
        _show_stored(self._currency, currency_shown)

    @Slot()
    def _on_add(self) -> None:
        self._error.clear()
        try:
            self._accounts.add_account(
                self._name.text(),
                self._type.currentData(),
                account_number=self._account_number.text(),
                note=self._note.text(),
                bank=self._bank.text(),
                currency=self._currency.currentData(),
            )
        except VaultLockedError:
            return  # auto-lock fired mid-edit — silent, like the delete handlers
        except (ValueError, FinbreakError) as exc:
            self._error.setText(user_text(exc))
            return
        self._currency.setCurrentIndex(0)  # back to the base currency
        # Only the line edits. NOT the Type picker: QComboBox.clear()
        # removes its ITEMS, which would destroy the seven type entries and the
        # token-behind-label contract __init__ builds.
        self._name.clear()
        self._account_number.clear()
        self._note.clear()
        self._bank.clear()
        self._refresh()

    @Slot()
    def _on_update(self) -> None:
        self._error.clear()
        account = self._selected_account()
        if account is None:
            return
        try:
            self._accounts.update_account(
                account.id,
                self._name.text(),
                self._type.currentData(),
                # Raw field text — the service normalises. Keyword-only, so a
                # positional call raises TypeError (FIBR-0193 § 4.2).
                account_number=self._account_number.text(),
                note=self._note.text(),
                bank=self._bank.text(),
                currency=self._currency.currentData(),
            )
        except VaultLockedError:
            return  # auto-lock fired mid-edit — silent, like the delete handlers
        except (ValueError, FinbreakError) as exc:
            self._error.setText(user_text(exc))
            return
        self._refresh()

    @Slot()
    def _on_selection_changed(self) -> None:
        # Gate the Forget button BEFORE the no-selection early-return, so a
        # cleared selection (every _refresh clears it) actually disables the
        # button rather than leaving it stale-enabled (FIBR-0128 D3).
        self._apply_selection_gating()
        account = self._selected_account()
        if account is None:
            # Leave the form untouched — a cleared selection must not wipe
            # in-progress input, and _refresh() now clears the selection every
            # time (INV-22). Only the currency lock and a value the app does not
            # offer go: they belonged to the account that was selected, not to a
            # new one being added.
            self._set_currency_locked(False)
            _drop_unoffered(self._type)
            _drop_unoffered(self._currency)
            return
        try:
            base = read_base_currency(self._vault.connection)
            in_use = self._accounts.is_in_use(account.id)
        except VaultLockedError:
            return  # a queued click delivered after an auto-lock
        self._name.setText(account.name)
        _show_stored(self._type, account.type)
        # The RAW stored value, never the mask — the field is masked by echo
        # mode, and writing the mask here would round-trip "•••• 7890" into the
        # vault on the next Update (§ 4.1).
        self._account_number.setText(account.account_number or "")
        self._note.setText(account.note or "")
        self._bank.setText(account.bank or "")
        _show_stored(self._currency, account_currency(account, base))
        self._set_currency_locked(in_use)

    def _set_currency_locked(self, locked: bool) -> None:
        self._currency.setEnabled(not locked)
        self._currency.setToolTip(
            self.tr(
                "The currency cannot change once the account holds "
                "transactions or statements."
            )
            if locked
            else ""
        )

    @Slot()
    def _on_forget_password(self) -> None:
        self._error.clear()
        # Resolve the target ABOVE the confirm and act on the captured Account
        # below it. Nothing in this item can invalidate a selection mid-confirm;
        # FIBR-0198's auto-hide timer fires inside the confirm's nested event
        # loop, which is why the capture matters (that spec's § 4.5).
        account = self._selected_account()
        if account is None:  # defensive — the button gating precludes it
            return
        # Confirm before wiping, mirroring the delete action (FIBR-0128 D3). Forgetting
        # is recoverable (re-learned on the next locked import), but it's still the
        # user's saved credential, so it gets the same guard.
        if (
            QMessageBox.question(
                self,
                self.tr("Forget statement password"),
                _as_typed(
                    self.tr("Forget the saved statement password for “{name}”?").format(
                        name=account.name
                    )
                ),
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            self._accounts.set_pdf_password(account.id, None)
        except VaultLockedError:
            # An idle auto-lock can fire while the confirm box is open — silent,
            # like every other handler here (FIBR-0128 INV-5).
            return
        self._refresh()

    @Slot()
    def _on_delete(self) -> None:
        self._error.clear()
        # Target resolved ABOVE the confirm, acted on below — see
        # _on_forget_password for why the capture matters.
        account = self._selected_account()
        if account is None:
            return
        try:
            self._accounts.require_deletable(account.id)
        except VaultLockedError:
            return
        except FinbreakError as exc:  # refused, so there is nothing to confirm
            self._error.setText(user_text(exc))
            return
        # Confirm before deleting — parity with the Categories/Statements delete
        # actions, which all confirm (indie-review H-E). Only an empty account gets
        # this far, so a plain confirm is enough.
        if (
            QMessageBox.question(
                self,
                self.tr("Delete account"),
                _as_typed(
                    self.tr("Delete the account “{name}”?").format(name=account.name)
                ),
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            self._accounts.delete_account(account.id)
        except VaultLockedError:
            # An idle auto-lock can fire while the confirm box is open (INV-14).
            return
        except FinbreakError as exc:
            # AccountInUseError / LastAccountError — show the message, remove
            # nothing (INV-6 reflected through the UI).
            self._error.setText(user_text(exc))
            return
        self._refresh()

    def _select_account(self, account_id: int) -> None:
        """Select the row displaying ``account_id``, whatever the sort order.

        The id is mapped to a POSITION first: ``select_by_index`` matches the
        insertion index written by ``tag_row``, and ids are 1-based database
        keys while indices are 0-based positions — the two silently disagree.
        An absent id leaves the current selection unchanged.
        """
        for index, account in enumerate(self._rows):
            if account.id == account_id:
                select_by_index(self._table, index)
                return

    def clear_rows(self) -> None:
        """Drop the parallel row list at LOCK time (FIBR-0322).

        ``_rows`` holds ``Account`` objects, account numbers included, and the
        shell's item-model clear does not reach a Python list. ``_with_pw`` goes
        with it because ``_refresh`` assigns the two together — leaving one
        populated beside an empty other is the asymmetry that invites a later
        bug, and it is ids only, so it is consistency rather than exposure.
        """
        self._rows = []
        self._with_pw = set()

    def _status_text(self, recon_text: str, key_text: str) -> str:
        """The Status cell: either part alone, or both through one template so a
        translation can reorder and re-punctuate them (FIBR-0396)."""
        if recon_text and key_text:
            return self.tr("{reconciliation} · {password}").format(
                reconciliation=recon_text, password=key_text
            )
        return recon_text or key_text

    def _refresh(self) -> None:
        # The guard wraps the WHOLE pre-fill read block, not a named subset. All
        # six reads reach ``Vault.connection``, which is where VaultLockedError
        # is raised, so whichever runs first is the one that raises — scoping it
        # to today's first read would silently stop covering the hazard the day
        # someone reorders them. Reachable because FIBR-0198's auto-hide timeout
        # can land between the vault locking and the widget being deleted
        # (_clear_live uses a DEFERRED deleteLater), so this swallows it
        # silently, as the four vault-reading _on_* handlers already do.
        try:
            # Presence only — the id-set query never pulls the stored password
            # into the UI (FIBR-0128 INV-1); a marked row shows a
            # screen-reader-legible marker.
            rows = self._accounts.list_accounts()
            with_pw = self._accounts.account_ids_with_pdf_password()
            # The reconciliation health check for every account, read once
            # (FIBR-0177 D6). A total map, so ``statuses[account.id]`` is always
            # present. Money-display bits come from the vault connection + base
            # currency, like the sibling tabs.
            statuses = self._reconciliation.account_statuses()
            exponent = read_minor_unit_exponent(self._vault.connection)
            base = TransactionService(self._vault).base_currency()
            banks = self._accounts.bank_suggestions()
        except VaultLockedError:
            # Neither self._rows nor self._with_pw has been re-assigned and the
            # table is untouched, so the previous render stays intact — which on
            # the one path this guard exists for is already off-screen, because
            # _lock()'s _clear_live() removeWidget runs synchronously before the
            # event loop can deliver the queued timeout.
            return
        self._rows = rows
        self._with_pw = with_pw
        self._bank_completer.setModel(QStringListModel(banks, self._bank_completer))
        with fill_guard(self._table):
            # CLEAR-then-fill (D6, INV-22): a surviving selection would ride its
            # item through the re-sort and resolve to a DIFFERENT account. The
            # clear now lives in `fill_guard` itself (FIBR-0204) — this widget was
            # the only one of five that had it, and the seam is where it belongs —
            # so there is no local setRowCount(0) here any more.
            self._table.setRowCount(len(self._rows))
            for row, account in enumerate(self._rows):
                # Each row's "off by" in its own account's currency (INV-13).
                currency = account_currency(account, base)
                recon_text = self._reconciliation_suffix(
                    statuses[account.id], exponent, currency
                )
                key_text = (
                    self.tr("🔑 statement password saved")
                    if account.id in self._with_pw
                    else ""
                )
                items = {
                    _COL_NAME: QTableWidgetItem(account.name),
                    # The translated LABEL, not the stored token, or the column
                    # ships `credit_card` where the list showed "Credit card".
                    _COL_TYPE: QTableWidgetItem(
                        self._type_labels.get(account.type, account.type)
                    ),
                    # Reads self._reveal.isChecked(), NOT the bool _on_reveal_
                    # toggled receives: _refresh() also runs from Add, Update,
                    # Delete, Forget and MainWindow._refresh_tab, where there is
                    # no toggle event and so no parameter to read. Safe inside
                    # the handler too — QCheckBox updates its check state before
                    # emitting `toggled`. The raw branch is None-guarded:
                    # Account.account_number is `str | None`, and a number-less
                    # row must still render "" while revealed.
                    _COL_NUMBER: QTableWidgetItem(
                        (account.account_number or "")
                        if self._reveal.isChecked()
                        else _mask_account_number(account.account_number)
                    ),
                    # `Account.note` is `str | None` and QTableWidgetItem(None)
                    # raises TypeError — the seeded Default has no note, so this
                    # is the first fill of almost every vault.
                    _COL_NOTE: QTableWidgetItem(account.note or ""),
                    # Reconciliation text FIRST, key second — a deliberate
                    # reversal of the old list line, because the column sorts by
                    # reconciliation severity.
                    _COL_STATUS: SortableItem(
                        self._status_text(recon_text, key_text),
                        self._severity_rank(statuses[account.id]),
                    ),
                    _COL_BANK: QTableWidgetItem(account.bank or ""),
                    _COL_CURRENCY: QTableWidgetItem(currency),
                }
                for col, item in items.items():
                    self._table.setItem(row, col, item)
                # AFTER the column-0 setItem: tag_row reads table.item(row, 0)
                # and silently no-ops when it is missing, which would leave every
                # selection unresolvable with no error anywhere.
                tag_row(self._table, row, row)
        self._apply_selection_gating()

    @staticmethod
    def _severity_rank(recon: AccountReconciliation) -> int:
        """The Status column's sort key — problems first, reconciled last."""
        if recon.status is ReconciliationStatus.OFF:
            return _RANK_OFF
        if recon.status is ReconciliationStatus.RECONCILED:
            return _RANK_RECONCILED
        return _RANK_QUIET  # NOT_ENOUGH_DATA / NOT_SUPPORTED

    def _reconciliation_suffix(
        self, recon: AccountReconciliation, exponent: int, symbol: str
    ) -> str:
        """The per-row reconciliation marker (FIBR-0177 D6): ``✓`` for a reconciled
        account, ``⚠ off by {money}`` for a single-period discrepancy (the magnitude
        rendered through the shared money formatter, currency-driven — not a
        hard-coded "R"), ``⚠ {n} periods don't reconcile`` for several, and **nothing**
        for NOT_ENOUGH_DATA / NOT_SUPPORTED (quiet, like an account with no saved
        password).

        Keeps its name though the output is now part of a Status **cell** rather
        than a line suffix — renaming it would touch FIBR-0177's citations for no
        behavioural gain. The three literals dropped their leading ``"  ·  "``
        separator when the marker moved into a cell (FIBR-0113 § 4.2).
        """
        if recon.status is ReconciliationStatus.RECONCILED:
            return self.tr("✓ balances reconcile")
        if recon.status is ReconciliationStatus.OFF:
            if recon.off_pair_count == 1:
                money = _format_amount(
                    to_display_decimal(abs(recon.discrepancy_minor), exponent), symbol
                )
                return self.tr("⚠ off by {money}").format(money=money)
            return self.tr("⚠ {n} periods don't reconcile").format(
                n=recon.off_pair_count
            )
        return ""
