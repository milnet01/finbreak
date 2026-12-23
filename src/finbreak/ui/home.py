"""HomeView — the Home **dashboard** (FIBR-0012 D6, superseding the FIBR-0051 table).

An internal ``QStackedWidget`` toggling between the **getting-started** page (shown
when the vault holds zero transactions) and the **dashboard** (shown once there is
data). The toggle is observable via ``current_page().objectName()``
(``home_page_empty`` / ``home_page_dashboard``, INV-7).

The dashboard leads with the breakdown (FIBR-0143): for a chosen period (defaulting
to last month, persisted) — a period + account selector, the plain-English
**month-summary** strip (FIBR-0231; hidden whenever the vault cannot support a
comparison, and for every year mode), a slim **Net** strip, then
three side-by-side columns (Expenditure / Income / Transfers), each a **pie** + a
coloured header (name + total) + an expandable **breakdown tree**; below them a
full-width **recurring-money** card and the demoted 12-month **trend** bar strip.
Confirmed transfers are excluded from Income / Spending (the ``ReportingService`` does
the exclusion); money moved between the user's own accounts never counts. The recurring
card ignores the period and the account — it sums the confirmed recurring money of
every account in the selected scope's currency (FIBR-0087). The raw transaction
table moved to the Transactions tab.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal

from PySide6.QtCharts import QChart, QChartView
from PySide6.QtCore import QLocale, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QTreeWidgetItemIterator,
    QVBoxLayout,
    QWidget,
)
from sqlcipher3.dbapi2 import DatabaseError

from finbreak.datetime_format import today as app_today
from finbreak.errors import VaultLockedError
from finbreak.models import (
    DrillLabels,
    DrillNode,
    MonthlyTotal,
    NegativeStyle,
    RecurringSummary,
    Summary,
)
from finbreak.services.accounts import AccountService
from finbreak.services.alerts import AlertService
from finbreak.services.month_summary import MonthSummaryService
from finbreak.services.preferences import AmountPrefs, PreferencesService
from finbreak.services.recurring import RecurringService
from finbreak.services.reporting import (
    MODE_CURRENT_MONTH,
    MODE_PREVIOUS_MONTH,
    MODE_SPECIFIC_MONTH,
    MODE_SPECIFIC_YEAR,
    MODE_YEAR_TO_DATE,
    ReportingService,
    ReportPrefs,
)
from finbreak.ui._amount import (
    amount_colours,
    format_amount,
    format_count,
)
from finbreak.ui._table_state import fit_columns, remember_columns
from finbreak.ui._widgets import select_combo_data
from finbreak.ui.charts import (
    ChartTheme,
    build_breakdown_donut,
    build_trend_chart,
    pie_legend_html,
    replace_chart,
    screen_chart_theme,
)
from finbreak.ui.month_summary import MonthSummaryStrip

log = logging.getLogger(__name__)


# Which amount colour a label takes, kept on the label for a live theme switch: the
# field of ``AmountColours``, never the figure, which must not outlive a lock.
_DIRECTION = "amount_direction"
# The columns whose amounts are coloured. Transfers have no direction.
_COLUMN_DIRECTION = {"expenditure": "negative", "income": "positive"}


def _tint(label: QLabel, direction: str | None) -> None:
    """Colour ``label`` as money in ("positive") or out ("negative")."""
    label.setProperty(_DIRECTION, direction)
    colour = getattr(amount_colours(), direction) if direction else None
    label.setStyleSheet(f"color: {colour.name()}" if colour else "")


def _net_direction(net: Decimal) -> str:
    """A net figure's direction. Zero is green, no shortfall, unlike a zero
    Amount on the Transactions tab, which stays uncoloured (FIBR-0143 D5)."""
    return "positive" if net >= 0 else "negative"


@dataclass
class _Column:
    """The pinned widgets of one dashboard column (FIBR-0143 D1) — a pie with its
    legend and empty-state placeholder, a two-line header (name + total), and a
    breakdown tree. Held so ``refresh()`` can re-render each column in place."""

    pie: QChartView
    legend: QLabel
    empty: QLabel
    name: QLabel
    total: QLabel
    tree: QTreeWidget


class HomeView(QWidget):
    add_account_requested = Signal()
    import_requested = Signal()
    add_transaction_requested = Signal()
    alerts_requested = Signal()

    def __init__(
        self,
        reporting: ReportingService,
        accounts: AccountService,
        preferences: PreferencesService,
        recurring: RecurringService,
        alerts: AlertService,
        # FIBR-0231: added LAST, before ``amount_prefs`` — which is the sixth
        # positional slot today, so inserting ahead of it would silently re-bind
        # any positional sixth argument to this service. Every caller passes
        # ``amount_prefs`` by keyword.
        month_summary: MonthSummaryService,
        amount_prefs: AmountPrefs | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._reporting = reporting
        self._accounts = accounts
        self._preferences = preferences
        self._recurring = recurring
        self._alerts = alerts
        self._month_summary = month_summary
        self._amount_prefs = amount_prefs or AmountPrefs(NegativeStyle.MINUS, True)
        # Guards the programmatic selector loads from re-triggering a persist.
        self._loading = False

        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_getting_started())
        self._stack.addWidget(self._build_dashboard())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._stack)

        self._load_prefs_into_selectors(self._preferences.report_prefs())
        self.refresh()

    # --- construction ------------------------------------------------------ #
    def _build_getting_started(self) -> QWidget:
        page = QWidget()
        page.setObjectName("home_page_empty")

        add_account = QPushButton(self.tr("Add an account"))
        import_statement = QPushButton(self.tr("Import a statement"))
        add_transaction = QPushButton(self.tr("Add a transaction"))
        add_account.clicked.connect(self.add_account_requested)
        import_statement.clicked.connect(self.import_requested)
        add_transaction.clicked.connect(self.add_transaction_requested)

        layout = QVBoxLayout(page)
        layout.addStretch()
        layout.addWidget(QLabel(self.tr("Welcome to finbreak. To get started:")))
        layout.addWidget(add_account)
        layout.addWidget(import_statement)
        layout.addWidget(add_transaction)
        layout.addStretch()
        return page

    def _build_dashboard(self) -> QWidget:
        page = QWidget()
        page.setObjectName("home_page_dashboard")
        # Selectors → Net strip → three columns → recurring card → trend strip make a
        # tall page, so the content scrolls (D1). The page keeps its object name;
        # findChild searches recursively, so the scroll wrap is transparent to lookups.
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        content.setObjectName("dashboard_content")
        # FIBR-0186: a readable floor for the content — not per-widget fixed sizes.
        # Narrower than this and the three donut columns squash into unreadable
        # slivers; the scroll area scrolls instead. A MINIMUM (never setFixedSize)
        # so a larger system font or display scale grows the layout rather than
        # clipping it, which is why the scroll area sets widgetResizable above.
        content.setMinimumSize(880, 620)
        layout = QVBoxLayout(content)

        layout.addLayout(self._build_selectors())

        # The plain-English summary (FIBR-0231) is the FIRST thing on the page: a
        # reader who stops after one line must have read the most useful line.
        self._month_strip = MonthSummaryStrip()
        layout.addWidget(self._month_strip)

        # The slim Net strip above the columns (D4) — re-homes the old Net tile.
        self._net_value = QLabel("")
        self._net_value.setObjectName("dashboard_net")
        layout.addWidget(self._net_value)

        # The three breakdown columns (D1), rendered left-to-right in the mockup's
        # order Expenditure / Income / Transfers; each an equal-stretch card.
        columns = QHBoxLayout()
        self._columns: dict[str, _Column] = {}
        for key in ("expenditure", "income", "transfers"):
            columns.addWidget(self._build_column(key), 1)
        layout.addLayout(columns)

        # The full-width recurring-money card (D5) and the demoted trend strip (D6).
        layout.addWidget(self._build_recurring_card())
        self._trend_chart = QChartView()
        self._trend_chart.setObjectName("dashboard_trend_chart")
        self._trend_chart.setRenderHint(QPainter.RenderHint.Antialiasing)
        layout.addWidget(self._trend_chart)

        scroll.setWidget(content)
        outer.addWidget(scroll)
        return page

    def _build_column(self, key: str) -> QWidget:
        """One breakdown column: a pie + its empty placeholder (only one visible), a
        two-line header (name + total), and a read-only breakdown tree (D1/D7). The
        service pre-sorts every level (INV-7), so the tree's own sort is off."""
        col = QWidget()
        col.setObjectName(f"dashboard_col_{key}")
        v = QVBoxLayout(col)

        pie = QChartView()
        pie.setObjectName(f"dashboard_pie_{key}")
        pie.setRenderHint(QPainter.RenderHint.Antialiasing)
        legend = QLabel("")
        legend.setObjectName(f"dashboard_legend_{key}")
        legend.setTextFormat(Qt.TextFormat.RichText)
        legend.setWordWrap(True)
        legend.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty = QLabel(self.tr("No data for this period"))
        empty.setObjectName(f"dashboard_pie_empty_{key}")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v.addWidget(pie)
        v.addWidget(legend)
        v.addWidget(empty)

        name = QLabel("")
        name.setObjectName(f"dashboard_heading_{key}")
        total = QLabel("")
        total.setObjectName(f"dashboard_total_{key}")
        v.addWidget(name)
        v.addWidget(total)

        tree = QTreeWidget()
        tree.setObjectName(f"dashboard_breakdown_{key}")
        tree.setColumnCount(2)
        tree.setHeaderLabels([self.tr("Name"), self.tr("Amount")])
        tree.setSortingEnabled(False)
        remember_columns(tree)  # widths, persisted per key (FIBR-0192)
        v.addWidget(tree)

        self._columns[key] = _Column(pie, legend, empty, name, total, tree)
        return col

    def _build_recurring_card(self) -> QWidget:
        """The recurring-money card shell (D5); its body is rebuilt each refresh into
        either a figures row (In / Out / Net) or a single hint line."""
        card = QWidget()
        card.setObjectName("dashboard_recurring")
        v = QVBoxLayout(card)
        v.addWidget(QLabel(self.tr("Recurring")))
        self._recurring_grid = QGridLayout()
        v.addLayout(self._recurring_grid)
        return card

    def _build_selectors(self) -> QHBoxLayout:
        row = QHBoxLayout()

        self._period_selector = QComboBox()
        self._period_selector.setObjectName("period_selector")
        # ExportDialog lists the same modes: lupdate files each label under the
        # class that calls tr(), so the two lists stay apart and a test compares
        # them.
        for label, mode in (
            (self.tr("Previous month"), MODE_PREVIOUS_MONTH),
            (self.tr("Current month"), MODE_CURRENT_MONTH),
            (self.tr("Specific month"), MODE_SPECIFIC_MONTH),
            (self.tr("Year to date"), MODE_YEAR_TO_DATE),
            (self.tr("Specific year"), MODE_SPECIFIC_YEAR),
        ):
            self._period_selector.addItem(label, mode)
        self._period_selector.currentIndexChanged.connect(self._on_period_changed)

        self._month_picker = QComboBox()
        self._month_picker.setObjectName("period_month")
        locale = QLocale()  # the locale's own digits and zero (coding.md § 5.2)
        for month in range(1, 13):
            label = locale.toString(month).rjust(2, locale.zeroDigit())
            self._month_picker.addItem(label, month)
        self._month_picker.currentIndexChanged.connect(self._on_period_changed)

        self._year_picker = QSpinBox()
        self._year_picker.setObjectName("period_year")
        # Bounds for picking only, not limits on the stored data: 9999 is the last
        # four-digit year, and 1970 is an arbitrary floor.
        self._year_picker.setRange(1970, 9999)
        self._year_picker.valueChanged.connect(self._on_period_changed)

        self._account_selector = QComboBox()
        self._account_selector.setObjectName("account_selector")
        self._account_selector.currentIndexChanged.connect(self._on_account_changed)

        # The alerts surface (FIBR-0185): a fixed-height button carrying the count,
        # not a card whose height varies with it. The shell opens the dialog on the
        # signal (tracked _open_dialog, so an auto-lock tears it down).
        self._alerts_button = QPushButton(self.tr("Alerts"))
        self._alerts_button.setObjectName("alerts_button")
        self._alerts_button.setEnabled(False)  # until refresh_alerts finds any
        self._alerts_button.clicked.connect(self.alerts_requested)

        row.addWidget(self._period_selector)
        row.addWidget(self._month_picker)
        row.addWidget(self._year_picker)
        row.addStretch()
        row.addWidget(self._alerts_button)
        row.addWidget(self._account_selector)
        return row

    # --- selector state ---------------------------------------------------- #
    def _load_prefs_into_selectors(self, prefs: ReportPrefs) -> None:
        """Set the period + secondary pickers from a stored ``ReportPrefs`` without
        re-triggering a persist. Specific pickers default to the stored value, else
        the current calendar month / year."""

        self._loading = True
        try:
            select_combo_data(self._period_selector, prefs.mode)
            today = app_today()
            self._year_picker.setValue(prefs.year or today.year)
            select_combo_data(self._month_picker, prefs.month or today.month)
            self._sync_picker_visibility()
        finally:
            self._loading = False

    def _sync_picker_visibility(self) -> None:
        mode = self._period_selector.currentData()
        self._month_picker.setVisible(mode == MODE_SPECIFIC_MONTH)
        self._year_picker.setVisible(mode in (MODE_SPECIFIC_MONTH, MODE_SPECIFIC_YEAR))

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

    def _scope(self) -> tuple[str, frozenset[int] | None]:
        """The selector's scope as ``(currency, account_ids)`` (FIBR-0087 § 4.6).

        An item's data is an account id (that account), a currency code (that
        currency's accounts; a vault of two or more currencies), or ``None``
        ("All accounts" in a vault of one, which still passes ``None``)."""
        data: int | str | None = self._account_selector.currentData()
        by_id = self._accounts.account_currencies()
        if isinstance(data, int):
            return by_id.get(data, self._reporting.base_currency()), frozenset({data})
        if isinstance(data, str):
            return data, frozenset(i for i, c in by_id.items() if c == data)
        codes = self._accounts.vault_currencies()
        return (codes[0] if codes else self._reporting.base_currency()), None

    # --- signals ----------------------------------------------------------- #
    def _on_period_changed(self) -> None:
        if self._loading:
            return
        self._sync_picker_visibility()
        # The selector has already moved, so any standing sentence now names the
        # WRONG month — and refresh()'s own clear cannot save us here, because the
        # persist below is itself a vault write that can raise VaultLockedError
        # before refresh() is ever entered (FIBR-0231 INV-13). Clearing here is
        # what makes § 4.9's guarantee — "whatever raises, and wherever, the strip
        # is already empty" — true of this path too.
        self._month_strip.clear()
        # Persist the new period (the account is NOT persisted, D6), then re-render.
        # An auto-lock mid-interaction surfaces as VaultLockedError from the write or
        # a subsequent vault read — caught (specifically, not a bare except) so the UI
        # never crashes, matching the other tabs' slot guards (coding.md § 2).
        saved = True
        try:
            try:
                self._preferences.set_report_prefs(self._current_prefs())
            except (DatabaseError, MemoryError):
                # A full disk, an I/O error, no memory. The selector has moved, so
                # the figures still follow it (FIBR-0585).
                log.warning("saving the Home period failed", exc_info=True)
                saved = False
            try:
                self.refresh()
            except (DatabaseError, MemoryError):
                if saved:
                    raise
                log.warning("reading the Home period failed too", exc_info=True)
        except VaultLockedError:
            return
        if not saved:
            QMessageBox.warning(
                self,
                self.tr("Period not saved"),
                self.tr(
                    "finbreak could not save the period you chose, so it will not "
                    "be remembered. The disk may be full, or the computer short of "
                    "memory. Free some space, close other programs, then choose "
                    "the period again."
                ),
            )

    def _on_account_changed(self) -> None:
        if self._loading:
            return
        try:
            self.refresh()  # account is session-only, not persisted (D6)
        except VaultLockedError:
            return

    # --- shell / test accessors -------------------------------------------- #
    def current_page(self) -> QWidget | None:
        return self._stack.currentWidget()

    def transaction_count(self) -> int:
        """Live whole-vault count — the shell's status-bar source (D6/D11)."""
        return self._reporting.transaction_count()

    def set_amount_prefs(self, prefs: AmountPrefs) -> None:
        """Adopt new amount-display prefs and re-render (the column totals, Net strip,
        and recurring figures reformat/recolour)."""
        self._amount_prefs = prefs
        self.refresh()

    def current_prefs(self) -> ReportPrefs:
        """The dashboard's live period selection — the export dialog's pre-fill
        (D7). Thin public wrapper over the private selector read."""
        return self._current_prefs()

    def scope_account_ids(self) -> frozenset[int] | None:
        """The selected scope's accounts (``None`` = every account, in a vault of
        one currency) — the export dialog's account pre-fill (D7)."""
        return self._scope()[1]

    def scope_currency(self) -> str:
        """The selected scope's currency — what the Alerts dialog lists."""
        return self._scope()[0]

    # --- render ------------------------------------------------------------ #
    def refresh(self) -> None:
        # FIBR-0231 INV-13: clear the month strip FIRST, before any vault read.
        # Not every caller wraps refresh() in an `except VaultLockedError`; one
        # line here covers them all, because whatever raises, and wherever, the
        # strip is already empty. A stale
        # figure in a tile is ambiguous; a stale SENTENCE naming a month is a
        # positive false claim.
        self._month_strip.clear()
        # ONE clock reading for every figure the strip is compared against
        # (FIBR-0231 § 4.9): the strip and the tiles must not straddle midnight,
        # which is what INV-10 asserts. Deliberately not "every read in this
        # method" — refresh_alerts() keeps its own app_today() (FIBR-0172
        # D8/INV-16), and the alert count ignores the period, so it is not a
        # figure the sentence is measured against.
        today = app_today()
        # Getting-started iff the vault holds zero transactions (INV-7).
        if self._reporting.transaction_count() == 0:
            self._stack.setCurrentIndex(0)
            return
        self._rebuild_account_selector()
        prefs = self._current_prefs()
        # FIBR-0013 D4: the reporting layer takes an account *set* (None ⇒ all).
        # The scope holds one currency, and every figure is shown in it
        # (FIBR-0087 § 4.6).
        currency, account_ids = self._scope()
        self._drill_currency = currency

        # The plain-English summary sits above the tiles it characterises, so it
        # is account-scoped exactly as they are (FIBR-0231 INV-11) and reads the
        # same ``today``. ``None`` — a year mode, or too little history — hides
        # the strip entirely; the service owns that decision, not this view.
        self._month_strip.set_summary(
            self._month_summary.summary(prefs, account_ids, today), currency
        )

        # The Net strip (D4) is the one summary()-sourced figure; the column headers
        # come from the drill nodes, which equal Summary by FIBR-0138 INV-1.
        self._render_net(self._reporting.summary(prefs, account_ids, today), currency)

        # One drill_down() feeds all three columns (D2). HomeView (a QObject) owns the
        # tr()-ed fixed strings, keeping the non-QObject ReportingService translation-
        # free — the same pattern the pie's tr("Uncategorised") / tr("Other") uses.
        labels = DrillLabels(
            income=self.tr("Income"),
            spending=self.tr("Spending"),
            transfers=self.tr("Transfers"),
            uncategorised=self.tr("Uncategorised"),
            transfer_pair=self.tr("{source} → {target}"),
        )
        income, spending, transfers = self._reporting.drill_down(
            prefs, account_ids, today, labels=labels
        )
        # Node → column map (load-bearing: drill_down order ≠ display order, D2).
        self._render_column("expenditure", spending, currency)
        self._render_column("income", income, currency)
        self._render_column("transfers", transfers, currency)

        self._render_trend(self._reporting.monthly_trend(prefs, account_ids, today))
        # The recurring card takes no prefs (INV-3/D5), only the scope's currency.
        self._render_recurring(self._recurring.summary(today, currency), currency)
        # Alerts likewise ignore the period, count the scope's currency only, and
        # are clock-injected (FIBR-0172 D8/INV-16, FIBR-0087 § 4.6).
        self.refresh_alerts()
        self._stack.setCurrentIndex(1)

    def _rebuild_account_selector(self) -> None:
        """Rebuild the account combo preserving the current in-session selection —
        re-select the held item if it still exists, else the first item.

        A vault of one currency (or none) lists "All accounts" then each account,
        as before FIBR-0087. Two or more list one "All <code> accounts" item per
        currency instead, so no item mixes currencies (§ 4.6)."""
        held = self._account_selector.currentData()
        currencies = self._accounts.vault_currencies()
        self._loading = True
        try:
            self._account_selector.clear()
            if len(currencies) > 1:
                for code in currencies:
                    self._account_selector.addItem(
                        self.tr("All {currency} accounts").format(currency=code), code
                    )
            else:
                self._account_selector.addItem(self.tr("All accounts"), None)
            for account in self._accounts.list_accounts():
                self._account_selector.addItem(account.name, account.id)
            select_combo_data(self._account_selector, held)
        finally:
            self._loading = False

    def _render_net(self, summary: Summary, currency: str) -> None:
        """The slim Net strip (D4/INV-6): Summary.net, sign-coloured when the pref is
        on — the identical logic the old Net tile used, moved not rewritten."""
        style = self._amount_prefs.negative_style
        # One message, not "Net" joined to the amount by an f-string: a translator
        # given the label alone cannot put it after the number, which some
        # languages need (coding.md § 5.2).
        self._net_value.setText(
            self.tr("Net {amount}").format(
                amount=format_amount(summary.net, currency, style)
            )
        )
        _tint(
            self._net_value,
            _net_direction(summary.net) if self._amount_prefs.colour else None,
        )

    def _render_column(self, key: str, node: DrillNode, currency: str) -> None:
        """Render one column from its branch node (D2/D7): the header (name + total)
        both take the branch colour when the pref is on; the pie mirrors the node's
        direct children (palette-coloured, never the branch sign colour); the tree
        shows the branch's children (not the branch header row, which the header is)."""
        col = self._columns[key]
        style = self._amount_prefs.negative_style
        col.name.setText(node.label)
        col.total.setText(format_amount(node.amount, currency, style))
        self._tint_header(key)

        slices = [(child.label, child.amount) for child in node.children]
        if slices:
            col.empty.setVisible(False)
            col.pie.setVisible(True)
            chart = build_breakdown_donut(slices, self.tr("Other"), self._chart_theme())
            replace_chart(col.pie, chart)
            col.legend.setText(pie_legend_html(chart))
            col.legend.setVisible(True)
        else:
            # No children — hide the pie (kept present), show the placeholder (D8).
            col.pie.setVisible(False)
            col.legend.setVisible(False)
            col.empty.setVisible(True)
            replace_chart(col.pie, QChart())  # free the old chart and its series

        col.tree.clear()
        root = col.tree.invisibleRootItem()
        branch_colour = self._branch_colour(key)
        for child in node.children:
            self._add_node(root, child, branch_colour)
        if col.tree.isVisible():
            fit_columns(col.tree)

    def _direction(self, key: str) -> str | None:
        """Column ``key``'s direction, or None where its amounts stay uncoloured."""
        return _COLUMN_DIRECTION.get(key) if self._amount_prefs.colour else None

    def _branch_colour(self, key: str) -> QColor | None:
        direction = self._direction(key)
        return getattr(amount_colours(), direction) if direction else None

    def _tint_header(self, key: str) -> None:
        _tint(self._columns[key].name, self._direction(key))
        _tint(self._columns[key].total, self._direction(key))

    def retint_amounts(self) -> None:
        """Recolour the figures already drawn, after a live theme switch
        (FIBR-0596). Not a ``refresh()``: that collapses the breakdown lists the
        user has opened. The charts are the shell's to recolour."""
        for label in self.findChildren(QLabel):
            if direction := label.property(_DIRECTION):
                _tint(label, direction)
        for key, col in self._columns.items():
            colour = self._branch_colour(key)
            if colour is None:
                continue
            items = QTreeWidgetItemIterator(col.tree)
            while (item := items.value()) is not None:
                item.setForeground(1, QBrush(colour))
                items += 1

    def _render_recurring(self, summary: RecurringSummary, currency: str) -> None:
        """The recurring card body (D5/INV-5): a three-figure In / Out / Net row over
        the confirmed monthly totals, or a single hint line when nothing is confirmed.
        In/Out colours are forced by role (Out is an outflow though its value is
        positive); Net follows its sign. Rebuilt each refresh."""
        while self._recurring_grid.count():
            item = self._recurring_grid.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(
                    None
                )  # detach now so findChild can't see the stale one
        style = self._amount_prefs.negative_style
        coloured = self._amount_prefs.colour
        # Gate on the two DIRECTIONAL totals, not net: equal confirmed in and out
        # cancel to a zero net while still being real recurring money to show (INV-5).
        if summary.monthly_in == 0 and summary.monthly_out == 0:
            self._recurring_grid.addWidget(
                QLabel(
                    self.tr(
                        "Confirm recurring items on the Recurring tab to see them here."
                    )
                ),
                0,
                0,
                1,
                3,
            )
            return
        self._recurring_grid.addWidget(QLabel(self.tr("Per month")), 0, 0, 1, 3)
        figures = (
            (
                self.tr("In"),
                summary.monthly_in,
                "positive",
                "dashboard_recurring_in",
            ),
            (
                self.tr("Out"),
                summary.monthly_out,
                "negative",
                "dashboard_recurring_out",
            ),
            (
                self.tr("Net"),
                summary.net,
                _net_direction(summary.net),
                "dashboard_recurring_net",
            ),
        )
        for column, (caption, value, direction, object_name) in enumerate(figures):
            self._recurring_grid.addWidget(QLabel(caption), 1, column)
            figure = QLabel(format_amount(value, currency, style))
            figure.setObjectName(object_name)
            if coloured:
                _tint(figure, direction)
            self._recurring_grid.addWidget(figure, 2, column)

    def refresh_alerts(self) -> None:
        """Set the Alerts button's count + enabled state (FIBR-0185). The button is
        the dashboard's whole alert surface now, so the page's height never varies
        with the alert count — which is what used to shove everything below it. The
        list itself (and each alert's dismiss control) lives in ``AlertsDialog``,
        opened by the shell on ``alerts_requested``. Clock-injected via
        ``app_today()`` like the recurring card (FIBR-0172 D8/INV-16), and
        ``VaultLockedError``-silent: an auto-lock mid-render leaves the button inert
        rather than crashing the dashboard."""
        try:
            currency = self.scope_currency()
            count = sum(
                alert.currency == currency for alert in self._alerts.alerts(app_today())
            )
        except VaultLockedError:
            count = 0
        self.set_alert_count(count)

    def set_alert_count(self, count: int) -> None:
        """Render the Alerts button for a count someone else already computed.

        Split out of ``refresh_alerts`` (FIBR-0216) for the dismiss path: the
        AlertsDialog re-renders its rows on every dismiss, which computes the alert
        set — a full unfiltered transaction scan plus a recurring-detection pass —
        and then this button recomputed the identical set for its number. Twice per
        click, for a value the dialog was holding."""
        self._alerts_button.setText(
            self.tr("Alerts ({count})").format(count=format_count(count))
            if count
            else self.tr("Alerts")
        )
        self._alerts_button.setEnabled(count > 0)

    def _chart_theme(self) -> ChartTheme:
        return screen_chart_theme(self.palette().text().color())

    def _render_trend(self, trend: list[MonthlyTotal]) -> None:
        replace_chart(
            self._trend_chart,
            build_trend_chart(
                trend,
                self.tr("Income"),
                self.tr("Spending"),
                self._chart_theme(),
            ),
        )

    def _add_node(
        self,
        parent_item: QTreeWidgetItem,
        node: DrillNode,
        branch_colour: QColor | None = None,
    ) -> QTreeWidgetItem:
        """Insert ``node`` (and its descendants) under ``parent_item``. A merchant or
        account-pair node — one whose children are all individual-transaction leaves —
        with ``count > 1`` shows the ``×N`` suffix (D7); category / top / txn nodes
        show the bare label."""
        item = QTreeWidgetItem(parent_item)
        is_group = (
            node.count > 1
            and bool(node.children)
            and all(not child.children for child in node.children)
        )
        if is_group:
            item.setText(
                0,
                self.tr("{label} ×{count}").format(
                    label=node.label, count=format_count(node.count)
                ),
            )
        else:
            item.setText(0, node.label)
        item.setText(
            1,
            format_amount(
                node.amount, self._drill_currency, self._amount_prefs.negative_style
            ),
        )
        item.setTextAlignment(
            1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        if branch_colour is not None:
            item.setForeground(1, QBrush(branch_colour))
        for child in node.children:
            self._add_node(item, child, branch_colour)
        return item
