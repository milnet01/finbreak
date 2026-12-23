"""FIBR-0143 — the dashboard-focus rework (breakdown is the hero).

Two layers, per the spec's test plan:

* the new **`build_breakdown_donut`** builder (`ui/charts.py`) — a column's ≤8-wedge
  pie from generic ``(label, amount)`` slices, its own cap-and-collapse loop, palette
  colours, empty-safe (INV-4/INV-8);
* the reworked **`HomeView`** three-column dashboard (`ui/home.py`) — per-column pie +
  header + breakdown tree, a Net strip, a recurring-money card, the trend strip demoted
  to the bottom (INV-1..INV-9), driven headless + qtbot over a seeded vault.

Every displayed figure still comes from the existing money aggregations (no new service
code); the column totals equal the FIBR-0138 drill nodes, which equal the FIBR-0012
``Summary`` (INV-1). The spending donut / PDF path is untouched (regression, D10).
"""

from datetime import date
from decimal import Decimal

import pytest
from PySide6.QtCharts import QChart, QPieSeries
from PySide6.QtGui import QColor

from finbreak.ui.charts import ChartTheme

pytestmark = pytest.mark.features

_THEME = ChartTheme(
    text=QColor("#ffffff"),
    positive=QColor("#4E9F3D"),
    negative=QColor("#C0504D"),
    background=None,
)


# --------------------------------------------------------------------------- #
# build_breakdown_donut — the column pie builder (D3, INV-4/INV-8)
# --------------------------------------------------------------------------- #
def _slices(n):
    """``n`` generic slices, descending magnitude (the service pre-sorts)."""
    return [(f"c{i}", Decimal(1000 - i)) for i in range(1, n + 1)]


def test_breakdown_donut_all_shown_when_within_cap(qapp):
    """≤ 8 slices → every slice a wedge, no synthetic Other (D3)."""
    from finbreak.ui.charts import build_breakdown_donut

    chart = build_breakdown_donut(_slices(8), "Other", _THEME)
    assert isinstance(chart, QChart)
    (series,) = chart.series()
    assert isinstance(series, QPieSeries)
    labels = [s.label() for s in series.slices()]
    assert labels == [f"c{i}" for i in range(1, 9)]  # all 8, no Other
    assert "Other" not in labels


def test_breakdown_donut_collapses_tail_into_other_over_cap(qapp):
    """> 8 slices → top 7 kept + one Other wedge summing the tail (D3)."""
    from finbreak.ui.charts import build_breakdown_donut

    slices = _slices(10)  # 10 > 8
    chart = build_breakdown_donut(slices, "Other", _THEME)
    (series,) = chart.series()
    assert isinstance(series, QPieSeries)
    wedges = series.slices()
    assert len(wedges) == 8  # 7 kept + Other
    labels = [w.label() for w in wedges]
    assert labels[:7] == [f"c{i}" for i in range(1, 8)]  # kept order preserved
    assert labels[7] == "Other"
    tail_sum = sum((amt for _, amt in slices[7:]), Decimal(0))
    assert wedges[7].value() == pytest.approx(float(tail_sum))


def test_breakdown_donut_kept_wedges_take_palette_no_neutral_grey(qapp):
    """Every kept wedge (incl. what would be Uncategorised) takes a palette colour —
    ``build_breakdown_donut`` has no reserved neutral-grey slot (D3)."""
    from finbreak.ui.charts import _DONUT_PALETTE, _OTHER_COLOUR, build_breakdown_donut

    chart = build_breakdown_donut(_slices(10), "Other", _THEME)
    (series,) = chart.series()
    assert isinstance(series, QPieSeries)
    wedges = series.slices()
    assert [w.color() for w in wedges[:7]] == _DONUT_PALETTE[:7]  # palette, in order
    assert wedges[7].color() == _OTHER_COLOUR  # the tail wedge is the Other neutral


def test_breakdown_donut_is_a_donut_with_hole(qapp):
    """The column pie is the same donut shape the dashboard already shows (D3)."""
    from finbreak.ui.charts import build_breakdown_donut

    chart = build_breakdown_donut(_slices(3), "Other", _THEME)
    (series,) = chart.series()
    assert isinstance(series, QPieSeries)
    assert series.holeSize() == pytest.approx(0.4)
    assert chart.legend().labelColor() == _THEME.text  # themed, not ambient palette


