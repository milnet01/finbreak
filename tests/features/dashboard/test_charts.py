"""FIBR-0013 D3 — the shared, palette-free chart builders (`ui/charts.py`).

`build_donut_chart` / `build_trend_chart` are the single source of chart shape,
reused by both `HomeView` (live palette) and the PDF export (explicit Light/Dark
`ChartTheme`). The builders take a `ChartTheme` of explicit colours, so an
offscreen render never depends on a live widget palette (INV-8/INV-9). Tests
assert the produced `QChart` carries exactly the expected series, values, and
themed colours — the contract both call-sites rely on.
"""

from decimal import Decimal

import pytest
from PySide6.QtCharts import (
    QBarCategoryAxis,
    QBarSeries,
    QChart,
    QLineSeries,
    QPieSeries,
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor

from finbreak.models import CategorySpend, MonthlyTotal
from finbreak.ui.charts import (
    ChartTheme,
    build_donut_chart,
    build_trend_chart,
)

pytestmark = pytest.mark.features

_THEME = ChartTheme(
    text=QColor("#ffffff"),
    positive=QColor("#4E9F3D"),
    negative=QColor("#C0504D"),
    background=None,
)


def _spend(cat_id, amount):
    return CategorySpend(category_id=cat_id, name=f"c{cat_id}", amount=Decimal(amount))


def test_build_donut_chart_slices_match_wedges(qapp):
    """One slice per donut wedge, in order, with the wedge's label, float value,
    and fixed palette colour; a non-zero hole makes it a donut."""
    from finbreak.ui.charts import _donut_wedges

    spending = [_spend(i, 100 - i) for i in range(1, 4)]  # 3 categorised, desc
    wedges = _donut_wedges(spending, "Uncategorised", "Other")

    chart = build_donut_chart(spending, "Uncategorised", "Other", _THEME)

    assert isinstance(chart, QChart)
    (series,) = chart.series()
    assert isinstance(series, QPieSeries)
    assert series.holeSize() == pytest.approx(0.4)
    slices = series.slices()
    assert [s.label() for s in slices] == [w[0] for w in wedges]
    assert [s.value() for s in slices] == [float(w[1]) for w in wedges]
    assert [s.color() for s in slices] == [w[2] for w in wedges]


def test_build_donut_chart_applies_theme_text_colour(qapp):
    """Legend + title text come from the theme, not a live palette (INV-9)."""
    chart = build_donut_chart([_spend(1, 50)], "Uncategorised", "Other", _THEME)
    assert chart.legend().labelColor() == _THEME.text
    assert chart.titleBrush().color() == _THEME.text


def test_build_donut_chart_transparent_background_when_none(qapp):
    """`background=None` ⇒ transparent (the on-screen behaviour HomeView keeps)."""
    chart = build_donut_chart([_spend(1, 50)], "Uncategorised", "Other", _THEME)
    assert chart.isBackgroundVisible() is False


def test_chart_colours_come_from_theme_not_ambient_palette(qapp):
    """INV-9: an offscreen render depends on the `ChartTheme`, not the live
    `QApplication` palette — swapping the ambient palette to a garish colour does
    not change the chart's themed text colour."""
    from PySide6.QtGui import QPalette

    original = qapp.palette()
    try:
        garish = QPalette(QColor("#ff00ff"))
        qapp.setPalette(garish)
        chart = build_donut_chart([_spend(1, 50)], "Uncategorised", "Other", _THEME)
        assert chart.legend().labelColor() == _THEME.text  # theme wins, not #ff00ff
    finally:
        qapp.setPalette(original)


def test_build_trend_chart_two_barsets_coloured_by_theme(qapp):
    """Income + Spending bar sets, labelled and coloured from the theme, with the
    per-month values and a category axis of month labels."""
    trend = [
        MonthlyTotal(label="2026-01", income=Decimal(10), expenditure=Decimal(4)),
        MonthlyTotal(label="2026-02", income=Decimal(7), expenditure=Decimal(9)),
    ]

    chart = build_trend_chart(trend, "Income", "Spending", _THEME)

    (series,) = chart.series()
    assert isinstance(series, QBarSeries)
    income_set, expenditure_set = series.barSets()
    assert income_set.label() == "Income"
    assert expenditure_set.label() == "Spending"
    assert income_set.color() == _THEME.positive
    assert expenditure_set.color() == _THEME.negative
    assert [income_set.at(i) for i in range(income_set.count())] == [10.0, 7.0]
    assert [expenditure_set.at(i) for i in range(expenditure_set.count())] == [4.0, 9.0]
    (axis_x,) = chart.axes(Qt.Orientation.Horizontal)
    assert isinstance(axis_x, QBarCategoryAxis)
    # The names themselves are locked in i18n/test_locale_display.py.
    assert [text.split("<br>")[1] for text in axis_x.categories()] == ["2026", "2026"]


def test_forecast_chart_plots_major_units_not_minor(qapp):
    """The forecast line is plotted in MAJOR units, like every other figure the
    Forecast tab shows.

    `ForecastPoint.balance_minor` is an int of minor units. Plotting it raw put
    the y-axis 100x above the headline and the "Balance after" column on the same
    screen — R 8,600.00 beside an axis reading 860000 — while `build_trend_chart`
    plots `MonthlyTotal` display magnitudes, so the two builders disagreed about
    the unit. The axis labels are visible by default and explicitly themed, so
    these are numbers shown to the user.
    """
    from datetime import date

    from finbreak.models import ForecastPoint
    from finbreak.ui.charts import build_forecast_chart

    points = [
        ForecastPoint(on=date(2026, 3, 1), balance_minor=860000),
        ForecastPoint(on=date(2026, 4, 1), balance_minor=915050),
    ]
    chart = build_forecast_chart(points, _THEME, 2)
    (series,) = chart.series()
    assert isinstance(series, QLineSeries)
    ys = [series.at(i).y() for i in range(series.count())]
    assert ys == [8600.00, 9150.50], "y values are major units, not cents"


def test_build_trend_chart_themes_both_axis_labels(qapp):
    """FIBR-0012 D9 names axis text; FIBR-0013 INV-9 requires the builder to take
    explicit colours so an offscreen render does not depend on a live palette.

    `build_trend_chart` themed neither axis, so the labels fell back to QChart's
    default light-theme brush — dark-on-dark on the shipped dark default.
    """
    trend = [
        MonthlyTotal(label="2026-03", income=Decimal("10"), expenditure=Decimal("5"))
    ]
    chart = build_trend_chart(trend, "Income", "Spending", _THEME)
    for axis in chart.axes():
        assert axis.labelsColor() == _THEME.text, f"{type(axis).__name__} unthemed"


def test_FIBR0393_value_axes_use_the_locales_numbers(qapp):
    """coding.md § 5.2: numbers go through the locale. A value axis left on
    QChart's default draws C-locale numbers — a "." decimal separator and Western
    digits — on screen and in the PDF trend chart, whatever the user's language.
    Qt exposes no axis label text to read back, so the switch is asserted."""
    from datetime import date

    from finbreak.models import ForecastPoint
    from finbreak.ui.charts import build_forecast_chart

    trend = [MonthlyTotal(label="2026-01", income=Decimal(10), expenditure=Decimal(4))]
    points = [ForecastPoint(on=date(2026, 3, 1), balance_minor=860000)]
    for chart in (
        build_trend_chart(trend, "Income", "Spending", _THEME),
        build_forecast_chart(points, _THEME, 2),
    ):
        assert chart.localizeNumbers() is True


def _legend_text_widths(qtbot, chart):
    """The drawn widths of the chart's rich-text items (legend and slice labels).
    Qt gives back no text for them, so the width is what shows how a label was
    drawn: markup is honoured if ``<b>x</b>`` draws as narrow as ``x``."""
    from PySide6.QtCharts import QChartView

    view = QChartView(chart)
    qtbot.addWidget(view)
    view.resize(500, 400)
    view.show()
    qtbot.waitExposed(view)
    rich_text = 8  # QGraphicsTextItem::Type
    return [
        i.boundingRect().width() for i in view.scene().items() if i.type() == rich_text
    ]


@pytest.mark.parametrize("builder", ["donut", "breakdown"])
def test_FIBR0393_a_category_name_is_shown_as_text_not_markup(qtbot, builder):
    """A category is user data, and QtCharts draws slice and legend labels as rich
    text: a name holding markup was interpreted (``<b>x</b>`` drew as a bold "x").
    It must be shown as the characters the user typed."""
    from finbreak.ui.charts import build_breakdown_donut

    def chart(name):
        if builder == "donut":
            spend = [CategorySpend(category_id=1, name=name, amount=Decimal(5))]
            return build_donut_chart(spend, "Uncategorised", "Other", _THEME)
        return build_breakdown_donut([(name, Decimal(5))], "Other", _THEME)

    plain = max(_legend_text_widths(qtbot, chart("x")))
    marked_up = max(_legend_text_widths(qtbot, chart("<b>x</b>")))
    assert marked_up > 4 * plain, "the <b>…</b> was rendered, not shown"
