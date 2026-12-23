"""Shared, palette-free chart builders (FIBR-0013 D3).

The donut + trend charts on the Home dashboard and in the PDF export are built
here, from a single set of functions — so there is one chart shape, not two
(coding.md § 1.3 reuse; INV-8). Each builder takes an explicit ``ChartTheme``
rather than reading a live widget palette, so an **offscreen** render (the PDF
raster) produces the same chart as the on-screen one without depending on any
widget being shown (INV-9).

* ``HomeView`` passes a ``ChartTheme`` built from its live ``palette().text()``
  colour plus the current theme's amount colours (``screen_chart_theme``).
* The export passes its one explicit light ``ChartTheme`` (FIBR-0217 withdrew
  the dark PDF).

The donut wedge palette is **fixed** regardless of theme (FIBR-0012 D9 — chosen
to read on both light and dark), so it lives here as module constants consumed by
``_donut_wedges``; only the text / positive / negative / background colours vary
by theme and travel on ``ChartTheme``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from html import escape

from PySide6.QtCharts import (
    QBarCategoryAxis,
    QBarSeries,
    QBarSet,
    QChart,
    QChartView,
    QDateTimeAxis,
    QLineSeries,
    QPieSeries,
    QValueAxis,
)
from PySide6.QtCore import QDate, QLocale, Qt
from PySide6.QtGui import QColor

from finbreak.datetime_format import format_year
from finbreak.models import CategorySpend, ForecastPoint, MonthlyTotal
from finbreak.services.transactions import to_display_decimal
from finbreak.ui._amount import amount_colours
from finbreak.ui.language import ui_locale

# The ordered categorical palette for the coloured (categorised) donut wedges
# (FIBR-0012 D9) — accessible on the dark default, the app-icon family extended.
_DONUT_PALETTE = [
    QColor("#4E9F3D"),  # green
    QColor("#3D7EA6"),  # blue
    QColor("#2FA4A0"),  # teal
    QColor("#D98A29"),  # orange
    QColor("#8E6FBE"),  # purple
    QColor("#C0504D"),  # red
    QColor("#C9A227"),  # gold
    QColor("#7FB069"),  # light green
]
# The two synthetic buckets are pinned neutrals, regardless of rank (D9).
_UNCAT_COLOUR = QColor("#9AA6B2")  # light slate — Uncategorised
_OTHER_COLOUR = QColor("#5B6570")  # darker slate — Other
_MAX_WEDGES = 8  # counting Uncategorised and any Other


@dataclass(frozen=True)
class ChartTheme:
    """The explicit colours a chart builder needs (INV-9). ``background=None``
    means a transparent chart (the app panel shows through — HomeView's on-screen
    default); a concrete colour paints a solid background (the PDF render)."""

    text: QColor
    positive: QColor
    negative: QColor
    background: QColor | None = None


def _donut_wedges(
    spending: list[CategorySpend], uncat_label: str, other_label: str
) -> list[tuple[str, Decimal, QColor]]:
    """The ≤8-wedge donut render list (FIBR-0012 D9), from the full sorted
    ``spending_by_category`` output. Splits off the Uncategorised slice
    (``category_id is None``), caps the categorised remainder, and synthesises an
    **Other** wedge locally from the collapsed tail — so Other is a UI construct,
    distinct from Uncategorised by construction. Order: coloured categorised (desc)
    → Uncategorised (if present) → Other (if present)."""
    categorised = [c for c in spending if c.category_id is not None]
    uncat = [c for c in spending if c.category_id is None]  # 0 or 1
    has_uncat = bool(uncat)
    if len(categorised) + (1 if has_uncat else 0) <= _MAX_WEDGES:
        keep, tail = categorised, []
    else:
        # Reserve one wedge for Other, and one for Uncategorised if present.
        n_keep = _MAX_WEDGES - 1 - (1 if has_uncat else 0)
        keep, tail = categorised[:n_keep], categorised[n_keep:]
    wedges: list[tuple[str, Decimal, QColor]] = [
        (c.name, c.amount, _DONUT_PALETTE[i]) for i, c in enumerate(keep)
    ]
    if has_uncat:
        wedges.append((uncat_label, uncat[0].amount, _UNCAT_COLOUR))
    if tail:
        other_amount = sum((c.amount for c in tail), Decimal(0))
        wedges.append((other_label, other_amount, _OTHER_COLOUR))
    return wedges


def _themed_chart(
    series: QPieSeries | QBarSeries | QLineSeries, theme: ChartTheme
) -> QChart:
    """A chart carrying ``series`` with the theme's background + text applied.
    ``background=None`` ⇒ transparent (setBackgroundVisible(False)), matching the
    on-screen dashboard; a colour ⇒ a solid background for the PDF raster."""
    chart = QChart()
    chart.addSeries(series)
    if theme.background is None:
        chart.setBackgroundVisible(False)
    else:
        chart.setBackgroundVisible(True)
        chart.setBackgroundBrush(theme.background)
    chart.legend().setVisible(True)
    chart.legend().setAlignment(Qt.AlignmentFlag.AlignBottom)
    chart.legend().setLabelColor(theme.text)
    chart.setTitleBrush(theme.text)
    return chart


def _pie_chart(series: QPieSeries, theme: ChartTheme) -> QChart:
    """A themed donut without QtCharts' own legend, which keeps to one line and
    cuts the names off to fit (FIBR-0597). Pair it with ``pie_legend_html``."""
    chart = _themed_chart(series, theme)
    chart.legend().setVisible(False)
    return chart


def pie_legend_html(chart: QChart) -> str:
    """A donut's legend as rich text, a coloured square before each name, so it
    wraps onto as many lines as it needs."""
    return "&nbsp;&nbsp; ".join(
        # label() is escaped already: see build_donut_chart.
        f'<span style="color: {wedge.color().name()}; font-size: x-large">■</span>'
        f"&nbsp;{wedge.label()}"
        for series in chart.series()
        if isinstance(series, QPieSeries)
        for wedge in series.slices()
    )


def replace_chart(view: QChartView, chart: QChart) -> None:
    """Show ``chart`` in ``view`` and free the chart it replaces.
    ``QChartView.setChart`` releases the old chart's ownership without deleting
    it, so each refresh used to leave one QChart alive (FIBR-0397)."""
    old = view.chart()
    view.setChart(chart)
    if old is not None and old is not chart:
        old.deleteLater()


def screen_chart_theme(text: QColor) -> ChartTheme:
    """The on-screen theme: the caller's palette ``text``, the current theme's
    amount colours, and a transparent background."""
    colours = amount_colours()
    return ChartTheme(text, positive=colours.positive, negative=colours.negative)


def _set_line_colour(series: QLineSeries, colour: QColor) -> None:
    pen = series.pen()
    pen.setColor(colour)
    series.setPen(pen)


def retint_chart(chart: QChart, theme: ChartTheme) -> None:
    """Give a drawn chart's labels, trend bars and forecast line ``theme``'s
    colours. The builders set them once, so a live theme switch left them behind
    (FIBR-0573, FIBR-0596). Pie slices keep their fixed palette."""
    chart.setTitleBrush(theme.text)
    chart.legend().setLabelColor(theme.text)
    for axis in chart.axes():
        axis.setLabelsColor(theme.text)
    for series in chart.series():
        if isinstance(series, QBarSeries):
            # build_trend_chart's order: income, then spending.
            income, spending = series.barSets()
            income.setColor(theme.positive)
            spending.setColor(theme.negative)
        elif isinstance(series, QLineSeries):
            _set_line_colour(series, theme.positive)


def build_donut_chart(
    spending: list[CategorySpend],
    uncat_label: str,
    other_label: str,
    theme: ChartTheme,
) -> QChart:
    """The category **donut** for ``spending`` (already sorted by the service):
    one slice per ``_donut_wedges`` entry, coloured from the fixed palette, with a
    non-zero hole (INV-8/INV-9)."""
    series = QPieSeries()
    series.setHoleSize(0.4)  # a non-zero hole makes it a donut
    # QtCharts draws slice and legend labels as rich text, and a category name is
    # user data: escape it so it shows as typed, never as markup (FIBR-0393).
    for label, amount, colour in _donut_wedges(spending, uncat_label, other_label):
        slice_ = series.append(escape(label), float(amount))
        slice_.setColor(colour)
    return _pie_chart(series, theme)


def build_breakdown_donut(
    slices: list[tuple[str, Decimal]],
    other_label: str,
    theme: ChartTheme,
) -> QChart:
    """A dashboard column's **pie** (a donut, matching ``build_donut_chart``) from
    generic ``(label, amount)`` slices — a branch node's already-sorted children
    (FIBR-0143 D3). Its own cap-and-collapse loop, distinct from ``_donut_wedges`` so
    that builder (and the PDF export it feeds) stays untouched (D10): ≤ ``_MAX_WEDGES``
    slices are all kept with no Other wedge; a longer list keeps the top
    ``_MAX_WEDGES - 1`` and sums the tail into one **Other** wedge. Every kept slice
    takes a ``_DONUT_PALETTE`` colour — there is no reserved Uncategorised neutral (a
    ``DrillNode`` child has no category id to identify one by; FIBR-0138 INV-4)."""
    if len(slices) <= _MAX_WEDGES:
        keep, tail = slices, []
    else:
        keep, tail = slices[: _MAX_WEDGES - 1], slices[_MAX_WEDGES - 1 :]
    series = QPieSeries()
    series.setHoleSize(0.4)  # a non-zero hole makes it a donut
    for i, (label, amount) in enumerate(keep):  # escaped: see build_donut_chart
        series.append(escape(label), float(amount)).setColor(_DONUT_PALETTE[i])
    if tail:
        other_amount = sum((amount for _, amount in tail), Decimal(0))
        series.append(escape(other_label), float(other_amount)).setColor(_OTHER_COLOUR)
    return _pie_chart(series, theme)


def _month_axis_label(key: str) -> str:
    """``"2026-01"`` as a short month name above its year (axis labels are HTML).
    Stacked, twelve of them fit where the bare key was cut to "2025-…", and no
    language has to reorder them (FIBR-0489)."""
    year, month = key.split("-")
    name = ui_locale().standaloneMonthName(int(month), QLocale.FormatType.ShortFormat)
    return f"{escape(name)}<br>{format_year(int(year))}"


def _day_month_format(locale: QLocale) -> str:
    """The locale's own day and month order, taken from its long date format:
    "d MMM", "MMM d" or "M月d日"."""
    long_format = locale.dateFormat(QLocale.FormatType.LongFormat)
    # Quoted words, the weekday and the year go; what is left is day and month.
    kept = re.sub(r"'[^']*'|d{3,}|y+", " ", long_format)
    found = re.search(r"(?:M+|d+)[^Md]*(?:M+|d+)[日일]?", kept)
    if found is None:
        return "d MMM"
    return re.sub(r"\s+", " ", re.sub(r"M{3,}", "MMM", found[0]))


def build_forecast_chart(
    points: list[ForecastPoint], theme: ChartTheme, exponent: int
) -> QChart:
    """The projected-balance **line** chart for the Forecast tab (FIBR-0171 D6/D9).

    Draws a single themed ``QLineSeries`` over the step-line ``points`` (each a
    ``(date, balance_minor)`` vertex; ``points`` already carries the terminal
    ``(horizon, end)`` vertex, so no separate horizon argument is needed). The
    x-axis is a date axis; a single series needs no legend."""
    series = QLineSeries()
    for point in points:
        qdate = QDate(point.on.year, point.on.month, point.on.day)
        stamp = qdate.startOfDay().toMSecsSinceEpoch()
        # MAJOR units, via the shared converter. `balance_minor` is an int of
        # minor units, and plotting it raw put the y-axis 100x above every other
        # figure on the same screen: the headline reads "~R 8,600.00", the events
        # table's "Balance after" column reads "R 8,600.00", and the axis beside
        # them read "860000". `build_trend_chart` plots MonthlyTotal display
        # magnitudes, so the two builders disagreed about the unit. The axis
        # labels are visible by default and are explicitly themed below, so these
        # numbers are shown to the user rather than being mere geometry.
        series.append(
            float(stamp), float(to_display_decimal(point.balance_minor, exponent))
        )
    pen = series.pen()
    pen.setWidth(2)
    series.setPen(pen)
    _set_line_colour(series, theme.positive)

    chart = _themed_chart(series, theme)
    chart.legend().setVisible(False)  # a single line needs no legend

    axis_x = QDateTimeAxis()
    axis_x.setFormat(_day_month_format(QLocale()))
    axis_x.setLabelsColor(theme.text)
    chart.addAxis(axis_x, Qt.AlignmentFlag.AlignBottom)
    series.attachAxis(axis_x)
    axis_y = QValueAxis()
    axis_y.setLabelsColor(theme.text)
    chart.addAxis(axis_y, Qt.AlignmentFlag.AlignLeft)
    series.attachAxis(axis_y)
    chart.setLocalizeNumbers(True)  # the locale's digits and separator (FIBR-0393)
    return chart


def build_trend_chart(
    trend: list[MonthlyTotal],
    income_label: str,
    spending_label: str,
    theme: ChartTheme,
) -> QChart:
    """The 12-month income-vs-spending **trend** bar chart: two themed bar sets
    over a category axis of ``trend`` month labels (INV-8/INV-9)."""
    income_set = QBarSet(income_label)
    income_set.setColor(theme.positive)
    expenditure_set = QBarSet(spending_label)
    expenditure_set.setColor(theme.negative)
    for month in trend:
        income_set.append(float(month.income))
        expenditure_set.append(float(month.expenditure))
    series = QBarSeries()
    series.append(income_set)
    series.append(expenditure_set)
    chart = _themed_chart(series, theme)
    # Both axes take theme.text, exactly as build_forecast_chart does. Omitting
    # it left the month and value labels on QChart's default light-theme label
    # brush, i.e. dark-on-dark against the shipped dark default (ADR-0010) --
    # which is what FIBR-0013 INV-9 means by the builders taking explicit colours
    # so an offscreen render does not depend on a live widget palette. FIBR-0012
    # D9 names axis text by name.
    axis_x = QBarCategoryAxis()
    axis_x.append([_month_axis_label(month.label) for month in trend])
    axis_x.setLabelsColor(theme.text)
    chart.addAxis(axis_x, Qt.AlignmentFlag.AlignBottom)
    series.attachAxis(axis_x)
    axis_y = QValueAxis()
    axis_y.setLabelsColor(theme.text)
    chart.addAxis(axis_y, Qt.AlignmentFlag.AlignLeft)
    series.attachAxis(axis_y)
    chart.setLocalizeNumbers(True)  # the locale's digits and separator (FIBR-0393)
    return chart