def test_breakdown_donut_empty_is_no_wedges_never_raises(qapp):
    """An empty branch → a chart with no data slices, no exception (INV-4)."""
    from finbreak.ui.charts import build_breakdown_donut

    chart = build_breakdown_donut([], "Other", _THEME)
    (series,) = chart.series()
    assert isinstance(series, QPieSeries)
    assert series.slices() == []


def test_breakdown_donut_does_not_touch_the_spending_donut(qapp):
    """Regression (D10): the PDF/spending donut builder is byte-for-byte unchanged —
    its Uncategorised-by-id neutral-grey wedge still resolves from the same module."""
    from finbreak.models import CategorySpend
    from finbreak.ui.charts import _UNCAT_COLOUR, _donut_wedges

    spending = [
        CategorySpend(category_id=1, name="c1", amount=Decimal(100)),
        CategorySpend(category_id=None, name="", amount=Decimal(50)),  # Uncategorised
    ]
    wedges = _donut_wedges(spending, "Uncategorised", "Other")
    assert wedges[1] == (
        "Uncategorised",
        Decimal(50),
        _UNCAT_COLOUR,
    )  # neutral-grey kept


# --------------------------------------------------------------------------- #
# HomeView — the three-column dashboard (qtbot). Seeding mirrors the FIBR-0138
# drilldown fixtures. The recurring card is unscoped (INV-3/D5): HomeView reads
# ``app_today()``, so that is pinned to ``_TODAY`` and the seeds count back from it.
# --------------------------------------------------------------------------- #
from datetime import timedelta  # noqa: E402

from conftest import _PW  # noqa: E402
from finbreak.models import Direction, DrillLabels  # noqa: E402
from finbreak.repositories.accounts import AccountRepository  # noqa: E402
from finbreak.repositories.categories import CategoryRepository  # noqa: E402
from finbreak.repositories.transactions import TransactionRepository  # noqa: E402
from finbreak.services.accounts import AccountService  # noqa: E402
from finbreak.services.auth import AuthService  # noqa: E402
from finbreak.services.categories import CategoryService  # noqa: E402
from finbreak.services.categorization import CategorizationService  # noqa: E402
from finbreak.services.month_summary import MonthSummaryService  # noqa: E402
from finbreak.services.preferences import PreferencesService  # noqa: E402
from finbreak.services.recurring import RecurringService  # noqa: E402
from finbreak.services.reporting import (  # noqa: E402
    MODE_SPECIFIC_MONTH,
    MODE_SPECIFIC_YEAR,
    ReportingService,
    ReportPrefs,
)
from finbreak.services.transfer_detection import TransferDetectionService  # noqa: E402
from finbreak.ui._amount import (  # noqa: E402
    amount_colours,
    format_amount,
)

_JAN = ReportPrefs(MODE_SPECIFIC_MONTH, year=2026, month=1)
# A specific month resolves the same whatever today is; the service still needs one.
_TODAY = date(2026, 7, 12)


@pytest.fixture(autouse=True)
def _pinned_app_today(monkeypatch):
    """HomeView's day is ``_TODAY``, the day the recurring seeds count back from.

    Seeding from the machine clock while HomeView reads ``app_today()`` agreed
    only while the zone setting was "system" and no midnight fell in between.
    """
    import finbreak.ui.home as home_module

    monkeypatch.setattr(home_module, "app_today", lambda: _TODAY)


@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


def _two_accounts(service):
    accounts = AccountService(service.vault)
    first = AccountRepository(service.vault.connection).list_all()[0].id
    second = accounts.add_account("Savings", "savings").id
    return first, second


def _add(service, account_id, amount_minor, occurred_on="2026-01-05", description="x"):
    return TransactionRepository(service.vault.connection).add(
        account_id, occurred_on, amount_minor, description
    )


def _root(service, kind):
    roots = CategoryRepository(service.vault.connection).children_of(None)
    return next(r for r in roots if r.kind == kind)


def _expenditure_leaf(service, name="Ztest Groceries"):
    return (
        CategoryService(service.vault)
        .add_category(_root(service, "expenditure").id, name)
        .id
    )


def _set_cat(service, txn_id, category_id):
    CategorizationService(service.vault).set_manual_category(txn_id, category_id)


def _confirm_recurring(service, account_id, amount_minor, desc):
    """Seed 4 monthly occurrences ending at ``_TODAY`` (30-day gaps → the monthly
    band, active as of that day) and confirm the detected merchant. Returns the key."""
    today = _TODAY
    for k in range(4):
        _add(
            service,
            account_id,
            amount_minor,
            (today - timedelta(days=30 * k)).isoformat(),
            desc,
        )
    rec = RecurringService(service.vault)
    # Confirm the candidate whose direction matches the seeded sign (so the net-zero
    # test can confirm an OUT then an IN of the same merchant without ambiguity).
    want = Direction.OUT if amount_minor < 0 else Direction.IN
    item = next(c for c in rec.candidates(today, "ZAR") if c.direction is want)
    rec.confirm(item.direction, item.merchant_key)
    return rec


