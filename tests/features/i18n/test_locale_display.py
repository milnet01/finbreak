"""Counts, chart labels, name order and refusals follow the chosen language
(FIBR-0489, FIBR-0507)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import pytest
from PySide6.QtCharts import QBarCategoryAxis, QDateTimeAxis
from PySide6.QtCore import QCoreApplication, QDate, QLocale, Qt, QTranslator
from PySide6.QtGui import QColor

from conftest import _PW
from finbreak.errors import message_of
from finbreak.models import Account, ForecastPoint, MonthlyTotal
from finbreak.repositories.statement_periods import StatementPeriodRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.categories import CategoryService
from finbreak.services.categorization import CategorizationService
from finbreak.services.import_ import ImportPreview
from finbreak.services.pdf_export import ExportOptions, PdfExportService
from finbreak.services.reporting import MODE_SPECIFIC_MONTH, ReportPrefs
from finbreak.services.statements import StatementService
from finbreak.services.transfer_detection import TransferDetectionService
from finbreak.ui.accounts import AccountsWidget
from finbreak.ui.charts import ChartTheme, build_forecast_chart, build_trend_chart
from finbreak.ui.export_dialog import ExportDialog
from finbreak.ui.import_wizard import ImportWizardWidget
from finbreak.ui.language import CATALOG_DIR
from finbreak.ui.main_window import MainWindow

pytestmark = pytest.mark.features

_THEME = ChartTheme(QColor("#111"), QColor("#222"), QColor("#333"))
_JAN = ReportPrefs(MODE_SPECIFIC_MONTH, year=2026, month=1)


@pytest.fixture
def set_locale() -> Iterator:
    previous = QLocale()
    yield lambda name: QLocale.setDefault(QLocale(name))
    QLocale.setDefault(previous)


@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


@pytest.fixture
def french(qapp) -> Iterator[None]:
    translator = QTranslator()
    assert translator.load(str(CATALOG_DIR / "finbreak_fr.qm"))
    assert QCoreApplication.installTranslator(translator)
    yield
    QCoreApplication.removeTranslator(translator)


# --- counts ----------------------------------------------------------------- #
def _show_counts(widget: ImportWizardWidget, new: int, dup: int) -> str:
    widget._apply_preview_counts(
        ImportPreview(
            account_id=1,
            drafts=[],
            errors=[],
            new_count=new,
            duplicate_count=dup,
            period_start=None,
            period_end=None,
        )
    )
    return widget._summary_label.text()


def test_the_import_summary_counts_in_the_locales_digits(qtbot, service, set_locale):
    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    set_locale("ar_EG")
    assert _show_counts(widget, 1234, 2) == "١٬٢٣٤ new · ٢ duplicate · ٠ errors"


def test_the_import_summary_uses_plural_forms(qtbot, service, set_locale, french):
    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    set_locale("fr_FR")
    assert _show_counts(widget, 1, 2) == "1 nouvelle · 2 doublons · 0 erreur"


def test_the_alerts_button_counts_in_the_locales_digits(qtbot, service, set_locale):
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()
    home = window._home_tab
    assert home is not None
    set_locale("ar_EG")
    home.set_alert_count(12)
    assert home._alerts_button.text() == "Alerts (١٢)"


def test_unreconciled_periods_count_in_the_locales_digits(qtbot, service, set_locale):
    account = AccountService(service.vault).add_account("Gap", "current").id
    periods = StatementPeriodRepository(service.vault.connection)
    for month, closing in ((1, 100), (2, 250), (3, 700)):
        end = QDate(2026, month, 1).daysInMonth()
        periods.add(
            account,
            f"2026-0{month}-01",
            f"2026-0{month}-{end}",
            f"{month}.pdf",
            closing,
        )
    service.vault.connection.commit()
    set_locale("ar_EG")
    widget = AccountsWidget(service)
    qtbot.addWidget(widget)
    texts = [
        item.text()
        for row in range(widget._table.rowCount())
        for col in range(widget._table.columnCount())
        if (item := widget._table.item(row, col)) is not None
    ]
    assert any("٢ periods don't reconcile" in text for text in texts), texts


# --- chart axes ------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("locale", "expected"),
    [("en_US", "Jan<br>2026"), ("ar_EG", "Jan<br>٢٠٢٦")],
)
def test_the_trend_axis_names_the_month_above_its_year(
    qapp, set_locale, locale, expected
):
    """The name follows the app's language and the digits the locale. The label
    was the raw "2026-01"."""
    set_locale(locale)
    total = MonthlyTotal(label="2026-01", income=Decimal(1), expenditure=Decimal(1))
    chart = build_trend_chart([total], "In", "Out", _THEME)
    (axis,) = chart.axes(Qt.Orientation.Horizontal)
    assert isinstance(axis, QBarCategoryAxis)
    assert axis.categories() == [expected]


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("en_US", "MMM d"),
        ("en_ZA", "dd MMM"),
        ("es_ES", "d MMM"),
        ("de_DE", "d. MMM"),
        ("zh_CN", "M月d日"),
    ],
)
def test_the_forecast_axis_follows_the_locales_day_and_month_order(
    qapp, set_locale, locale, expected
):
    set_locale(locale)
    points = [ForecastPoint(on=date(2026, 1, day), balance_minor=1) for day in (1, 2)]
    chart = build_forecast_chart(points, _THEME, 2)
    (axis,) = chart.axes(Qt.Orientation.Horizontal)
    assert isinstance(axis, QDateTimeAxis)
    assert axis.format() == expected


# --- name order ------------------------------------------------------------- #
_NAMES = ("Zebra", "apple", "Émile")
_ORDERED = ["apple", "Émile", "Zebra"]


def test_the_export_dialog_lists_accounts_alphabetically(qtbot, set_locale):
    set_locale("fr_FR")
    accounts = [
        Account(i, name, "current", "2026-01-01T00:00:00Z")
        for i, name in enumerate(_NAMES)
    ]
    dialog = ExportDialog(accounts, _JAN, None, base_currency="ZAR")
    qtbot.addWidget(dialog)
    assert [box.text() for box in dialog._account_checks.values()] == _ORDERED


def test_the_report_lists_accounts_alphabetically(qapp, service, set_locale):
    set_locale("fr_FR")
    ids = [AccountService(service.vault).add_account(n, "current").id for n in _NAMES]
    options = ExportOptions(
        prefs=_JAN,
        account_ids=frozenset(ids),
        include_summary=True,
        include_charts=False,
        include_transactions=False,
        password=None,
    )
    names = PdfExportService(service.vault)._account_names(options)
    assert names == ", ".join(_ORDERED)


def test_categories_are_listed_alphabetically(service, set_locale):
    set_locale("fr_FR")
    categories = CategoryService(service.vault)
    (root,) = [
        c
        for c in categories.list_all()
        if c.parent_id is None and c.kind == "expenditure"
    ]
    for name in _NAMES:
        categories.add_category(root.id, name)
    grouped = dict(CategorizationService(service.vault).leaf_categories_grouped())
    assert [c.name for c in grouped["expenditure"] if c.name in _NAMES] == _ORDERED


# --- refusals --------------------------------------------------------------- #
def test_every_refusal_carries_its_own_words(service):
    """A plain-text refusal is shown as a fixed "unexpected" sentence, in English
    or not (FIBR-0425 § 4.2)."""
    accounts = AccountService(service.vault)
    a, b = (accounts.add_account(n, "current").id for n in ("A", "B"))
    conn = service.vault.connection
    txns = TransactionRepository(conn)
    debit = txns.add(a, "2026-01-05", -100, "out")
    credit, other = (txns.add(b, "2026-01-05", 100, n) for n in ("in", "in2"))
    periods = StatementPeriodRepository(conn)
    periods.add(a, "2026-01-01", "2026-01-31", "a.pdf", 1)
    periods.add(b, "2026-01-01", "2026-01-31", "b.pdf", 1)
    conn.commit()
    statement = periods.id_for_span(b, "2026-01-01", "2026-01-31")
    assert statement is not None
    transfers = TransferDetectionService(service.vault)

    with pytest.raises(ValueError) as gone:
        CategoryService(service.vault).add_category(999_999, "x")
    with pytest.raises(ValueError) as taken:
        StatementService(service.vault).reassign_account(statement, a)
    transfers.reject(debit, credit)
    with pytest.raises(ValueError) as decided:
        transfers.confirm(debit, credit)
    transfers.confirm(debit, other)
    with pytest.raises(ValueError) as second:
        transfers.confirm(debit, credit)

    assert [message_of(e.value).template for e in (gone, taken, decided, second)] == [
        "that category no longer exists",
        "that account already has a statement for this period — "
        "delete or move it first",
        "this transfer pair has already been decided",
        "a transaction can belong to at most one confirmed transfer",
    ]


def test_the_account_and_category_lists_are_alphabetical(service, set_locale):
    """The pickers and the category tree show these lists as they come."""
    set_locale("fr_FR")
    accounts, categories = (
        AccountService(service.vault),
        CategoryService(service.vault),
    )
    root = categories.children_of(None)[0]
    for name in _NAMES:
        accounts.add_account(name, "current", bank=name)
        categories.add_category(root.id, name)

    def ours(names: list[str]) -> list[str]:
        return [name for name in names if name in _NAMES]

    assert ours([a.name for a in accounts.list_accounts()]) == _ORDERED
    assert ours([c.name for c in categories.list_all()]) == _ORDERED
    assert ours([c.name for c in categories.children_of(root.id)]) == _ORDERED
    assert ours(accounts.bank_suggestions()) == _ORDERED
