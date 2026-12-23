"""ExportDialog — choose what goes in the PDF report and (optionally) lock it.

FIBR-0013 D7. A vault-free ``QDialog`` (handed the account list + the Home
pre-fill, like ``SettingsDialog``): a period selector (Home's five modes), an
**Accounts** checkbox list under an **All accounts** master toggle, three
**section** checkboxes, and a **password** + confirm
pair with a single Show toggle. ``options()`` returns the chosen ``ExportOptions``
and is read from the ``accepted`` slot — the dialog is shown non-blocking,
never ``exec()``-ed (FIBR-0065 INV-1).

Gating (INV-14): **Export…** is enabled iff ≥ 1 section ∧ ≥ 1 account ∧ the
accounts share one currency (FIBR-0087 INV-16) ∧ the password field is empty
**or** (≥ ``MIN_EXPORT_PASSWORD_LEN`` chars ∧ equals Confirm). The
password is used **verbatim** (never ``.strip()``-ed), so an all-whitespace
password of sufficient length is permitted; a **blank** field wins — Confirm
is ignored and the export is unencrypted (INV-1). The disabled button carries
the one-line reason as its tooltip.
"""

from __future__ import annotations

from PySide6.QtCore import QLocale, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from finbreak.collation import name_sort_key
from finbreak.datetime_format import today as app_today
from finbreak.models import Account
from finbreak.services.currency import account_currency
from finbreak.services.pdf_export import ExportOptions
from finbreak.services.reporting import (
    MODE_CURRENT_MONTH,
    MODE_PREVIOUS_MONTH,
    MODE_SPECIFIC_MONTH,
    MODE_SPECIFIC_YEAR,
    MODE_YEAR_TO_DATE,
    ReportPrefs,
)
from finbreak.ui._amount import format_count
from finbreak.ui._widgets import select_combo_data

# The minimum length enforced when a password IS set (blank stays allowed, INV-14).
MIN_EXPORT_PASSWORD_LEN = 8