def _home(service, amount_prefs=None):
    from finbreak.services.alerts import AlertService
    from finbreak.ui.home import HomeView

    return HomeView(
        ReportingService(service.vault),
        AccountService(service.vault),
        PreferencesService(service.vault),
        recurring=RecurringService(service.vault),
        alerts=AlertService(service.vault),
        month_summary=MonthSummaryService(service.vault),
        amount_prefs=amount_prefs,
    )


def _seed_full(service):
    """Income + categorised & uncategorised spend + a confirmed transfer, in Jan."""
    a, b = _two_accounts(service)
    _add(service, a, 300000, "2026-01-03", "SALARY")  # income 3000
    groceries = _expenditure_leaf(service)
    _set_cat(
        service, _add(service, a, -40000, "2026-01-04", "POS WOOLWORTHS"), groceries
    )
    _add(service, a, -15000, "2026-01-06", "CORNER SHOP")  # uncategorised expense
    debit = _add(service, a, -100000, "2026-01-10", "to savings")
    credit = _add(service, b, 100000, "2026-01-10", "from current")
    TransferDetectionService(service.vault).confirm(debit, credit)
    PreferencesService(service.vault).set_report_prefs(_JAN)
    return a, b


def _labels():
    return DrillLabels(
        income="Income",
        spending="Spending",
        transfers="Transfers",
        uncategorised="Uncategorised",
        transfer_pair="{source} → {target}",
    )


# --- INV-9: structure -------------------------------------------------------- #
def test_INV9_refresh_builds_three_columns_net_recurring_trend(qtbot, service):
    from PySide6.QtCharts import QChartView
    from PySide6.QtWidgets import QLabel, QTreeWidget, QWidget

    _seed_full(service)
    home = _home(service)
    qtbot.addWidget(home)
    assert home.current_page().objectName() == "home_page_dashboard"
    for col in ("expenditure", "income", "transfers"):
        assert home.findChild(QWidget, f"dashboard_col_{col}") is not None
        assert home.findChild(QChartView, f"dashboard_pie_{col}") is not None
        assert home.findChild(QLabel, f"dashboard_heading_{col}") is not None
        assert home.findChild(QLabel, f"dashboard_total_{col}") is not None
        assert home.findChild(QTreeWidget, f"dashboard_breakdown_{col}") is not None
    assert home.findChild(QLabel, "dashboard_net") is not None
    assert home.findChild(QWidget, "dashboard_recurring") is not None
    assert home.findChild(QChartView, "dashboard_trend_chart") is not None
    # The retired single-tree / three-tile objectNames are gone.
    assert home.findChild(QTreeWidget, "dashboard_drilldown") is None
    assert home.findChild(QChartView, "dashboard_category_chart") is None


def test_INV9_node_to_column_map_expenditure_shows_spending_node(qtbot, service):
    """The falsifier for a naive positional zip: the Expenditure column's total is
    ``summary.expenditure`` (nodes[1] Spending), NOT ``.income`` (D2)."""
    from PySide6.QtWidgets import QLabel

    _seed_full(service)
    home = _home(service)
    qtbot.addWidget(home)
    reporting = ReportingService(service.vault)
    summary = reporting.summary(_JAN, None, _TODAY)
    symbol = reporting.base_currency()
    exp_total = home.findChild(QLabel, "dashboard_total_expenditure").text()
    inc_total = home.findChild(QLabel, "dashboard_total_income").text()
    # The Expenditure column shows summary.expenditure (nodes[1]), not .income.
    assert exp_total == format_amount(summary.expenditure, symbol)  # 550
    assert exp_total != format_amount(summary.income, symbol)  # not 3000
    assert inc_total == format_amount(summary.income, symbol)
    heading = home.findChild(QLabel, "dashboard_heading_expenditure").text()
    assert heading == "Spending"  # renders the app's word, not "Expenditure"


