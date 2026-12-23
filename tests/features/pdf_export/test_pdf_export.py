"""FIBR-0013 — PdfExportService: the PDF is real and the lock is real.

The offscreen chart rasteriser builds a `QChartView` (a QWidget), so every test
that renders a PDF takes the pytest-qt `qapp` fixture — a `QApplication` must
exist or `QChart` construction segfaults (widget-backed chart title items).
Period is pinned to a specific month so renders are deterministic (no clock).
"""

import inspect
import os
import tempfile
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from conftest import _PW, posix_only
from finbreak.errors import VaultLockedError
from finbreak.repositories.categories import CategoryRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.categories import CategoryService
from finbreak.services.categorization import CategorizationService
from finbreak.services.pdf_export import ExportOptions, PdfExportService
from finbreak.services.reporting import (
    MODE_SPECIFIC_MONTH,
    MODE_SPECIFIC_YEAR,
    ReportingService,
    ReportPrefs,
)
from finbreak.services.transfer_detection import TransferDetectionService
from finbreak.ui import language
from finbreak.ui._amount import format_amount

_TODAY = date(2026, 1, 15)

pytestmark = pytest.mark.features

_JAN = ReportPrefs(MODE_SPECIFIC_MONTH, year=2026, month=1)


@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


def _accounts(service):
    return AccountService(service.vault).list_accounts()


def _add(service, account_id, amount_minor, occurred_on="2026-01-05", desc="x"):
    return TransactionRepository(service.vault.connection).add(
        account_id, occurred_on, amount_minor, desc
    )


def _options(prefs=_JAN, account_ids=None, password=None, **on):
    flags = {
        "include_summary": True,
        "include_charts": True,
        "include_transactions": True,
    }
    flags.update(on)
    return ExportOptions(
        prefs=prefs, account_ids=account_ids, password=password, **flags
    )


def test_render_produces_valid_pdf(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 50_00)
    _add(service, a, -20_00)
    pdf = PdfExportService(service.vault).render_pdf_bytes(_options(), _TODAY)
    assert pdf[:5] == b"%PDF-"
    with pikepdf.open(BytesIO(pdf)) as doc:
        assert len(doc.pages) >= 1


def test_blank_password_is_unencrypted(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 50_00)
    pdf = PdfExportService(service.vault).render_pdf_bytes(
        _options(password=None), _TODAY
    )
    pikepdf.open(BytesIO(pdf)).close()  # opens with no password


def test_password_encrypts_round_trip(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 50_00)
    pdf = PdfExportService(service.vault).render_pdf_bytes(
        _options(password="secret12"), _TODAY
    )
    pikepdf.open(BytesIO(pdf), password="secret12").close()  # opens WITH
    with pytest.raises(pikepdf.PasswordError):
        pikepdf.open(BytesIO(pdf))  # refused WITHOUT


def test_render_pdf_bytes_takes_no_path(service):
    # INV-2 (structural): the renderer cannot write plaintext to disk.
    params = set(inspect.signature(PdfExportService.render_pdf_bytes).parameters)
    assert "path" not in params
    assert "out_path" not in params


# --------------------------------------------------------------------------- #
# Content — header / sections / per-account / transfers / theme (D2/D5/D6/D10)
# White-box over `_build_html` (the spec's machine-checkable HTML proxy).
# --------------------------------------------------------------------------- #
def _svc(service):
    return PdfExportService(service.vault)


def _add_account(service, name, kind="current"):
    return AccountService(service.vault).add_account(name, kind).id


def _symbol(service):
    return ReportingService(service.vault).base_currency()


