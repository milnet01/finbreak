"""PdfExportService — render a period's report to a PDF, optionally AES-256 locked.

FIBR-0013. Read-only over the vault. The renderer builds an HTML document
(`QTextDocument`), embeds the donut + trend charts as **offscreen** rasters from
the shared `ui.charts` builders (INV-8), and prints it to an **in-memory**
`QPdfWriter`. When a password is set the plaintext bytes never touch disk:
`pikepdf` encrypts them in memory (AES-256, R=6) and `export()` writes the single
final file **atomically** (temp → `os.replace`), the sole writer (INV-1/INV-2).

`render_pdf_bytes` takes **no path** — a structural guarantee that no plaintext
code path can reach disk. The offscreen rasteriser builds a `QChartView` (a
QWidget), so a `QApplication` must exist when rendering (always true in the app).
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import date
from html import escape
from io import BytesIO
from pathlib import Path

import pikepdf
from PySide6.QtCharts import QChart, QChartView
from PySide6.QtCore import QBuffer, QCoreApplication, QIODevice, QUrl
from PySide6.QtGui import QColor, QImage, QPageSize, QPdfWriter, QTextDocument

from finbreak.collation import name_sort_key
from finbreak.crypto import replace_file
from finbreak.datetime_format import format_date, format_year
from finbreak.models import Account, Summary
from finbreak.services.accounts import AccountService
from finbreak.services.currency import scope_currency
from finbreak.services.preferences import read_amount_prefs, read_datetime_prefs
from finbreak.services.reporting import (
    MODE_CURRENT_MONTH,
    MODE_PREVIOUS_MONTH,
    MODE_SPECIFIC_YEAR,
    MODE_YEAR_TO_DATE,
    ReportingService,
    ReportPrefs,
    resolve_period,
)
from finbreak.services.transactions import TransactionService
from finbreak.services.transfer_detection import TransferDetectionService
from finbreak.text import mask_long_numbers
from finbreak.ui._amount import (
    AMOUNT_ON_LIGHT,
    format_amount,
    format_count,
)
from finbreak.ui._widgets import account_label
from finbreak.ui.charts import (
    ChartTheme,
    build_donut_chart,
    build_trend_chart,
    pie_legend_html,
)
from finbreak.ui.language import ui_locale
from finbreak.vault import Vault


def _income_spending_net() -> tuple[str, str, str]:
    """The three summary labels, shared by the summary table, the per-account
    table and the trend chart. The service is not a QObject, so it calls
    ``QCoreApplication.translate`` with a literal context and text: that is
    the shape ``pyside6-lupdate`` extracts. A wrapper taking the text as an
    argument extracts nothing, and neither does a call inside an f-string
    (FIBR-0311)."""
    return (
        QCoreApplication.translate("PdfExport", "Income"),
        QCoreApplication.translate("PdfExport", "Spending"),
        QCoreApplication.translate("PdfExport", "Net"),
    )


def period_filename_slug(prefs: ReportPrefs, today: date) -> str:
    """The terse **filename** slug for the default save name (D9): ``YYYY-MM`` for
    the month modes (the period's end month), ``YYYY-ytd`` for year-to-date,
    ``YYYY`` for a specific year. Distinct from D2's human-readable period line."""
    _, end = resolve_period(prefs, today)
    if prefs.mode == MODE_YEAR_TO_DATE:
        return f"{end.year}-ytd"
    if prefs.mode == MODE_SPECIFIC_YEAR:
        return str(end.year)
    return f"{end.year:04d}-{end.month:02d}"


@dataclass(frozen=True)
class ExportOptions:
    """The user's export selection (from the dialog, D7). ``account_ids`` is
    ``None`` ⇒ all accounts, else the chosen subset (D4). ``password`` is ``None``
    or empty ⇒ unencrypted (INV-1)."""

    prefs: ReportPrefs
    account_ids: frozenset[int] | None
    include_summary: bool
    include_charts: bool
    include_transactions: bool
    password: str | None = None


@dataclass(frozen=True)
class _PdfTheme:
    """Explicit colours for the export (INV-9): the HTML page/text colours plus
    the `ChartTheme` the shared builders paint with. No live-palette read — an
    offscreen render must not depend on whatever theme the app happens to be
    wearing."""

    page: str
    text: str
    chart: ChartTheme


# The report is always printed on a light page (FIBR-0217). A dark export theme
# shipped from FIBR-0013 until 2026-09-21 and was withdrawn: Qt draws the page
# number itself, inside `QTextDocument.print_`, using the painter's default black
# pen, and that painter is unreachable from here. On the dark page that put black
# on #242830 -- about 1.3:1, unreadable. The only fixes were to take pagination
# over from Qt, which was attempted twice and reverted both times after it
# regressed page counts and glyph positions on a money report, or to drop page
# numbers from multi-page reports. Neither is worth carrying for a second palette
# on a document whose job is to be printed, emailed and filed.
_PDF_THEME = _PdfTheme(
    page="#ffffff",
    text="#1a1a1a",
    chart=ChartTheme(
        text=QColor("#1a1a1a"),
        positive=AMOUNT_ON_LIGHT.positive,
        negative=AMOUNT_ON_LIGHT.negative,
        background=QColor("#ffffff"),
    ),
)


# The full width of the text on an A4 page. Any narrower and twelve month labels
# under the trend are cut off (FIBR-0598).
_CHART_WIDTH = 600


class PdfRenderError(RuntimeError):
    """Qt's print produced no PDF document. A fault in the renderer, not a save
    error, so the caller does not catch it as one (FIBR-0393)."""


class PdfExportService:
    """Vault-scoped, read-only PDF renderer (FIBR-0013)."""

    def __init__(self, vault: Vault):
        self._vault = vault

    def render_pdf_bytes(self, options: ExportOptions, today: date) -> bytes:
        """The report as PDF bytes — encrypted iff ``options.password`` is set.
        Takes **no path**: the (possibly plaintext) bytes live only in memory
        (INV-2)."""
        html, images = self._build_html(options, today)
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        writer = QPdfWriter(buffer)
        writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        doc = QTextDocument()
        for url, image in images:
            doc.addResource(QTextDocument.ResourceType.ImageResource, QUrl(url), image)
        doc.setHtml(html)
        doc.print_(writer)
        buffer.close()
        pdf_bytes = bytes(buffer.data().data())  # QByteArray -> bytes
        if not pdf_bytes.startswith(b"%PDF"):
            # An empty render — a buffer that would not open, or a print that
            # drew nothing — would otherwise be written and reported as exported.
            raise PdfRenderError("the PDF render produced no document")
        if options.password:
            pdf_bytes = self._encrypt(pdf_bytes, options.password)
        return pdf_bytes

    def export(self, options: ExportOptions, out_path: str | Path, today: date) -> None:
        """Render and write the **single** final file atomically (temp →
        `os.replace`). On any failure the temp is unlinked, so no partial or
        accidentally-unencrypted file is ever left (INV-2/INV-12)."""
        out_path = Path(out_path)
        pdf_bytes = self.render_pdf_bytes(options, today)
        # Owner-only, never through a symlink, and a name nobody else holds.
        # A report is a complete spending profile (dates, counterparties,
        # amounts) and a blank password produces it in PLAINTEXT by design, so it
        # must not inherit a loose umask: `os.replace` keeps the temp's inode, and
        # so its mode. `mkstemp` opens O_EXCL|O_NOFOLLOW at 0o600 under a random
        # name — a name derived from the output (`report.pdf.part`) could be
        # planted as a symlink, and is also what a browser calls a download in
        # progress, which the cleanup below would then delete (FIBR-0393).
        fd, tmp_name = tempfile.mkstemp(
            dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".part"
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(pdf_bytes)
                # The bytes reach the disk before the rename does, or a power loss
                # can leave a zero-length report where D1 promises the whole file
                # or none (FIBR-0393). mkstemp opens O_RDWR, which Windows needs.
                handle.flush()
                os.fsync(handle.fileno())
            replace_file(tmp, out_path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    @staticmethod
    def _encrypt(pdf_bytes: bytes, password: str) -> bytes:
        """AES-256 encrypt in memory (R=6, user == owner). No disk I/O (INV-2)."""
        with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
            out = BytesIO()
            pdf.save(
                out,
                encryption=pikepdf.Encryption(user=password, owner=password, R=6),
            )
            return out.getvalue()

    # -- HTML assembly --------------------------------------------------------

    def _build_html(
        self, options: ExportOptions, today: date
    ) -> tuple[str, list[tuple[str, QImage]]]:
        theme = _PDF_THEME
        reporting = ReportingService(self._vault)
        # The scope's one currency, or MixedCurrencyError before any row is
        # read (FIBR-0087 INV-7); the header names it.
        symbol = scope_currency(self._vault.connection, options.account_ids)
        images: list[tuple[str, QImage]] = []
        parts = [self._header_html(options, today, symbol)]
        if options.include_summary:
            parts.append(self._summary_html(reporting, options, today, symbol))
        if options.include_charts:
            chart_html, chart_images = self._charts_html(
                reporting, options, today, theme
            )
            parts.append(chart_html)
            images.extend(chart_images)
        if options.include_transactions:
            parts.append(self._transactions_html(options, today, symbol))
        body = "".join(parts)
        html = (
            f'<html><body style="color:{theme.text};background-color:{theme.page};">'
            f"{body}</body></html>"
        )
        return html, images

    # -- header ---------------------------------------------------------------

    def _date_pref(self) -> str:
        return read_datetime_prefs(self._vault.connection).date_format

    def _negative_style(self) -> str:
        """The user's negative-amount style (FIBR-0105), so an amount reads the
        same in the PDF as on screen (FIBR-0013 D6)."""
        return read_amount_prefs(self._vault.connection).negative_style

    def _accounts_in_scope(self, options: ExportOptions) -> list[Account]:
        """The live accounts the export covers, **sorted by name** (INV-5). ``None``
        ⇒ every account; a subset ⇒ those still-present (a stale id drops out, D5)."""
        accounts = AccountService(self._vault).list_accounts()
        if options.account_ids is not None:
            accounts = [a for a in accounts if a.id in options.account_ids]
        sort_key = name_sort_key()
        return sorted(accounts, key=lambda a: sort_key(a.name))

    def _account_names(self, options: ExportOptions) -> str:
        """``All accounts`` for ``None``; the names comma-joined for ≤ 3; ``{n}
        accounts`` beyond 3 (a bounded header string, D2)."""
        if options.account_ids is None:
            return QCoreApplication.translate("PdfExport", "All accounts")
        names = [account_label(a) for a in self._accounts_in_scope(options)]
        if len(names) > 3:
            # No plural form: lupdate records one only for ``tr()``, never for
            # ``translate()`` (measured 2026-12-23, FIBR-0507).
            return QCoreApplication.translate("PdfExport", "{n} accounts").format(
                n=format_count(len(names))
            )
        return QCoreApplication.translate("PdfExport", ", ").join(names)

    def _period_label(self, options: ExportOptions, today: date) -> str:
        """The human-readable period line per mode (D2), distinct from D9's terse
        filename slug."""
        prefs = options.prefs
        start, end = resolve_period(prefs, today)
        if prefs.mode == MODE_SPECIFIC_YEAR:
            return format_year(end.year)
        if prefs.mode == MODE_YEAR_TO_DATE:
            pref = self._date_pref()
            return QCoreApplication.translate(
                "PdfExport", "Year to date ({start} – {end})"
            ).format(
                start=format_date(start.isoformat(), pref),
                end=format_date(end.isoformat(), pref),
            )
        # ui_locale(), not calendar.month_name: that one is C-locale English
        # whatever the app's language, and not QLocale(), whose language is the
        # system's rather than the chosen one (FIBR-0017). This is in a module
        # where every other string goes through translate(). Composed through
        # a template rather than an f-string, because month/year order is what
        # some locales reorder (coding.md 5.2). Not the month summary's catalog
        # month names: those take the form a sentence needs, and a header stands
        # alone (FIBR-0473).
        month = QCoreApplication.translate("PdfExport", "{month_name} {year}").format(
            month_name=ui_locale().standaloneMonthName(end.month),
            year=format_year(end.year),
        )
        if prefs.mode == MODE_CURRENT_MONTH:
            return QCoreApplication.translate(
                "PdfExport", "This month ({label})"
            ).format(label=month)
        if prefs.mode == MODE_PREVIOUS_MONTH:
            return QCoreApplication.translate(
                "PdfExport", "Previous month ({label})"
            ).format(label=month)
        return month  # SPECIFIC_MONTH — the month alone, no redundant parenthetical

    def _header_html(self, options: ExportOptions, today: date, symbol: str) -> str:
        title = QCoreApplication.translate("PdfExport", "finbreak — Financial Report")
        generated = QCoreApplication.translate(
            "PdfExport", "Generated {date} · Accounts: {names} · {currency}"
        ).format(
            date=escape(format_date(today.isoformat(), self._date_pref())),
            names=escape(self._account_names(options)),
            currency=escape(symbol),
        )
        period = QCoreApplication.translate("PdfExport", "Period: {label}").format(
            label=escape(self._period_label(options, today))
        )
        return f"<h1>{escape(title)}</h1><p>{generated}</p><p>{period}</p>"

    # -- sections -------------------------------------------------------------

    def _summary_html(
        self,
        reporting: ReportingService,
        options: ExportOptions,
        today: date,
        symbol: str,
    ) -> str:
        combined = reporting.summary(options.prefs, options.account_ids, today)
        heading = QCoreApplication.translate("PdfExport", "Summary")
        html = f"<h2>{heading}</h2>" + self._summary_table(combined, symbol)
        in_scope = self._accounts_in_scope(options)
        if len(in_scope) > 1:
            # Per-account lines (multi-account only, INV-5): each over its own set,
            # so combined = Σ per-account (accounts disjoint). Sorted by name.
            rows = "".join(
                self._per_account_row(reporting, options.prefs, today, symbol, acct)
                for acct in in_scope
            )
            by_account = QCoreApplication.translate("PdfExport", "By account")
            income, spending, net = _income_spending_net()
            html += (
                f"<h3>{by_account}</h3><table>"
                f"<tr><th></th><th>{income}</th>"
                f"<th>{spending}</th><th>{net}</th></tr>"
                f"{rows}</table>"
            )
        return html

    def _summary_table(self, s: Summary, symbol: str) -> str:
        # escape() the formatted amount too (defence in depth): the currency symbol
        # is a fixed whitelist today, but the header escapes it, so the cells match.
        style = self._negative_style()
        income_amount = escape(format_amount(s.income, symbol, style))
        spending_amount = escape(format_amount(s.expenditure, symbol, style))
        net_amount = escape(format_amount(s.net, symbol, style))
        income_label, spending_label, net_label = _income_spending_net()
        return (
            "<table>"
            f"<tr><td>{income_label}</td><td>{income_amount}</td></tr>"
            f"<tr><td>{spending_label}</td><td>{spending_amount}</td></tr>"
            f"<tr><td>{net_label}</td><td>{net_amount}</td></tr>"
            "</table>"
        )

    def _per_account_row(
        self,
        reporting: ReportingService,
        prefs: ReportPrefs,
        today: date,
        symbol: str,
        acct: Account,
    ) -> str:
        s = reporting.summary(prefs, frozenset({acct.id}), today)
        style = self._negative_style()
        return (
            f"<tr><td>{escape(account_label(acct))}</td>"
            f"<td>{escape(format_amount(s.income, symbol, style))}</td>"
            f"<td>{escape(format_amount(s.expenditure, symbol, style))}</td>"
            f"<td>{escape(format_amount(s.net, symbol, style))}</td></tr>"
        )

    def _charts_html(
        self,
        reporting: ReportingService,
        options: ExportOptions,
        today: date,
        theme: _PdfTheme,
    ) -> tuple[str, list[tuple[str, QImage]]]:
        spending = reporting.spending_by_category(
            options.prefs, options.account_ids, today
        )
        trend = reporting.monthly_trend(options.prefs, options.account_ids, today)
        images: list[tuple[str, QImage]] = []
        heading = QCoreApplication.translate("PdfExport", "Charts")
        parts = [f"<h2>{heading}</h2>"]
        if spending:
            donut = build_donut_chart(
                spending,
                QCoreApplication.translate("PdfExport", "Uncategorised"),
                QCoreApplication.translate("PdfExport", "Other"),
                theme.chart,
            )
            legend = pie_legend_html(donut)
            images.append(("finbreak://chart/donut", self._rasterise(donut)))
            parts.append(
                f'<p><img src="finbreak://chart/donut" width="{_CHART_WIDTH}"></p>'
            )
            parts.append(f"<p>{legend}</p>")
        else:
            # Empty period: the on-screen dashboard shows a placeholder label, not a
            # slice-less blank donut — mirror that per-surface here (INV-13). The
            # trend still renders (an all-zero bar chart is a valid, non-error view).
            empty = QCoreApplication.translate(
                "PdfExport", "No spending in this period"
            )
            parts.append(f"<p>{empty}</p>")
        income_label, spending_label, _net = _income_spending_net()
        trend_chart = build_trend_chart(
            trend, income_label, spending_label, theme.chart
        )
        images.append(("finbreak://chart/trend", self._rasterise(trend_chart)))
        parts.append(
            f'<p><img src="finbreak://chart/trend" width="{_CHART_WIDTH}"></p>'
        )
        return "".join(parts), images

    def _transactions_html(
        self, options: ExportOptions, today: date, symbol: str
    ) -> str:
        start, end = resolve_period(options.prefs, today)
        start_iso, end_iso = start.isoformat(), end.isoformat()
        transfer_ids = TransferDetectionService(
            self._vault
        ).confirmed_transfer_txn_ids()
        # The query returns the period's rows in (occurred_on, id) order -- the id
        # tiebreak keeps same-date rows reproducible (INV-6).
        rows = TransactionService(self._vault).list_transactions(
            between=(start_iso, end_iso)
        )
        selected = [
            row
            for row in rows
            if options.account_ids is None or row[0].account_id in options.account_ids
        ]
        show_account = len(self._accounts_in_scope(options)) > 1
        # Read once, not per row — it is a vault read.
        date_pref = self._date_pref()
        negative_style = self._negative_style()
        columns = [QCoreApplication.translate("PdfExport", "Date")]
        if show_account:
            columns.append(QCoreApplication.translate("PdfExport", "Account"))
        columns += [
            QCoreApplication.translate("PdfExport", "Description"),
            QCoreApplication.translate("PdfExport", "Category"),
            QCoreApplication.translate("PdfExport", "Amount"),
        ]
        header = "<tr>" + "".join(f"<th>{c}</th>" for c in columns) + "</tr>"
        body_rows = []
        for txn, disp, acct, cat in selected:
            # Marker keyed on the transfer-id SET, not a category name, so a real
            # category literally named "Transfer" is unaffected (INV-6).
            category_cell = (
                QCoreApplication.translate("PdfExport", "⇄ Transfer")
                if txn.id in transfer_ids
                else escape(cat)
                or QCoreApplication.translate("PdfExport", "Uncategorised")
            )
            # The user's date format, as the header and the period line above
            # already use (FIBR-0013 D6). Rendering the raw stored ISO here put
            # two date conventions in one document -- "Generated 11/07/2026" over
            # a table of "2026-07-11".
            cells = [f"<td>{escape(format_date(txn.occurred_on, date_pref))}</td>"]
            if show_account:
                cells.append(f"<td>{escape(acct)}</td>")
            # A description can carry an account or card number, and a report
            # with no password is a plain file (security-model T10, FIBR-0497).
            cells.append(f"<td>{escape(mask_long_numbers(txn.description))}</td>")
            cells.append(f"<td>{category_cell}</td>")
            cells.append(
                f"<td>{escape(format_amount(disp, symbol, negative_style))}</td>"
            )
            body_rows.append("<tr>" + "".join(cells) + "</tr>")
        footnote_text = QCoreApplication.translate(
            "PdfExport",
            "Summary and charts exclude money moved between your own "
            "accounts (transfers).",
        )
        heading = QCoreApplication.translate("PdfExport", "Transactions")
        return (
            f"<h2>{heading}</h2>"
            f"<table>{header}{''.join(body_rows)}</table>"
            f"<p>{footnote_text}</p>"
        )

    @staticmethod
    def _rasterise(
        chart: QChart, width: int = _CHART_WIDTH, height: int = 320
    ) -> QImage:
        """A `QChart` → `QImage` offscreen (no shown window). Needs a live
        `QApplication` (QChartView is a QWidget)."""
        view = QChartView(chart)
        view.resize(width, height)
        return view.grab().toImage()