def test_INV1_column_totals_equal_drill_nodes_and_pies_mirror_children(qtbot, service):
    from PySide6.QtCharts import QChartView

    _seed_full(service)
    home = _home(service)
    qtbot.addWidget(home)
    reporting = ReportingService(service.vault)
    income, spending, transfers = reporting.drill_down(
        _JAN, None, _TODAY, labels=_labels()
    )
    col_node = {"expenditure": spending, "income": income, "transfers": transfers}
    for col, node in col_node.items():
        pie = home.findChild(QChartView, f"dashboard_pie_{col}")
        slices = pie.chart().series()[0].slices()
        # Pie mirrors the branch's direct children (label + amount), summing to header.
        assert [s.label() for s in slices] == [c.label for c in node.children]
        assert [round(s.value(), 2) for s in slices] == [
            round(float(c.amount), 2) for c in node.children
        ]
        assert sum(s.value() for s in slices) == pytest.approx(float(node.amount))


def test_INV2_confirmed_transfer_only_in_transfers_column(qtbot, service):
    from PySide6.QtCharts import QChartView
    from PySide6.QtWidgets import QTreeWidget

    _seed_full(service)
    home = _home(service)
    qtbot.addWidget(home)
    xfer_tree = home.findChild(QTreeWidget, "dashboard_breakdown_transfers")
    tops = [
        xfer_tree.topLevelItem(i).text(0) for i in range(xfer_tree.topLevelItemCount())
    ]
    assert any("Default" in t and "Savings" in t for t in tops)  # the pair
    # The transfer legs are absent from Expenditure/Income pies. A leaked leg is
    # uncategorised, so it would join the Uncategorised slice rather than show an
    # account name: the pie totals are what change.
    expected = {"expenditure": 550, "income": 3000}  # transfers excluded
    for col, total in expected.items():
        pie = home.findChild(QChartView, f"dashboard_pie_{col}")
        values = [s.value() for s in pie.chart().series()[0].slices()]
        assert sum(values) == pytest.approx(total), (
            f"INV-2: the {col} pie carries a confirmed transfer leg.\n"
            f"  expected: {total}\n  actual:   {sum(values)}"
        )


# --- INV-4/D8: empty branch -------------------------------------------------- #
def test_INV4_empty_branch_hides_pie_shows_placeholder(qtbot, service):
    from PySide6.QtCharts import QChartView
    from PySide6.QtWidgets import QLabel

    a, _b = _two_accounts(service)
    _add(service, a, 500000, "2026-01-03", "SALARY")  # income only
    PreferencesService(service.vault).set_report_prefs(_JAN)
    home = _home(service)
    qtbot.addWidget(home)
    home.show()
    qtbot.waitExposed(home)
    pie = home.findChild(QChartView, "dashboard_pie_expenditure")
    placeholder = home.findChild(QLabel, "dashboard_pie_empty_expenditure")
    assert pie is not None and not pie.isVisible()  # present but hidden
    assert placeholder is not None and placeholder.isVisible()


# --- D7: header colour, gated on amount_prefs.colour ------------------------- #
def test_D7_header_colour_gated_on_pref(qtbot, service):
    from PySide6.QtWidgets import QLabel

    from finbreak.services.preferences import AmountPrefs

    _seed_full(service)
    home = _home(service, amount_prefs=AmountPrefs("minus", True))  # colour on
    qtbot.addWidget(home)
    exp_name = home.findChild(QLabel, "dashboard_heading_expenditure")
    exp_total = home.findChild(QLabel, "dashboard_total_expenditure")
    inc_name = home.findChild(QLabel, "dashboard_heading_income")
    assert amount_colours().negative.name() in exp_name.styleSheet()
    assert amount_colours().negative.name() in exp_total.styleSheet()
    assert amount_colours().positive.name() in inc_name.styleSheet()

    home_off = _home(service, amount_prefs=AmountPrefs("minus", False))  # colour off
    qtbot.addWidget(home_off)
    assert (
        home_off.findChild(QLabel, "dashboard_heading_expenditure").styleSheet() == ""
    )
    assert home_off.findChild(QLabel, "dashboard_total_expenditure").styleSheet() == ""


# --- INV-6: Net strip -------------------------------------------------------- #
def test_INV6_net_strip_shows_summary_net_coloured(qtbot, service):
    from PySide6.QtWidgets import QLabel

    from finbreak.services.preferences import AmountPrefs

    _seed_full(service)  # income 3000, spend 550 -> net 2450 (transfers excluded)
    home = _home(service, amount_prefs=AmountPrefs("minus", True))
    qtbot.addWidget(home)
    net = home.findChild(QLabel, "dashboard_net")
    expected = f"Net {format_amount(Decimal('2450.00'), 'ZAR')}"
    assert net.text() == expected, (
        f"INV-6: the Net strip shows the wrong figure.\n"
        f"  expected: {expected!r}\n  actual:   {net.text()!r}"
    )
    assert amount_colours().positive.name() in net.styleSheet()  # positive net