def test_all_accounts_header_says_all_accounts(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    html, _ = _svc(service)._build_html(_options(), _TODAY)
    assert "All accounts" in html


def test_named_accounts_header_lists_names(qapp, service):
    a = _accounts(service)[0].id
    b = _add_account(service, "Savings", "savings")
    _add(service, a, 100_00)
    _add(service, b, 50_00)
    html, _ = _svc(service)._build_html(_options(account_ids=frozenset({a, b})), _TODAY)
    # The header block only: the By-account table below also names every account.
    header = html.split("<h2>", 1)[0]
    assert "Savings" in header, (
        f"the header must name the selected accounts.\n  actual: {header!r}"
    )


def test_FIBR0283_INV8_header_and_summary_row_show_the_bank(qapp, service):
    a = _accounts(service)[0].id
    b = (
        AccountService(service.vault)
        .add_account("Savings", "savings", bank="Nedbank")
        .id
    )
    _add(service, a, 100_00)
    _add(service, b, 50_00)
    html, _ = _svc(service)._build_html(_options(account_ids=frozenset({a, b})), _TODAY)
    header, rest = html.split("<h2>", 1)
    block = rest.split("By account", 1)[1]
    assert "Savings (Nedbank)" in header, header
    assert "<td>Savings (Nedbank)</td>" in block, block


def test_FIBR0283_INV9_a_markup_bank_is_escaped_in_header_and_row(qapp, service):
    a = _accounts(service)[0].id
    b = (
        AccountService(service.vault)
        .add_account("Savings", "savings", bank="<b>X</b>")
        .id
    )
    _add(service, a, 100_00)
    _add(service, b, 50_00)
    html, _ = _svc(service)._build_html(_options(account_ids=frozenset({a, b})), _TODAY)
    header, rest = html.split("<h2>", 1)
    block = rest.split("By account", 1)[1]
    assert "Savings (&lt;b&gt;X&lt;/b&gt;)" in header, header
    assert "<td>Savings (&lt;b&gt;X&lt;/b&gt;)</td>" in block, block
    assert "<b>X</b>" not in html


def test_over_three_accounts_collapses_to_count(qapp, service):
    ids = {_accounts(service)[0].id}
    for n in ("Bee", "Cee", "Dee"):
        ids.add(_add_account(service, n))
    html, _ = _svc(service)._build_html(_options(account_ids=frozenset(ids)), _TODAY)
    header = html.split("<h2>", 1)[0]  # the header block, before the first section
    assert "4 accounts" in header
    # The header collapses names; the per-account Summary block still lists each.
    assert "Bee" not in header


def test_specific_month_period_label(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    html, _ = _svc(service)._build_html(_options(), _TODAY)
    assert "January 2026" in html


def test_charts_only_omits_other_sections_and_footnote(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, -30_00)
    html, imgs = _svc(service)._build_html(
        _options(include_summary=False, include_transactions=False), _TODAY
    )
    assert "<h2>Charts</h2>" in html
    assert "<h2>Summary</h2>" not in html
    assert "<h2>Transactions</h2>" not in html
    assert "transfer" not in html.lower()  # no footnote without the list
    assert len(imgs) == 2


def test_summary_only_has_no_chart_images(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    html, imgs = _svc(service)._build_html(
        _options(include_charts=False, include_transactions=False), _TODAY
    )
    assert "<h2>Summary</h2>" in html
    assert "<h2>Transactions</h2>" not in html
    assert imgs == []


def test_transactions_footnote_present_when_list_included(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, -30_00)
    html, _ = _svc(service)._build_html(
        _options(include_summary=False, include_charts=False), _TODAY
    )
    assert "transfer" in html.lower()  # the exclusion footnote


def test_multi_account_per_account_lines_sorted_by_name(qapp, service):
    a = _accounts(service)[0].id  # "Default"
    z = _add_account(service, "Zenith")
    m = _add_account(service, "Middle")
    _add(service, a, 100_00)
    _add(service, z, 10_00)
    _add(service, m, 20_00)
    html, _ = _svc(service)._build_html(
        _options(account_ids=frozenset({a, z, m})), _TODAY
    )
    block = html.split("By account", 1)[1]  # the per-account block
    assert block.index("Default") < block.index("Middle") < block.index("Zenith")


def test_single_account_omits_per_account_block(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    html, _ = _svc(service)._build_html(_options(), _TODAY)  # None ⇒ the one account
    assert "By account" not in html


def test_all_accounts_per_account_covers_every_account(qapp, service):
    a = _accounts(service)[0].id
    b = _add_account(service, "Savings", "savings")
    _add(service, a, 100_00)
    _add(service, b, 50_00)
    html, _ = _svc(service)._build_html(_options(account_ids=None), _TODAY)
    block = html.split("By account", 1)[1]
    assert "Savings" in block


def test_account_column_only_when_multi_account(qapp, service):
    a = _accounts(service)[0].id
    b = _add_account(service, "Savings", "savings")
    _add(service, a, -10_00)
    _add(service, b, -20_00)
    multi, _ = _svc(service)._build_html(
        _options(account_ids=None, include_summary=False, include_charts=False), _TODAY
    )
    assert "<th>Account</th>" in multi
    single, _ = _svc(service)._build_html(
        _options(
            account_ids=frozenset({a}), include_summary=False, include_charts=False
        ),
        _TODAY,
    )
    assert "<th>Account</th>" not in single


def test_transfer_excluded_from_summary_but_marked_in_list(qapp, service):
    a = _accounts(service)[0].id
    b = _add_account(service, "Savings", "savings")
    _add(service, a, 100_00, desc="salary")
    debit = _add(service, a, -50_00, desc="to savings")
    credit = _add(service, b, 50_00, desc="from current")
    TransferDetectionService(service.vault).confirm(debit, credit)
    html, _ = _svc(service)._build_html(_options(account_ids=None), _TODAY)
    symbol = _symbol(service)
    # Summary income is the salary only — the +50 transfer leg is excluded.
    assert format_amount(Decimal("100.00"), symbol) in html
    assert format_amount(Decimal("150.00"), symbol) not in html
    # The list is complete and marks both transfer legs.
    assert "to savings" in html and "from current" in html
    assert "⇄ Transfer" in html


def test_FIBR0497_long_numbers_in_descriptions_are_masked(qapp, service):
    """A description can carry an account or card number, and a report with no
    password is a plain file. Every run of six or more digits -- spaced or
    dashed as a card prints -- keeps only its last four (security-model T10);
    a shorter number such as a reference stays readable. Synthetic numbers."""
    a = _accounts(service)[0].id
    _add(service, a, -10_00, desc="TRANSFER TO 9876543210")
    _add(service, a, -20_00, desc="CARD 4000 1234 5678 9010 SHOP")
    _add(service, a, -30_00, desc="REF 12345 PAID")
    html, _ = _svc(service)._build_html(
        _options(include_summary=False, include_charts=False), _TODAY
    )
    assert "TRANSFER TO •••• 3210" in html
    assert "CARD •••• 9010 SHOP" in html
    assert "REF 12345 PAID" in html
    assert "9876543210" not in html and "5678" not in html


def test_FIBR0547_dashed_dotted_and_six_digit_numbers_are_masked(qapp, service):
    """A card printed with dashes or dots, and a number of exactly six digits,
    keep only their last four in a plain report; a date in a description stays
    readable. Synthetic numbers."""
    a = _accounts(service)[0].id
    _add(service, a, -10_00, desc="CARD 4111-2222-3333-4444 SHOP")
    _add(service, a, -20_00, desc="ACC 5555.6666.7777 PAID")
    _add(service, a, -30_00, desc="MEMBER 246813 FEE")
    _add(service, a, -40_00, desc="RENT 2026-01-05")
    html, _ = _svc(service)._build_html(
        _options(include_summary=False, include_charts=False), _TODAY
    )
    assert "CARD •••• 4444 SHOP" in html
    assert "ACC •••• 7777 PAID" in html
    assert "MEMBER •••• 6813 FEE" in html
    assert "RENT 2026-01-05" in html
    for leak in ("2222", "3333", "6666", "5555", "246813"):
        assert leak not in html


def test_same_date_rows_sorted_by_id(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, -10_00, occurred_on="2026-01-07", desc="alpha")
    _add(service, a, -20_00, occurred_on="2026-01-07", desc="beta")
    html, _ = _svc(service)._build_html(
        _options(include_summary=False, include_charts=False), _TODAY
    )
    assert html.index("alpha") < html.index("beta")  # ascending id tiebreak


def test_FIBR0459_list_keeps_both_period_edges_and_drops_neighbours(qapp, service):
    """January means 1 Jan to 31 Jan inclusive. A bounded query that used `<`
    for the end, or compared against a timestamp, loses the 31st."""
    a = _accounts(service)[0].id
    _add(service, a, -1_00, occurred_on="2025-12-31", desc="edge-dec-31")
    _add(service, a, -2_00, occurred_on="2026-01-01", desc="edge-jan-01")
    _add(service, a, -3_00, occurred_on="2026-01-31", desc="edge-jan-31")
    _add(service, a, -4_00, occurred_on="2026-02-01", desc="edge-feb-01")
    html, _ = _svc(service)._build_html(
        _options(include_summary=False, include_charts=False), _TODAY
    )
    assert "edge-jan-01" in html and "edge-jan-31" in html
    assert "edge-dec-31" not in html and "edge-feb-01" not in html


def test_FIBR0459_list_reads_only_the_period_not_the_whole_vault(
    qapp, service, monkeypatch
):
    """The transaction list asks the database for the period's rows. Reading
    every transaction and filtering in Python made a one-month report of a
    many-year vault cost the whole vault."""
    a = _accounts(service)[0].id
    _add(service, a, -5_00, occurred_on="2026-01-10", desc="in-period")

    def _whole_table(self):
        raise AssertionError("the export read every transaction in the vault")

    monkeypatch.setattr(TransactionRepository, "list_all", _whole_table)
    html, _ = _svc(service)._build_html(
        _options(include_summary=False, include_charts=False), _TODAY
    )
    assert "in-period" in html


def test_empty_period_still_valid_pdf(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)  # January data; export an empty March 2020
    empty = ReportPrefs(MODE_SPECIFIC_MONTH, year=2020, month=3)
    pdf = _svc(service).render_pdf_bytes(_options(prefs=empty), _TODAY)
    assert pdf[:5] == b"%PDF-"


def test_empty_period_charts_shows_placeholder_not_blank_donut(qapp, service):
    # INV-13: an empty period draws the per-surface empty placeholder (mirroring
    # the on-screen dashboard), not a slice-less blank donut.
    a = _accounts(service)[0].id
    _add(service, a, 100_00)  # January income; export empty March 2020
    empty = ReportPrefs(MODE_SPECIFIC_MONTH, year=2020, month=3)
    html, imgs = _svc(service)._build_html(
        _options(prefs=empty, include_summary=False, include_transactions=False),
        _TODAY,
    )
    assert "No spending in this period" in html
    # Only the trend chart is embedded — no blank-donut image.
    assert [url for url, _ in imgs] == ["finbreak://chart/trend"]


def test_empty_account_set_is_empty_report_not_all(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    html, _ = _svc(service)._build_html(_options(account_ids=frozenset()), _TODAY)
    assert "By account" not in html
    assert format_amount(Decimal("100.00"), _symbol(service)) not in html  # empty


def test_report_is_always_rendered_on_a_light_page(qapp, service):
    """FIBR-0217. The report has ONE palette and it is the print-friendly one.

    A caller cannot ask for anything else: `ExportOptions` carries no theme
    field, so there is no dark page for Qt to draw its black page number on.
    """
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    html, _ = _svc(service)._build_html(_options(), _TODAY)
    assert "#ffffff" in html and "#1a1a1a" in html
    # The withdrawn dark palette, so a reintroduction has to delete this line.
    assert "#242830" not in html and "#e6e6e6" not in html


def test_FIBR0217_export_options_offers_no_theme_choice(qapp, service):
    """The other half: the option is gone from the API, not merely unused.

    Left as a field with one accepted value it would read as a working choice
    and invite the dark branch back -- which is what put an unreadable page
    number on a money report.
    """
    assert "theme" not in ExportOptions.__dataclass_fields__
    with pytest.raises(TypeError):
        _options(theme="dark")


def test_known_total_appears_in_summary(qapp, service):
    a = _accounts(service)[0].id
    _add(service, a, 123_45)
    _add(service, a, 76_55)  # income 200.00 exactly
    html, _ = _svc(service)._build_html(
        _options(include_charts=False, include_transactions=False), _TODAY
    )
    assert format_amount(Decimal("200.00"), _symbol(service)) in html


# --------------------------------------------------------------------------- #
# export() atomicity + INV-12 failure modes + INV-2 no-plaintext-to-disk guard.
# --------------------------------------------------------------------------- #
def _temps(directory, name):
    """The export's temp files for ``name`` — `mkstemp`'s ``.<name>.*.part``."""
    return list(directory.glob(f".{name}.*.part"))


def test_export_writes_valid_pdf_and_cleans_temp(qapp, service, tmp_path):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    out = tmp_path / "report.pdf"
    _svc(service).export(_options(), out, _TODAY)
    with pikepdf.open(str(out)) as doc:
        assert len(doc.pages) >= 1
    assert not _temps(tmp_path, "report.pdf")  # temp removed after replace


def test_export_encrypted_file_opens_only_with_password(qapp, service, tmp_path):
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    out = tmp_path / "locked.pdf"
    _svc(service).export(_options(password="secret12"), out, _TODAY)
    pikepdf.open(str(out), password="secret12").close()
    with pytest.raises(pikepdf.PasswordError):
        pikepdf.open(str(out))


def test_export_write_error_leaves_no_file(qapp, service, tmp_path):
    # INV-12(a): an unwritable path — the temp write raises before os.replace.
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    out = tmp_path / "missing_dir" / "report.pdf"  # parent does not exist
    with pytest.raises(OSError):
        _svc(service).export(_options(), out, _TODAY)
    assert not out.exists()
    assert not out.parent.exists()  # nothing was created, temp included


def test_FIBR0393_a_failed_replace_leaves_no_temp(qapp, service, tmp_path, monkeypatch):
    # INV-12: the temp exists by the time `os.replace` runs, so a failure there
    # must remove it — a full disk or a viewer holding the target both land here.
    import finbreak.services.pdf_export as mod

    def _refuse(src, dst):
        raise OSError("target is locked")

    monkeypatch.setattr(mod.os, "replace", _refuse)
    out = tmp_path / "report.pdf"
    with pytest.raises(OSError, match="locked"):
        _svc(service).export(_options(), out, _TODAY)
    assert not out.exists()
    assert not _temps(tmp_path, "report.pdf")


def test_FIBR0393_the_bytes_reach_the_disk_before_the_rename(
    qapp, service, tmp_path, monkeypatch
):
    """D1: the report is either the whole finished file or untouched. A rename
    the filesystem persists before the data would, after a power loss, leave a
    zero-length report — so the temp's bytes are fsynced, then renamed. The power
    loss itself cannot be run; this locks the order that prevents it."""
    import finbreak.services.pdf_export as mod

    events: list[tuple[str, int | None]] = []
    real_fsync, real_replace = mod.os.fsync, mod.os.replace

    def _fsync(fd):
        events.append(("fsync", os.fstat(fd).st_size))
        real_fsync(fd)

    def _replace(src, dst):
        events.append(("replace", None))
        real_replace(src, dst)

    monkeypatch.setattr(mod.os, "fsync", _fsync)
    monkeypatch.setattr(mod.os, "replace", _replace)
    # A real report is larger than the write buffer and bypasses it; a small one
    # sits in the buffer, which is what proves the flush before the sync.
    small = b"%PDF-1.7 small"
    monkeypatch.setattr(
        mod.PdfExportService, "render_pdf_bytes", lambda self, options, today: small
    )
    out = tmp_path / "report.pdf"
    _svc(service).export(_options(), out, _TODAY)

    assert [name for name, _ in events] == ["fsync", "replace"]
    assert events[0][1] == len(small)  # every byte was written when synced


def test_FIBR0393_an_empty_render_is_refused_not_exported(
    qapp, service, tmp_path, monkeypatch
):
    """If Qt's print produced no document, the export must fail rather than
    write an empty file and report "Report exported"."""
    import finbreak.services.pdf_export as mod

    monkeypatch.setattr(mod.QTextDocument, "print_", lambda self, printer: None)
    out = tmp_path / "report.pdf"
    with pytest.raises(mod.PdfRenderError):
        _svc(service).export(_options(), out, _TODAY)
    assert not out.exists()
    assert not _temps(tmp_path, "report.pdf")


def test_export_vault_locked_leaves_no_file(qapp, service, tmp_path):
    # INV-12(b): a vault lock mid-export — render raises before any write.
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    out = tmp_path / "report.pdf"
    svc = _svc(service)
    service.lock()
    with pytest.raises(VaultLockedError):
        svc.export(_options(), out, _TODAY)
    assert not out.exists()
    assert not _temps(tmp_path, "report.pdf")


def test_export_encryption_error_leaves_no_file(qapp, service, tmp_path, monkeypatch):
    # INV-12(c): a pikepdf encryption failure — render raises before any write, so
    # no partial and (crucially) no UNENCRYPTED fallback file is left (INV-2).
    import finbreak.services.pdf_export as mod

    def _boom(*args, **kwargs):
        raise RuntimeError("encryption boom")

    monkeypatch.setattr(mod.pikepdf, "Encryption", _boom)
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    out = tmp_path / "report.pdf"
    with pytest.raises(RuntimeError):
        _svc(service).export(_options(password="secret12"), out, _TODAY)
    assert not out.exists()
    assert not _temps(tmp_path, "report.pdf")


def test_render_with_password_writes_nothing_to_disk(
    qapp, service, tmp_path, monkeypatch
):
    # INV-2 (behavioural): render+encrypt is pure in-memory. Every Python route to
    # a file is watched for a write-mode open, not only Path.write_bytes: the
    # module's own writer uses os.open, through tempfile.
    import builtins

    # Qt's native writers bypass the patches below, so the temp folder is
    # pointed somewhere empty and must stay empty.
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    writes: list[str] = []
    real_os_open, real_open = os.open, builtins.open
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT

    def _os_open(path, flags, *args, **kwargs):
        if flags & write_flags:
            writes.append(f"os.open {path}")
        return real_os_open(path, flags, *args, **kwargs)

    def _open(file, mode="r", *args, **kwargs):
        if any(ch in mode for ch in "wax+"):
            writes.append(f"open {file}")
        return real_open(file, mode, *args, **kwargs)

    # A scoped patch, never monkeypatch.undo(): undo() also lifts the autouse
    # fixtures that keep the test session out of the user's real files.
    with pytest.MonkeyPatch.context() as watch:
        watch.setattr(Path, "write_bytes", lambda self, data: writes.append(str(self)))
        watch.setattr(os, "open", _os_open)
        watch.setattr(builtins, "open", _open)
        pdf = _svc(service).render_pdf_bytes(_options(password="secret12"), _TODAY)
    assert writes == [], f"INV-2: the render wrote to disk: {writes}"
    left = [str(path) for path in temp.rglob("*")]
    assert left == [], f"INV-2: the render left temp files: {left}"
    pikepdf.open(BytesIO(pdf), password="secret12").close()  # really encrypted


def test_stale_account_id_drops_out_no_crash(qapp, service):
    # D5: an id in account_ids that no longer exists (deleted after the dialog
    # snapshot) simply drops out — it matches no rows and adds no per-account line.
    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    html, _ = _svc(service)._build_html(
        _options(account_ids=frozenset({a, 424242})), _TODAY
    )
    # Only one live account is in scope ⇒ a single-account export (no By-account
    # block), and no crash from the phantom id.
    assert "By account" not in html


def test_period_filename_slug_per_mode():
    from finbreak.services.pdf_export import period_filename_slug
    from finbreak.services.reporting import MODE_YEAR_TO_DATE

    today = date(2026, 7, 13)
    month = ReportPrefs(MODE_SPECIFIC_MONTH, year=2026, month=6)
    assert period_filename_slug(month, today) == "2026-06"
    assert (
        period_filename_slug(ReportPrefs(MODE_SPECIFIC_YEAR, year=2025), today)
        == "2025"
    )
    assert period_filename_slug(ReportPrefs(MODE_YEAR_TO_DATE), today) == "2026-ytd"


def test_rasterise_returns_non_empty_image(qapp):
    # INV-8: the offscreen chart raster is a real, non-null image.
    from PySide6.QtGui import QColor

    from finbreak.models import CategorySpend
    from finbreak.ui.charts import ChartTheme, build_donut_chart

    theme = ChartTheme(QColor("#000000"), QColor("#00ff00"), QColor("#ff0000"), None)
    chart = build_donut_chart(
        [CategorySpend(1, "Food", Decimal("10"))], "Uncat", "Other", theme
    )
    img = PdfExportService._rasterise(chart)
    assert not img.isNull()
    assert img.width() > 0 and img.height() > 0


# --------------------------------------------------------------------------- #
# INV-2 — the export temp is owner-only and never follows a symlink
# --------------------------------------------------------------------------- #
@posix_only
def test_export_temp_is_owner_only_and_final_file_inherits_it(qapp, service, tmp_path):
    """An exported report is a full spending profile — dates, descriptions,
    counterparties, amounts, per-account totals — and a blank password produces it
    in PLAINTEXT by design (FIBR-0013 INV-1). It must not land group/world
    readable just because the user's umask is loose.

    `Path.write_bytes` opens 0o666-and-umask, and `os.replace` preserves the
    inode, so the FINAL pdf carried 0644 (umask 022) or 0664 (umask 002). The
    sibling `services/backup.py` already opens its temp `0o600` explicitly; this
    is the same class of file with the weaker posture.

    The umask is set to the common ``022``: under ``077`` the old code also
    produced ``0600``, and the test passed against the defect.
    """
    out = tmp_path / "report.pdf"
    previous_umask = os.umask(0o022)
    try:
        _svc(service).export(_options(), out, _TODAY)
    finally:
        os.umask(previous_umask)

    mode = out.stat().st_mode & 0o777
    assert mode == 0o600, f"exported report is mode {mode:o}, expected 600"


def test_FIBR0393_export_never_deletes_a_users_part_file(qapp, service, tmp_path):
    """A browser names an in-progress download `<name>.part`, so a user can own
    `report.pdf.part` beside the report they are about to export. The export's
    temp file must not be that name, or its cleanup deletes the user's file."""
    theirs = tmp_path / "report.pdf.part"
    theirs.write_bytes(b"half a download")
    out = tmp_path / "report.pdf"

    _svc(service).export(_options(), out, _TODAY)

    assert theirs.read_bytes() == b"half a download"
    left = sorted(p.name for p in tmp_path.iterdir() if "report" in p.name)
    assert left == ["report.pdf", "report.pdf.part"], "no temp file stays behind"


@posix_only
def test_export_temp_refuses_to_follow_a_symlink(qapp, service, tmp_path):
    """A name derived from the output (`report.pdf.part`) could be pre-planted
    as a symlink to a file an attacker wants overwritten. The temp now has a
    random name (FIBR-0393) and is opened O_EXCL|O_NOFOLLOW, so a planted link is
    neither written through nor removed.
    """
    target = tmp_path / "precious.txt"
    target.write_text("do not clobber", encoding="utf-8")
    out = tmp_path / "report.pdf"
    (tmp_path / "report.pdf.part").symlink_to(target)

    previous_umask = os.umask(0o022)  # under 077 a umask-derived mode is 0600 too
    try:
        _svc(service).export(_options(), out, _TODAY)
    finally:
        os.umask(previous_umask)

    # The export succeeds; what must NOT happen is the target being truncated.
    assert target.read_text(encoding="utf-8") == "do not clobber", (
        "the export followed a symlink and overwrote an unrelated file"
    )
    assert out.exists() and out.read_bytes().startswith(b"%PDF")
    assert out.stat().st_mode & 0o777 == 0o600


def test_FIBR0327_period_month_name_follows_the_locale(qapp, service, monkeypatch):
    """FIBR-0327 — the month in the period line came from
    ``calendar.month_name``, which is C-locale English whatever the app's
    language, in a module where every other string goes through ``_tr()``.

    Asserted through ``QLocale``'s own data rather than through a translation
    catalogue, so the test needs no ``.qm`` file loaded: switching the active
    language to French must move the month name (FIBR-0017 § 4.5).
    ``ui/month_summary.py`` already spelled it this way.
    """
    from PySide6.QtCore import QLocale

    a = _accounts(service)[0].id
    _add(service, a, 100_00)

    monkeypatch.setattr(language, "_active", "fr")
    previous = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.French, QLocale.Country.France))
    try:
        html, _ = _svc(service)._build_html(_options(), _TODAY)
    finally:
        QLocale.setDefault(previous)

    assert "janvier 2026" in html, (
        "the period line must name the month through QLocale, not through "
        "calendar.month_name."
    )
    assert "January 2026" not in html


@pytest.mark.parametrize(
    ("prefs", "expected"),
    [
        (ReportPrefs(MODE_SPECIFIC_YEAR, year=2026), "٢٠٢٦"),
        (_JAN, "يناير ٢٠٢٦"),
    ],
)
def test_FIBR0393_the_year_uses_the_locales_digits(
    qapp, service, prefs, expected, monkeypatch
):
    """The month name comes from QLocale, so its year must too: "يناير 2026"
    mixes the locale's month with Western digits. And no group separator — a
    year is not a quantity ("2,026"). The month follows the active language
    and the digits the locale (FIBR-0017 § 3), so both are Arabic here."""
    from PySide6.QtCore import QLocale

    monkeypatch.setattr(language, "_active", "ar")
    previous = QLocale()
    QLocale.setDefault(QLocale("ar_EG"))
    try:
        label = _svc(service)._period_label(_options(prefs=prefs), _TODAY)
    finally:
        QLocale.setDefault(previous)
    assert label == expected


def _pdf_text(pdf: bytes) -> str:
    import pdfplumber

    with pdfplumber.open(BytesIO(pdf)) as doc:
        return "\n".join(page.extract_text() or "" for page in doc.pages)


def test_FIBR0390_the_rendered_pdf_names_the_month_in_the_locale(
    qapp, service, monkeypatch
):
    """Audit delivery C10: the test above reads the HTML handed to the PDF
    engine. This reads the text of the PDF itself."""
    from PySide6.QtCore import QLocale

    a = _accounts(service)[0].id
    _add(service, a, 100_00)
    monkeypatch.setattr(language, "_active", "fr")
    previous = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.French, QLocale.Country.France))
    try:
        text = _pdf_text(_svc(service).render_pdf_bytes(_options(), _TODAY))
    finally:
        QLocale.setDefault(previous)

    assert "janvier 2026" in text
    assert "January 2026" not in text


@pytest.mark.parametrize(
    ("pref", "first", "second"),
    [
        ("dd/MM/yyyy", "05/01/2026", "28/01/2026"),
        ("yyyy/MM/dd", "2026/01/05", "2026/01/28"),
    ],
)
def test_FIBR0390_pdf_transaction_dates_follow_the_date_format(
    qapp, service, pref, first, second
):
    """Audit delivery C16: no test covered the transactions table's dates.
    Under each chosen format the rendered rows carry that spelling and no
    ISO date."""
    from finbreak.repositories.settings import SettingsRepository

    a = _accounts(service)[0].id
    _add(service, a, -12_34, occurred_on="2026-01-05", desc="FIRST")
    _add(service, a, -56_78, occurred_on="2026-01-28", desc="SECOND")
    SettingsRepository(service.vault.connection).set("date_format", pref)

    text = _pdf_text(_svc(service).render_pdf_bytes(_options(), _TODAY))

    rows = [line for line in text.splitlines() if "FIRST" in line or "SECOND" in line]
    assert len(rows) == 2, f"precondition: both rows rendered: {rows}"
    assert first in rows[0] + rows[1] and second in rows[0] + rows[1], rows
    assert "2026-01-05" not in text and "2026-01-28" not in text


def test_the_report_and_its_filename_agree_on_the_period(
    qtbot, service, monkeypatch, tmp_path
):
    """FIBR-0013 INV-7 — the report's period resolves exactly as Home's.

    Home (`ui/home.py`) and the export dialog (`ui/export_dialog.py`) both read
    the APP clock, ``datetime_format.today()``, which follows the zone the user
    pinned in Settings. ``_on_export_requested`` built the default FILENAME from
    that clock and then called ``export()`` with no ``today``, so the CONTENTS
    fell back to ``date.today()`` — the machine's zone. Where the two are on
    different calendar days, the filename names one month and the report covers
    another, on a money document.

    Two clocks are patched on purpose, because that IS the condition: a pinned
    zone and a machine zone on different calendar days. After the fix the second
    patch is inert, which is the property being asserted — the output must not
    follow the machine clock.

    Asserts on the PDF's own period line and on the offered filename, never on
    what the service was handed. The defect is that the two artefacts disagree,
    and only the pair shows it.
    """
    import pdfplumber

    from finbreak.services import pdf_export as pdf_export_module
    from finbreak.ui import main_window as shell_module
    from finbreak.ui.main_window import MainWindow

    # The pinned zone says it is already March, so previous-month is February.
    app_clock = date(2026, 3, 1)
    # The machine says it is still February, so previous-month is January.
    system_clock = date(2026, 2, 28)

    monkeypatch.setattr(shell_module, "app_today", lambda: app_clock)

    class _SystemClock(date):
        @classmethod
        def today(cls):
            return system_clock

    monkeypatch.setattr(pdf_export_module, "date", _SystemClock)

    a = _accounts(service)[0].id
    _add(service, a, -50_00, occurred_on="2026-01-10", desc="january row")
    _add(service, a, -70_00, occurred_on="2026-02-10", desc="february row")

    out = tmp_path / "report.pdf"
    offered: list[str] = []

    class _SaveDialog:
        @staticmethod
        def getSaveFileName(parent, caption, default_name, filter_):
            offered.append(default_name)
            return str(out), filter_

    monkeypatch.setattr(shell_module, "QFileDialog", _SaveDialog)

    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._open_export()
    window._on_export_requested()

    assert offered, (
        "precondition: the save dialog must have been reached, or nothing was "
        "exported and this leg is vacuous."
    )
    assert "2026-02" in offered[0], (
        "precondition: the offered filename must name February — the app "
        "clock's previous month — or the two clocks were not made to disagree "
        "and the defect is unreachable.\n"
        f"  offered: {offered[0]!r}"
    )
    assert out.exists(), "precondition: the export must have written a file."

    with pdfplumber.open(out) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)

    assert "February 2026" in text, (
        "the report's period must resolve on the SAME clock as the filename "
        "(FIBR-0013 INV-7: the period resolves exactly as Home's). The "
        "filename offered February; the report was rendered from "
        "`date.today()` instead of the pinned zone, so it covers a different "
        "month.\n"
        f"  expected: 'February 2026' in the period line\n"
        f"  offered filename: {offered[0]!r}"
    )
    assert "January 2026" not in text, (
        "the report covered January — the MACHINE clock's previous month — "
        "while its filename named February. That is the wrong-month split.\n"
        f"  offered filename: {offered[0]!r}"
    )