class ExportDialog(QDialog):
    # Emitted when Export… is clicked. The shell pops the save dialog and runs the
    # export; the dialog stays open until that succeeds (D9), so — like
    # SettingsDialog's `saved` — Ok does NOT auto-accept/close.
    export_requested = Signal()

    def __init__(
        self,
        accounts: list[Account],
        prefs: ReportPrefs,
        selected_account_ids: frozenset[int] | None,
        parent: QWidget | None = None,
        *,
        base_currency: str,
    ):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Export report as PDF"))
        self._accounts = accounts
        # Each account's currency, for the one-currency rule (FIBR-0087 INV-16).
        self._currency_of = {
            account.id: account_currency(account, base_currency) for account in accounts
        }

        layout = QVBoxLayout(self)
        layout.addWidget(self._build_period(prefs))
        layout.addWidget(self._build_accounts())
        layout.addWidget(self._build_sections())
        layout.addWidget(self._build_password())

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._export_btn = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._export_btn.setText(self.tr("Export…"))
        self._buttons.accepted.connect(self.export_requested)  # not accept() — D9
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)

        # Pre-fill accounts LAST — after every gated widget exists — because
        # ticking "All accounts" fires the toggle handler, which reads them all.
        self._apply_account_prefill(selected_account_ids)

    # -- construction ---------------------------------------------------------

    def _build_period(self, prefs: ReportPrefs) -> QWidget:
        box = QGroupBox(self.tr("Period"))
        form = QFormLayout(box)
        self._period_form = form
        self._period_selector = QComboBox()
        # The same modes as HomeView._build_selectors, which says why they are
        # listed twice.
        for label, mode in (
            (self.tr("Previous month"), MODE_PREVIOUS_MONTH),
            (self.tr("Current month"), MODE_CURRENT_MONTH),
            (self.tr("Specific month"), MODE_SPECIFIC_MONTH),
            (self.tr("Year to date"), MODE_YEAR_TO_DATE),
            (self.tr("Specific year"), MODE_SPECIFIC_YEAR),
        ):
            self._period_selector.addItem(label, mode)
        self._month_picker = QComboBox()
        locale = QLocale()  # the locale's own digits and zero (coding.md § 5.2)
        for month in range(1, 13):
            label = locale.toString(month).rjust(2, locale.zeroDigit())
            self._month_picker.addItem(label, month)
        self._year_picker = QSpinBox()
        self._year_picker.setRange(1970, 9999)
        # Pre-fill from Home's current selection (INV-7).

        today = app_today()
        select_combo_data(self._period_selector, prefs.mode)
        self._year_picker.setValue(prefs.year or today.year)
        select_combo_data(self._month_picker, prefs.month or today.month)
        self._period_selector.currentIndexChanged.connect(self._sync_period_pickers)
        form.addRow(self.tr("Period"), self._period_selector)
        form.addRow(self.tr("Month"), self._month_picker)
        form.addRow(self.tr("Year"), self._year_picker)
        self._sync_period_pickers()
        return box

    def _build_accounts(self) -> QWidget:
        box = QGroupBox(self.tr("Accounts"))
        col = QVBoxLayout(box)
        self._all_accounts_check = QCheckBox(self.tr("All accounts"))
        self._all_accounts_check.toggled.connect(self._on_all_accounts_toggled)
        col.addWidget(self._all_accounts_check)
        self._account_checks: dict[int, QCheckBox] = {}
        sort_key = name_sort_key()
        for account in sorted(self._accounts, key=lambda a: sort_key(a.name)):
            # Doubled, or Qt reads "&" as a shortcut marker and hides it.
            chk = QCheckBox(account.name.replace("&", "&&"))
            chk.toggled.connect(self._update_export_enabled)
            self._account_checks[account.id] = chk
            col.addWidget(chk)
        return box

    def _apply_account_prefill(
        self, selected_account_ids: frozenset[int] | None
    ) -> None:
        # None ⇒ All ticked (its handler disables the rows); a set ⇒ All
        # unticked, exactly those rows ticked (D7; the dashboard scope's
        # accounts, FIBR-0087 § 4.6).
        if selected_account_ids is None:
            self._all_accounts_check.setChecked(True)
        else:
            for aid, chk in self._account_checks.items():
                chk.setChecked(aid in selected_account_ids)
        self._update_export_enabled()

    def _build_sections(self) -> QWidget:
        box = QGroupBox(self.tr("Sections"))
        col = QVBoxLayout(box)
        self._summary_check = QCheckBox(self.tr("Summary"))
        self._charts_check = QCheckBox(self.tr("Charts"))
        self._transactions_check = QCheckBox(self.tr("Transactions"))
        for chk in (self._summary_check, self._charts_check, self._transactions_check):
            chk.setChecked(True)
            chk.toggled.connect(self._update_export_enabled)
            col.addWidget(chk)
        return box

    def _build_password(self) -> QWidget:
        box = QGroupBox(self.tr("Password (optional)"))
        outer = QVBoxLayout(box)
        form = QFormLayout()
        self._password = QLineEdit()
        self._password.setEchoMode(QLineEdit.EchoMode.Password)
        self._confirm = QLineEdit()
        self._confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self._password.textChanged.connect(self._update_export_enabled)
        self._confirm.textChanged.connect(self._update_export_enabled)
        form.addRow(self.tr("Password"), self._password)
        form.addRow(self.tr("Confirm"), self._confirm)
        self._show_check = QCheckBox(self.tr("Show password"))
        self._show_check.toggled.connect(self._on_show_toggled)
        self._helper = QLabel(
            self.tr(
                "Leave blank for no password. A set password must be at least "
                "{n} characters and cannot be recovered."
            ).format(n=format_count(MIN_EXPORT_PASSWORD_LEN))
        )
        self._helper.setWordWrap(True)
        outer.addLayout(form)
        outer.addWidget(self._show_check)
        outer.addWidget(self._helper)
        return box

    # -- state machine --------------------------------------------------------

    def _sync_period_pickers(self) -> None:
        mode = self._period_selector.currentData()
        # Hide the whole row: hiding only the field left its "Month" / "Year"
        # label standing beside nothing (FIBR-0393).
        self._period_form.setRowVisible(self._month_picker, mode == MODE_SPECIFIC_MONTH)
        self._period_form.setRowVisible(
            self._year_picker, mode in (MODE_SPECIFIC_MONTH, MODE_SPECIFIC_YEAR)
        )

    def _on_all_accounts_toggled(self, checked: bool) -> None:
        # All ticked ⇒ rows disabled (their state is not meaningful, options() is
        # None). Unticking ⇒ rows enabled and every row pre-ticked (D7).
        for chk in self._account_checks.values():
            chk.setEnabled(not checked)
            if not checked:
                chk.setChecked(True)
        self._update_export_enabled()

    def _on_show_toggled(self, checked: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        self._password.setEchoMode(mode)
        self._confirm.setEchoMode(mode)

    def _disabled_reason(self) -> str | None:
        if not any(
            c.isChecked()
            for c in (
                self._summary_check,
                self._charts_check,
                self._transactions_check,
            )
        ):
            return self.tr("Choose at least one section to include.")
        if self._account_ids_selection_count() < 1:
            return self.tr("Choose at least one account.")
        if len({self._currency_of[aid] for aid in self._ticked_ids()}) > 1:
            # So the dialog never hands the service a mixed scope (INV-16).
            return self.tr("Choose accounts that share one currency.")
        pw = self._password.text()  # verbatim — never stripped (INV-14)
        if pw:
            if len(pw) < MIN_EXPORT_PASSWORD_LEN:
                return self.tr("Password must be at least {n} characters.").format(
                    n=format_count(MIN_EXPORT_PASSWORD_LEN)
                )
            if pw != self._confirm.text():
                return self.tr("The passwords don't match.")
        return None

    def _account_ids_selection_count(self) -> int:
        return len(self._ticked_ids())

    def _ticked_ids(self) -> list[int]:
        """The accounts the export would cover: every one under All."""
        if self._all_accounts_check.isChecked():
            return list(self._account_checks)
        return [aid for aid, c in self._account_checks.items() if c.isChecked()]

    def _update_export_enabled(self) -> None:
        reason = self._disabled_reason()
        self._export_btn.setEnabled(reason is None)
        self._export_btn.setToolTip(reason or "")

    # -- results --------------------------------------------------------------

    def _export_button(self) -> QPushButton:
        """The Export button — a **test accessor**, not production wiring.

        Zero callers in ``src/``; the one caller is
        ``tests/features/pdf_export/test_export_dialog.py``, which drives the
        enable/disable gating through it. Labelled rather than deleted (FIBR-0216)
        so the next reader does not re-file it as dead code and remove a live test's
        only handle on this button."""
        return self._export_btn

    def _current_prefs(self) -> ReportPrefs:
        mode = self._period_selector.currentData()
        if mode == MODE_SPECIFIC_MONTH:
            return ReportPrefs(
                mode,
                year=self._year_picker.value(),
                month=self._month_picker.currentData(),
            )
        if mode == MODE_SPECIFIC_YEAR:
            return ReportPrefs(mode, year=self._year_picker.value())
        return ReportPrefs(mode)

    def options(self) -> ExportOptions:
        """The chosen options (read in the ``accepted`` slot). ``account_ids``
        is ``None`` only when **All accounts** is ticked (INV-4); a blank password
        field yields ``None`` — Confirm is ignored (INV-1)."""
        if self._all_accounts_check.isChecked():
            account_ids: frozenset[int] | None = None
        else:
            account_ids = frozenset(
                aid for aid, c in self._account_checks.items() if c.isChecked()
            )
        pw = self._password.text()
        return ExportOptions(
            prefs=self._current_prefs(),
            account_ids=account_ids,
            include_summary=self._summary_check.isChecked(),
            include_charts=self._charts_check.isChecked(),
            include_transactions=self._transactions_check.isChecked(),
            password=pw or None,
        )