# --- INV-5: recurring card --------------------------------------------------- #
def test_INV5_recurring_card_sums_confirmed_and_forces_role_colour(qtbot, service):
    from PySide6.QtWidgets import QLabel

    from finbreak.services.preferences import AmountPrefs

    a, _b = _two_accounts(service)
    _add(service, a, 300000, "2026-01-03", "SALARY")  # some ordinary data
    _confirm_recurring(service, a, -19900, "Netflix REF")  # a confirmed OUT
    PreferencesService(service.vault).set_report_prefs(_JAN)
    home = _home(service, amount_prefs=AmountPrefs("minus", True))
    qtbot.addWidget(home)
    summary = RecurringService(service.vault).summary(_TODAY, "ZAR")
    assert summary.monthly_out > 0  # sanity: the confirmed OUT is summed

    out_label = home.findChild(QLabel, "dashboard_recurring_out")
    net_label = home.findChild(QLabel, "dashboard_recurring_net")
    assert out_label is not None
    assert "199" in out_label.text()
    # Force-by-role: Out is negative-coloured even though monthly_out is positive.
    assert amount_colours().negative.name() in out_label.styleSheet()
    # net = in - out is negative here (no confirmed IN) -> negative colour.
    assert amount_colours().negative.name() in net_label.styleSheet()


def test_INV5_recurring_card_hint_when_no_confirmed(qtbot, service):
    from PySide6.QtWidgets import QLabel, QWidget

    a, _b = _two_accounts(service)
    _add(service, a, 300000, "2026-01-03", "SALARY")  # data, but nothing confirmed
    PreferencesService(service.vault).set_report_prefs(_JAN)
    home = _home(service)
    qtbot.addWidget(home)
    card = home.findChild(QWidget, "dashboard_recurring")
    assert card is not None
    # Hint mode: the figure objectNames are absent.
    assert home.findChild(QLabel, "dashboard_recurring_in") is None
    assert home.findChild(QLabel, "dashboard_recurring_out") is None


def test_INV5_recurring_card_shows_figures_when_net_zero(qtbot, service):
    """The gate is the two directional totals, not net: a confirmed IN that cancels a
    confirmed OUT (net == 0, both directionals > 0) shows figures, not the hint."""
    from PySide6.QtWidgets import QLabel

    from finbreak.services.preferences import AmountPrefs

    a, _b = _two_accounts(service)
    _confirm_recurring(service, a, -19900, "Netflix REF")  # OUT 199/mo
    _confirm_recurring(
        service, a, 19900, "Netflix REF"
    )  # IN 199/mo (same key, other dir)
    PreferencesService(service.vault).set_report_prefs(_JAN)
    home = _home(service, amount_prefs=AmountPrefs("minus", True))  # colour on
    qtbot.addWidget(home)
    summary = RecurringService(service.vault).summary(_TODAY, "ZAR")
    assert summary.monthly_in > 0 and summary.monthly_out > 0 and summary.net == 0
    in_label = home.findChild(QLabel, "dashboard_recurring_in")
    out_label = home.findChild(QLabel, "dashboard_recurring_out")
    assert in_label is not None  # figures, not hint
    # Force-by-role falsifier: here monthly_in AND monthly_out are both positive
    # (+199), so a sign-derived colour would paint both green — the role rule paints
    # In green and Out red regardless of the (positive) magnitude sign.
    assert amount_colours().positive.name() in in_label.styleSheet()
    assert amount_colours().negative.name() in out_label.styleSheet()


def test_INV3_recurring_card_unscoped_by_period(qtbot, service):
    """The recurring card is unscoped: a period change leaves its figures unchanged."""
    from PySide6.QtWidgets import QComboBox, QLabel

    a, _b = _two_accounts(service)
    _add(service, a, 300000, "2026-01-03", "SALARY")
    _confirm_recurring(service, a, -19900, "Netflix REF")
    PreferencesService(service.vault).set_report_prefs(_JAN)
    home = _home(service)
    qtbot.addWidget(home)
    before = home.findChild(QLabel, "dashboard_recurring_out").text()
    selector = home.findChild(QComboBox, "period_selector")
    selector.setCurrentIndex(selector.findData(MODE_SPECIFIC_YEAR))  # change scope
    after = home.findChild(QLabel, "dashboard_recurring_out").text()
    assert before == after  # unscoped — the card ignores the selectors