def test_amounts_follow_the_users_negative_style(qapp, service):
    """Full audit 2026-09-27, row 16. FIBR-0013 D6 says the PDF reuses the
    amount display prefs; a brackets user saw (R 420.00) on screen and -R 420.00
    in the PDF. Checked in the summary, per-account and transaction tables."""
    from finbreak.repositories.settings import SettingsRepository

    a = _accounts(service)[0].id
    b = _add_account(service, "Savings")
    _add(service, a, -420_00)
    _add(service, b, 100_00)
    SettingsRepository(service.vault.connection).set(
        "amount_negative_style", "brackets"
    )
    service.vault.connection.commit()

    html, _ = _svc(service)._build_html(
        _options(account_ids=frozenset({a, b}), include_transactions=True), _TODAY
    )

    assert "(R" in html, "a negative amount renders in brackets"
    assert "-R" not in html and "−R" not in html, (
        "no amount may fall back to the minus style"
    )


def test_FIBR0391_today_is_required_never_the_os_clock(qapp, service, tmp_path):
    """The export refuses a call that omits ``today`` rather than falling back to
    the naive OS clock, which can name the wrong month in the header and the
    period (the FIBR-0342 trap). The UI passes the app clock's date."""
    svc = _svc(service)
    with pytest.raises(TypeError, match="today"):
        svc.render_pdf_bytes(_options())  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="today"):
        svc.export(_options(), tmp_path / "report.pdf")  # type: ignore[call-arg]


def test_FIBR0504_an_uncategorised_row_says_so(qapp, service):
    """The Category cell was blank, which reads as a fault in the report."""
    _add(service, _accounts(service)[0].id, -10_00)
    html, _ = _svc(service)._build_html(
        _options(include_summary=False, include_charts=False), _TODAY
    )
    assert "<td>Uncategorised</td>" in html


def test_FIBR0597_the_report_names_every_donut_slice_in_full(qapp, service):
    """The donut's own legend cut the names to "Re…", and the report has no list
    beside it to look them up in."""
    account = _accounts(service)[0].id
    categories = CategoryService(service.vault)
    root = next(
        r
        for r in CategoryRepository(service.vault.connection).children_of(None)
        if r.kind == "expenditure"
    )
    names = [f"Costs & bills {n}" for n in range(8)]
    for name in names:
        txn = _add(service, account, -10000)
        leaf = categories.add_category(root.id, name).id
        CategorizationService(service.vault).set_manual_category(txn, leaf)
    options = _options(include_summary=False, include_transactions=False)
    pdf = _svc(service).render_pdf_bytes(options, _TODAY)
    text = " ".join(_pdf_text(pdf).replace("\N{NO-BREAK SPACE}", " ").split())
    assert [n for n in names if n not in text] == []


def test_FIBR0598_the_charts_heading_is_above_its_chart(qapp, service):
    """The image had no block of its own, so Qt drew it on the heading's line."""
    import pdfplumber

    from finbreak.services.pdf_export import _CHART_WIDTH

    _add(service, _accounts(service)[0].id, -30_00)
    options = _options(include_summary=False, include_transactions=False)
    pdf = _svc(service).render_pdf_bytes(options, _TODAY)
    with pdfplumber.open(BytesIO(pdf)) as doc:
        page = doc.pages[0]
        (heading,) = (w for w in page.extract_words() if w["text"] == "Charts")
        assert heading["bottom"] <= min(image["top"] for image in page.images)
        # Drawn, and printed, at the full width of the text (the labels need it).
        charts = [image for sheet in doc.pages for image in sheet.images]
        assert len(charts) == 2
        for chart in charts:
            text_width = page.width - 2 * chart["x0"]
            assert chart["x1"] - chart["x0"] >= 0.95 * text_width
            assert chart["srcsize"][0] >= _CHART_WIDTH


def test_FIBR0598_the_trend_labels_fit_the_reports_chart(qapp):
    """Twelve labels were cut to "2…" at the report's old chart width. A label that
    fits is as wide as it is with room to spare. Qt gives back no text for them."""
    from PySide6.QtCharts import QChartView

    from finbreak.models import MonthlyTotal
    from finbreak.services.pdf_export import _CHART_WIDTH, _PDF_THEME
    from finbreak.ui.charts import build_trend_chart

    months = [
        MonthlyTotal(f"2026-{m:02}", Decimal(32085), Decimal(21551))
        for m in range(1, 13)
    ]

    def label_widths(width: int) -> list[float]:
        view = QChartView(build_trend_chart(months, "In", "Out", _PDF_THEME.chart))
        view.resize(width, 320)
        view.grab()
        rich_text = 8  # QGraphicsTextItem::Type
        return sorted(
            item.boundingRect().width()
            for item in view.scene().items()
            if item.type() == rich_text
        )

    roomy = label_widths(4 * _CHART_WIDTH)
    assert len(roomy) >= 12, "precondition: the month labels were found"
    assert label_widths(_CHART_WIDTH) == roomy