def test_INV3_recurring_card_reflects_a_confirm_on_next_refresh(qtbot, service):
    """The other half of INV-3: the card is rebuilt each refresh, so a Recurring-tab
    confirm shows on the next refresh() (falsifies a card cached at construction)."""
    from PySide6.QtWidgets import QLabel

    a, _b = _two_accounts(service)
    _add(service, a, 300000, "2026-01-03", "SALARY")
    # Seed the occurrences but DON'T confirm — the card starts in hint mode.
    today = _TODAY
    for k in range(4):
        when = (today - timedelta(days=30 * k)).isoformat()
        _add(service, a, -19900, when, "Netflix REF")
    PreferencesService(service.vault).set_report_prefs(_JAN)
    home = _home(service)
    qtbot.addWidget(home)
    assert home.findChild(QLabel, "dashboard_recurring_out") is None  # hint mode

    # Confirm on the (separate) Recurring service, then refresh Home.
    rec = RecurringService(service.vault)
    item = next(c for c in rec.candidates(today, "ZAR") if c.direction is Direction.OUT)
    rec.confirm(item.direction, item.merchant_key)
    home.refresh()
    out_label = home.findChild(QLabel, "dashboard_recurring_out")
    assert out_label is not None and "199" in out_label.text()  # now figures


# --- INV-9: read-only trees + getting-started -------------------------------- #
def test_INV9_column_trees_read_only(qtbot, service):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTreeWidget

    _seed_full(service)
    home = _home(service)
    qtbot.addWidget(home)
    tree = home.findChild(QTreeWidget, "dashboard_breakdown_expenditure")
    top = tree.topLevelItem(0)
    assert not (top.flags() & Qt.ItemFlag.ItemIsEditable)


def test_INV3_empty_vault_shows_getting_started_no_columns(qtbot, service):

    home = _home(service)
    qtbot.addWidget(home)
    assert home.current_page().objectName() == "home_page_empty"


def test_FIBR0397_a_refresh_frees_the_charts_it_replaces(qtbot, service):
    """The three pies and the trend chart are replaced on every refresh, and
    QChartView.setChart does not delete the chart it releases."""
    from PySide6.QtCharts import QChartView

    _seed_full(service)
    home = _home(service)
    qtbot.addWidget(home)
    views = home.findChildren(QChartView)
    assert len(views) >= 4, "precondition: three pies and the trend chart"
    destroyed: list[int] = []
    for view in views:
        view.chart().destroyed.connect(lambda *_: destroyed.append(1))
    home.refresh()
    qtbot.waitUntil(lambda: len(destroyed) == len(views), timeout=30_000)


def test_FIBR0597_every_pie_name_shows_in_full_in_a_narrow_window(qtbot, service):
    """QtCharts' legend keeps to one line, so with eight categories in a window
    1000 wide it showed the coloured squares and no names at all."""
    from PySide6.QtCharts import QChartView
    from PySide6.QtGui import QTextDocumentFragment
    from PySide6.QtWidgets import QLabel

    account, _ = _two_accounts(service)
    # The last holds markup: a name is shown as typed, never as formatting.
    names = [*(f"Household costs & bills {n}" for n in range(7)), "<b>Bold</b>"]
    for name in names:
        txn = _add(service, account, -10000, "2026-01-04", "SHOP")
        _set_cat(service, txn, _expenditure_leaf(service, name))
    PreferencesService(service.vault).set_report_prefs(_JAN)
    home = _home(service)
    qtbot.addWidget(home)
    home.resize(1000, 700)
    home.show()
    qtbot.waitExposed(home)

    legend = home.findChild(QLabel, "dashboard_legend_expenditure")
    assert legend is not None and legend.isVisible()
    shown = QTextDocumentFragment.fromHtml(legend.text()).toPlainText()
    shown = shown.replace("\N{NO-BREAK SPACE}", " ")
    assert [n for n in names if n not in shown] == []
    # Nothing is clipped: the text wraps to the column, with room for every line.
    assert legend.width() >= legend.minimumSizeHint().width()
    assert legend.height() >= legend.heightForWidth(legend.width()) > 0
    # One legend, not two.
    pie = home.findChild(QChartView, "dashboard_pie_expenditure")
    assert pie is not None and not pie.chart().legend().isVisible()

    empty = home.findChild(QLabel, "dashboard_legend_income")
    assert empty is not None and not empty.isVisible()
