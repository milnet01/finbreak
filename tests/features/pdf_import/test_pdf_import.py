"""FIBR-0009 — P07 PDF statement import. Enforces tests/features/pdf_import/spec.md.

The pure-ish ``PdfImporter`` extractor (PDF bytes -> grouped candidate tables ->
CSV text feeding the *existing* CSV pipeline verbatim), the in-memory ``pikepdf``
decrypt of locked PDFs, the opt-in remembered password (v5 nullable column +
credential accessors), the ``password_dialog``, and the wizard's PDF branch.
Headless layers are tested directly; the wizard round-trips (INV-7) use the
pytest-qt ``qtbot`` fixture with an injected fake ``PasswordDialog`` (a live modal
would block). Every on-disk vault uses ``tmp_path``; the fixture PDFs are committed
gridded blobs (reportlab stays probe-only); encrypted variants are made in-test.
"""

import ast
import io
import logging
import os
import re
import struct
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pikepdf
import pytest
import shiboken6
from PySide6.QtWidgets import QDialog, QStackedWidget

from conftest import (
    _PW,
    _acct,
    _pump_deferred_delete,
    build_v4_vault,
    build_v5_vault,
    import_again,
    keyed_connection,
    wait_for_pdf_read,
)
from finbreak.crypto import SALT_LEN
from finbreak.importers.pdf_importer import (
    _MAX_PDF_PAGES,
    _MAX_PDF_ROWS,
    PdfImporter,
    group_tables_by_header,
    table_to_text,
)
from finbreak.migrations import LATEST_SCHEMA_VERSION, run_migrations
from finbreak.models import ColumnMapping
from finbreak.repositories.statement_periods import StatementPeriodRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.import_ import ImportService, signature_for
from finbreak.ui.import_wizard import ImportWizardWidget
from finbreak.ui.main_window import MainWindow
from finbreak.ui.password_dialog import PasswordDialog

pytestmark = pytest.mark.features

_FIXTURES = Path(__file__).parent / "fixtures"

# Date=Date, Description=Description, Money Out=debit, Money In=credit; DD/MM/YYYY.
_PDF_MAPPING = ColumnMapping(
    "Date", "Description", None, "Money Out", "Money In", "%d/%m/%Y", False
)
_PDF_HEADER = ["Date", "Description", "Money Out", "Money In"]


def _fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def _encrypt(raw: bytes, *, user: str = "", owner: str = "owner-pw") -> bytes:
    """A ``pikepdf``-encrypted copy of ``raw`` (in memory). ``user=""`` yields an
    owner-only PDF (opens without a prompt, D3); a non-empty user password yields
    a user-password PDF (drives the prompt / ``PasswordError`` path)."""
    out = io.BytesIO()
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        pdf.save(out, encryption=pikepdf.Encryption(owner=owner, user=user, R=6))
    return out.getvalue()


def _blank_pdf() -> bytes:
    out = io.BytesIO()
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page()
    pdf.save(out)
    return out.getvalue()


def _zero_page_pdf() -> bytes:
    out = io.BytesIO()
    pdf = pikepdf.Pdf.new()  # no pages
    pdf.save(out)
    return out.getvalue()


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")  # first-run migrates straight to the latest
    yield svc
    svc.lock()


# --------------------------------------------------------------------------- #
# INV-1 — extract -> CSV-adapter -> the existing pipeline verbatim
# --------------------------------------------------------------------------- #
def test_INV1_candidate_tables_extracts_single_table():
    candidates = PdfImporter().candidate_tables(_fixture("single_table.pdf"))
    assert len(candidates) == 1
    header, *rows = candidates[0]
    assert header == _PDF_HEADER
    assert len(rows) == 3


def test_INV1_table_to_text_serialises_none_as_empty():
    table: list[list[str | None]] = [
        list(_PDF_HEADER),
        ["01/03/2026", "Coffee", "12.50", None],
    ]
    text = table_to_text(table)
    from finbreak.importers.csv_importer import read_header

    assert read_header(text) == _PDF_HEADER
    # the None cell round-trips as an empty field, not the literal "None"
    assert "None" not in text


def test_INV1_pdf_table_feeds_csv_pipeline_money_contract(service):
    imp = ImportService(service.vault)
    candidates = PdfImporter().candidate_tables(_fixture("single_table.pdf"))
    text = table_to_text(candidates[0])
    preview = imp.preview(text, _PDF_MAPPING, _acct(service))
    assert preview.new_count == 3
    assert [(d.description, d.amount_minor) for d in preview.drafts] == [
        ("Coffee Shop", -1250),
        ("Salary", 200000),
        ("Groceries", -3499),
    ]


def test_INV1_two_page_repeated_header_groups_into_one(service):
    candidates = PdfImporter().candidate_tables(
        _fixture("two_page_repeated_header.pdf")
    )
    assert len(candidates) == 1, "the repeated header stitches the pages (D8)"
    header, *rows = candidates[0]
    assert header == _PDF_HEADER
    assert len(rows) == 4
    text = table_to_text(candidates[0])
    preview = ImportService(service.vault).preview(text, _PDF_MAPPING, _acct(service))
    assert preview.new_count == 4


def test_INV1_group_tables_by_header_stitches_and_drops_repeated_header():
    t1: list[list[str | None]] = [["Date", "Amt"], ["01/01", "1"]]
    t2: list[list[str | None]] = [["Date", "Amt"], ["02/01", "2"]]  # same header ->
    # grouped, its header dropped
    t3: list[list[str | None]] = [
        ["Other"],
        ["x"],
    ]  # distinct header -> its own candidate
    assert group_tables_by_header([t1, t2, t3]) == [
        [["Date", "Amt"], ["01/01", "1"], ["02/01", "2"]],
        [["Other"], ["x"]],
    ]


# --------------------------------------------------------------------------- #
# INV-1a — blank / duplicate / literal-"Column N" header cells uniquified (D13)
# --------------------------------------------------------------------------- #
def test_INV1a_blank_dup_and_literal_column_header_uniquified():
    raw: list[list[str | None]] = [
        ["", "Amount", "Amount", "Column 1"],
        ["a", "b", "c", "d"],
    ]
    candidate = group_tables_by_header([raw])[0]
    header = candidate[0]
    # blank pos1 -> "Column 1", but that collides with the real "Column 1" at pos4,
    # so it re-suffixes to "Column 1_2"; the first "Amount" is kept, the dup -> pos.
    assert header == ["Column 1_2", "Amount", "Column 3", "Column 1"]
    assert len(set(header)) == len(header), "collision-free"
    # The header is all strings (asserted above); the comprehension only narrows.
    signature_for(
        [cell for cell in header if cell is not None]
    )  # must not raise the duplicate-header ValueError
    assert candidate[1] == ["a", "b", "c", "d"], (
        "data row untouched (header-only rewrite)"
    )


# --------------------------------------------------------------------------- #
# INV-2 — in-memory decrypt (security spine), D4's three legs
# --------------------------------------------------------------------------- #
def test_INV2_encrypted_fixture_decrypts_and_extracts_from_bytes():
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    candidates = PdfImporter().candidate_tables(enc, password="secret")
    assert candidates[0][0] == _PDF_HEADER and len(candidates[0]) == 4


def test_INV2_owner_only_extracts_without_a_password():
    enc = _encrypt(_fixture("single_table.pdf"), user="")  # owner-only
    candidates = PdfImporter().candidate_tables(enc)  # no password supplied (D3)
    assert candidates[0][0] == _PDF_HEADER and len(candidates[0]) == 4


def test_INV2_decrypt_extract_writes_no_file(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    # Redirect BOTH the env var (qpdf's C runtime) and tempfile.tempdir (cached
    # after any prior gettempdir()); snapshot the scratch dir AND the CWD (D4b).
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    cwd = Path.cwd()
    before_scratch, before_cwd = set(scratch.iterdir()), set(cwd.iterdir())
    PdfImporter().candidate_tables(enc, password="secret")
    assert set(scratch.iterdir()) == before_scratch, "decrypt+extract wrote a temp file"
    assert set(cwd.iterdir()) == before_cwd, "decrypt+extract wrote to the CWD"


_WRITE_MODULES = frozenset({"tempfile", "shutil"})
_WRITE_METHODS = frozenset({"write_text", "write_bytes"})
_WRITE_OS_CALLS = frozenset({"open", "write", "replace", "rename"})


def _disk_writes(tree: ast.AST) -> list[str]:
    """Every way the parsed module could write a file, as ``line: what``.

    An ast walk, not a token list: the list it replaces had no ``write_text``,
    ``os.open`` or ``shutil`` and only four spellings of a write mode.
    """
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _WRITE_MODULES:
                    found.append(f"{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in _WRITE_MODULES:
                found.append(f"{node.lineno}: from {node.module} import")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "open":
                mode = node.args[1] if len(node.args) > 1 else None
                for keyword in node.keywords:
                    if keyword.arg == "mode":
                        mode = keyword.value
                # No mode reads; a mode the walk cannot read counts as a write.
                text = (
                    "r"
                    if mode is None
                    else mode.value
                    if isinstance(mode, ast.Constant)
                    else None
                )
                if mode is not None and (
                    not isinstance(text, str) or set(text) & set("wax+")
                ):
                    found.append(f"{node.lineno}: open(..., {ast.unparse(mode)})")
            elif isinstance(func, ast.Attribute):
                if func.attr in _WRITE_METHODS:
                    found.append(f"{node.lineno}: .{func.attr}(...)")
                elif (
                    isinstance(func.value, ast.Name)
                    and func.value.id == "os"
                    and func.attr in _WRITE_OS_CALLS
                ):
                    found.append(f"{node.lineno}: os.{func.attr}(...)")
    return found


def test_INV2_module_has_no_disk_write_token():
    import finbreak.importers.pdf_importer as pdf_module

    tree = ast.parse(Path(pdf_module.__file__).read_text(encoding="utf-8"))
    assert any(
        isinstance(node, ast.FunctionDef) and node.name == "_normalise_to_plaintext"
        for node in ast.walk(tree)
    ), "precondition: the walk must be reading the PDF importer"
    writes = _disk_writes(tree)
    assert not writes, f"disk-write call in the importer: {writes}"


# --------------------------------------------------------------------------- #
# INV-3 — a wrong / absent user password raises the re-prompt signal
# --------------------------------------------------------------------------- #
def test_INV3_absent_password_raises_password_error():
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    with pytest.raises(pikepdf.PasswordError):
        PdfImporter().candidate_tables(enc)


def test_INV3_wrong_password_raises_password_error():
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    with pytest.raises(pikepdf.PasswordError):
        PdfImporter().candidate_tables(enc, password="wrong")


# --------------------------------------------------------------------------- #
# INV-4 — remembered password is opt-in (v5 accessor round-trip; default None)
# --------------------------------------------------------------------------- #
def test_INV4_get_set_pdf_password_round_trip(service):
    accounts = AccountService(service.vault)
    acct = accounts.list_accounts()[0].id
    assert accounts.get_pdf_password(acct) is None, "default: nothing stored"
    accounts.set_pdf_password(acct, "secret")
    assert accounts.get_pdf_password(acct) == "secret"
    accounts.set_pdf_password(acct, None)  # clear
    assert accounts.get_pdf_password(acct) is None


# --------------------------------------------------------------------------- #
# INV-5 — no usable table -> one friendly ValueError (no crash / IndexError)
# --------------------------------------------------------------------------- #
def test_INV5_no_ruled_table_raises_friendly_error():
    with pytest.raises(ValueError, match="couldn't read a table"):
        PdfImporter().candidate_tables(_blank_pdf())


def test_INV5_zero_page_pdf_maps_to_friendly_error_not_indexerror():
    with pytest.raises(ValueError):
        PdfImporter().candidate_tables(_zero_page_pdf())


# --------------------------------------------------------------------------- #
# INV-6 — a multi-table PDF surfaces all candidates; header-only dropped
# --------------------------------------------------------------------------- #
def test_INV6_two_table_returns_both_candidates():
    candidates = PdfImporter().candidate_tables(_fixture("two_table.pdf"))
    assert len(candidates) == 2
    headers = [c[0] for c in candidates]
    assert ["Opening balance", "Closing balance"] in headers
    assert _PDF_HEADER in headers


def test_INV6_header_only_candidate_dropped(monkeypatch):
    # group_tables_by_header keeps a header-only group as a len-1 candidate;
    # candidate_tables must drop it. The extractor is stubbed so the page holds
    # exactly one header-only table beside one real one.
    import pdfplumber

    import finbreak.importers.pdf_importer as pdf_mod

    tables: list[list[list[str | None]]] = [[["A", "B"]], [["C", "D"], ["x", "1"]]]
    assert [len(c) for c in group_tables_by_header(tables)] == [1, 2], (
        "precondition: grouping alone keeps the header-only table"
    )

    class _Page:
        def extract_tables(self) -> list[list[list[str | None]]]:
            return tables

        def close(self) -> None:
            return None

    class _Pdf:
        pages = [_Page()]

        def __enter__(self) -> "_Pdf":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(pdf_mod, "_normalise_to_plaintext", lambda raw, pw: raw)
    monkeypatch.setattr(pdfplumber, "open", lambda *a, **k: _Pdf())
    assert PdfImporter().candidate_tables(b"%PDF-stub") == [[["C", "D"], ["x", "1"]]]


# --------------------------------------------------------------------------- #
# INV-7 — import-wizard PDF round-trip (qtbot, fake PasswordDialog)
# --------------------------------------------------------------------------- #
def _wizard(qtbot, service, acct):
    from finbreak.ui.import_wizard import ImportWizardWidget

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(widget._account_combo.findData(acct))
    return widget


# Whether each scripted prompt was raised as a retry (FIBR-0408), in order.
retried: list[bool] = []


def _patch_dialog(monkeypatch, responses):
    """Replace ``import_wizard.PasswordDialog`` with a scripted fake. Each dialog
    construction pops the next response dict (``password``/``remember``/``accept``);
    returns the list of account-name labels the wizard passed (one per prompt)."""
    from finbreak.ui import import_wizard

    seq = iter(responses)
    shown: list[str] = []
    retried.clear()

    class _Fake(QDialog):
        """Real QDialog stand-in: auto-accepts (with the scripted password/remember)
        or rejects on show(), so the async _on_pdf_password slot runs through
        show_modal's real wiring. A wrong-password re-prompt constructs a fresh
        _Fake (pops the next response), driving the multi-attempt loop (FIBR-0065)."""

        def __init__(self, account_name, parent=None, retry=False):
            super().__init__(parent)
            self._r = next(seq)
            shown.append(account_name)
            retried.append(retry)

        def show(self):
            super().show()
            if self._r.get("accept", True):
                self.accept()
            else:
                self.reject()

        def password(self):
            return self._r.get("password", "")

        def remember(self):
            return self._r.get("remember", False)

    monkeypatch.setattr(import_wizard, "PasswordDialog", _Fake)
    return shown


def test_INV7a_pdf_pick_lands_on_map_step(qtbot, service, tmp_path):
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 1, (
        "PDF -> map step (unlike OFX, not skipped)"
    )


def test_INV7a_content_sniff_routes_misnamed_pdf(qtbot, service, tmp_path):
    path = _write(tmp_path, "statement.bin", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 1, "sniffed %PDF- -> map step"


def test_INV7b_encrypted_prompts_and_wrong_password_reprompts(
    qtbot, service, tmp_path, monkeypatch
):
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    shown = _patch_dialog(monkeypatch, [{"password": "wrong"}, {"password": "secret"}])
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert len(shown) == 2, "a wrong password re-prompted (INV-3)"
    assert widget._stack.currentIndex() == 1, "the correct password then proceeded"
    # FIBR-0408: the re-prompt says the last password failed; the first does not.
    assert retried == [False, True]


def test_INV7b_cancel_abandons_import(qtbot, service, tmp_path, monkeypatch):
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"accept": False}])
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    assert widget._stack.currentIndex() == 0, "Cancel abandons cleanly (stays on pick)"
    assert widget._error.text() == ""


def _shell(qtbot, service) -> MainWindow:
    """An unlocked MainWindow past routing (mirrors the statements suite helper)."""
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()
    return window


def test_INV2_lock_during_pdf_password_prompt_destroys_wizard_no_crash(
    qtbot, service, tmp_path
):
    """FIBR-0065 INV-2 — the one guard-less path: an idle auto-lock while the PDF
    password prompt is open. A **real** (parented) PasswordDialog is shown via
    show_modal; firing the real auto-lock must destroy the wizard **and** the open
    dialog with no exception (the accept slot never fires — the H-B crash class)."""
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    window = _shell(qtbot, service)
    window._action_import.trigger()
    wizard = window._live
    assert isinstance(wizard, ImportWizardWidget)
    wizard._account_combo.setCurrentIndex(
        wizard._account_combo.findData(_acct(service))
    )
    wizard._select_file(str(path))  # locked PDF -> a real PasswordDialog is shown

    dialog = wizard.findChild(PasswordDialog)
    assert dialog is not None and shiboken6.isValid(dialog), "the prompt is open"

    service._on_idle_timeout()  # auto-lock while the guard-less prompt is open
    _pump_deferred_delete()

    assert not shiboken6.isValid(wizard), "the wizard is destroyed on lock"
    assert not shiboken6.isValid(dialog), "the open password dialog is destroyed too"
    stack = window.centralWidget()
    assert isinstance(stack, QStackedWidget)
    page = stack.currentWidget()
    assert page is not None
    assert page.objectName() == "placeholder_locked"


# --------------------------------------------------------------------------- #
# FIBR-0104 — reading a PDF happens off the UI thread
# --------------------------------------------------------------------------- #
def _held_reader(monkeypatch) -> tuple[threading.Event, list[threading.Thread]]:
    """Hold the generic table extractor until the returned event is set, and
    record which thread ran it. On the UI thread the hold would freeze the test
    itself, so it gives up after two seconds and fails loudly instead."""
    gate = threading.Event()
    seen: list[threading.Thread] = []
    real = PdfImporter.tables_in

    def held(self, pdf):
        seen.append(threading.current_thread())
        if not gate.wait(2):
            raise AssertionError("the PDF read held the UI thread")
        return real(self, pdf)

    monkeypatch.setattr(PdfImporter, "tables_in", held)
    return gate, seen


def test_FIBR0104_reading_a_pdf_leaves_the_window_live(
    qtbot, service, tmp_path, monkeypatch
):
    gate, seen = _held_reader(monkeypatch)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))  # returns while the read is still held
    qtbot.waitUntil(lambda: bool(seen))
    assert seen[0] is not threading.main_thread()
    assert not widget._reading.isHidden(), "the user is told the file is being read"
    assert not widget._pick_button.isEnabled(), "no second file mid-read"
    gate.set()
    qtbot.waitUntil(lambda: widget._stack.currentIndex() == 1)
    assert widget._reading.isHidden()
    assert widget._pick_button.isEnabled()


def test_FIBR0104_a_lock_mid_read_drops_the_result_without_a_crash(
    qtbot, service, tmp_path, monkeypatch
):
    """An idle auto-lock destroys the wizard while its read is running. The
    thread must outlive the wizard (destroying a running QThread aborts the
    process), stay where the exit path waits for it, and deliver nothing."""
    from finbreak.ui._worker import _DETACHED_WORKERS

    gate, seen = _held_reader(monkeypatch)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    window = _shell(qtbot, service)
    window._action_import.trigger()
    wizard = window._live
    assert isinstance(wizard, ImportWizardWidget)
    wizard._account_combo.setCurrentIndex(
        wizard._account_combo.findData(_acct(service))
    )
    wizard._select_file(str(path))
    qtbot.waitUntil(lambda: bool(seen))
    worker = wizard._pdf_worker
    assert worker is not None
    try:
        service._on_idle_timeout()
        _pump_deferred_delete()
        assert not shiboken6.isValid(wizard), "the wizard is destroyed on lock"
        assert worker.isRunning(), "the read outlived the wizard"
        assert worker in _DETACHED_WORKERS, "app exit waits for it"
    finally:
        gate.set()
        assert worker.wait(10_000)
    qtbot.wait(50)  # deliver anything the worker queued
    stack = window.centralWidget()
    assert isinstance(stack, QStackedWidget)
    page = stack.currentWidget()
    assert page is not None
    assert page.objectName() == "placeholder_locked"


def test_FIBR0104_the_lock_hook_cuts_off_a_read_still_running(
    qtbot, service, tmp_path, monkeypatch
):
    """A lock's ``deleteLater`` can be held back while a nested modal loop runs
    (FIBR-0216), so the wizard can outlive the lock. ``clear_rows`` runs at lock
    time, and after it the read must hand over no statement rows."""
    gate, seen = _held_reader(monkeypatch)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    qtbot.waitUntil(lambda: bool(seen))
    worker = widget._pdf_worker
    widget.clear_rows()
    gate.set()
    assert worker.wait(10_000)
    qtbot.wait(50)  # deliver anything the worker queued
    assert widget._pdf_candidates == []
    assert widget._stack.currentIndex() == 0


def test_FIBR0104_a_result_already_queued_at_lock_time_is_dropped(
    qtbot, service, tmp_path, monkeypatch
):
    """A read that finished just before the lock has already queued its
    result. That result must not fill the locked wizard with statement rows."""
    gate, seen = _held_reader(monkeypatch)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    qtbot.waitUntil(lambda: bool(seen))
    worker = widget._pdf_worker
    gate.set()
    assert worker.wait(10_000)  # emitted and queued; no event loop has run since
    widget.clear_rows()
    qtbot.wait(50)  # deliver the queued result
    assert widget._pdf_candidates == []
    assert widget._stack.currentIndex() == 0


def test_FIBR0104_the_account_cannot_change_mid_read(
    qtbot, service, tmp_path, monkeypatch
):
    """The destination is taken from the account picker when the file is
    picked. Changing the picker mid-read would be silently ignored, so it is
    disabled until the read ends."""
    gate, seen = _held_reader(monkeypatch)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    qtbot.waitUntil(lambda: bool(seen))
    assert not widget._account_combo.isEnabled()
    gate.set()
    wait_for_pdf_read(qtbot, widget)
    assert widget._account_combo.isEnabled()


def test_FIBR0104_a_lock_inside_the_standard_bank_preview_stays_silent(
    qtbot, service, monkeypatch
):
    """A vault-locked error is the lock, not a bad statement: it must not put
    an error message on the wizard."""
    from finbreak.errors import VaultLockedError
    from finbreak.importers.base import ParseResult

    widget = _wizard(qtbot, service, _acct(service))

    def locked(_result):
        raise VaultLockedError("the vault is locked")

    monkeypatch.setattr(widget, "_apply_account_match", locked)
    widget._on_pdf_read(ParseResult([], [], None, None))
    assert widget._error.text() == ""


def test_FIBR0104_a_wizard_destroyed_mid_read_without_a_lock_hears_nothing(
    qtbot, service, tmp_path, monkeypatch
):
    """Not every teardown goes through ``clear_rows`` (closing the main window
    destroys its children directly). The result must still reach no slot of
    the dead wizard; pytest-qt fails the test on an exception raised in one."""
    from PySide6.QtWidgets import QWidget

    gate, seen = _held_reader(monkeypatch)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    holder = QWidget()
    qtbot.addWidget(holder)
    wizard = _wizard(qtbot, service, _acct(service))
    wizard.setParent(holder)
    wizard._select_file(str(path))
    qtbot.waitUntil(lambda: bool(seen))
    worker = wizard._pdf_worker
    try:
        wizard.deleteLater()
        _pump_deferred_delete()
        assert not shiboken6.isValid(wizard)
    finally:
        gate.set()
        assert worker.wait(10_000)
    qtbot.wait(50)  # deliver anything the worker queued


def test_INV7c_multi_table_chooser_default_largest_and_switch_repopulates(
    qtbot, service, tmp_path
):
    path = _write(tmp_path, "two.pdf", _fixture("two_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert not widget._pdf_table_combo.isHidden(), "chooser shown for >1 table"
    assert widget._pdf_table_combo.count() == 2
    # candidates preserve first-occurrence order: 0=summary, 1=transactions.
    assert widget._pdf_candidates[0][0] == ["Opening balance", "Closing balance"]
    assert widget._pdf_candidates[1][0] == _PDF_HEADER
    assert widget._pdf_table_combo.currentData() == 1, (
        "default = largest (transactions)"
    )
    assert widget._column_combos["date"].findData("Date") >= 0
    widget._pdf_table_combo.setCurrentIndex(0)  # switch to the summary table
    assert widget._column_combos["date"].findData("Opening balance") >= 0
    assert widget._column_combos["date"].findData("Date") < 0


def test_INV7d_single_table_profile_match_jumps_to_preview(qtbot, service, tmp_path):
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 2, "single candidate + profile -> preview"
    assert widget._preview_table.rowCount() == 3


def test_INV7d_multi_table_profile_match_stays_on_map(qtbot, service, tmp_path):
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    path = _write(tmp_path, "two.pdf", _fixture("two_table.pdf"))
    widget = _wizard(qtbot, service, _acct(service))
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 1, ">1 candidate always shows the map step"
    assert not widget._pdf_table_combo.isHidden()
    # the profile pre-filled the combos for the default (transactions) table
    assert widget._column_combos["date"].currentData() == "Date"
    assert widget._column_combos["debit"].currentData() == "Money Out"


def test_INV7e_import_inserts_rows_and_reimport_adds_zero(qtbot, service, tmp_path):
    acct, conn = _acct(service), service.vault.connection
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    path = _write(tmp_path, "stmt.pdf", _fixture("single_table.pdf"))
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._import_button.isEnabled()
    widget._import_button.click()
    assert TransactionRepository(conn).count_for_account(acct) == 3
    assert len(StatementPeriodRepository(conn).list_for_account(acct)) == 1

    widget2 = _wizard(qtbot, service, acct)
    widget2._select_file(str(path))
    import_again(widget2)  # the same file again: FIBR-0088's question first
    wait_for_pdf_read(qtbot, widget2)
    assert widget2._preview.new_count == 0, "same statement -> all duplicate"
    widget2._import_button.click()
    assert TransactionRepository(conn).count_for_account(acct) == 3, "no new rows"


def test_INV7f_remembered_password_auto_applies_no_prompt(
    qtbot, service, tmp_path, monkeypatch
):
    acct = _acct(service)
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])
    first = _wizard(qtbot, service, acct)
    first._select_file(str(path))
    wait_for_pdf_read(qtbot, first)
    first._import_button.click()  # saved when the import completes (FIBR-0465)
    assert AccountService(service.vault).get_pdf_password(acct) == "secret", "stored"

    # second import: the dialog must not be constructed at all (auto-applied).
    from finbreak.ui import import_wizard

    class _NoDialog:
        def __init__(self, *a, **k):
            raise AssertionError("dialog shown despite a remembered password")

    monkeypatch.setattr(import_wizard, "PasswordDialog", _NoDialog)
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    import_again(widget)  # the same file again: FIBR-0088's question first
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 2, "reached the preview with no prompt"


def test_INV7f_stored_password_that_fails_falls_back_to_prompt(
    qtbot, service, tmp_path, monkeypatch
):
    acct = _acct(service)
    AccountService(service.vault).set_pdf_password(acct, "stale")
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    shown = _patch_dialog(monkeypatch, [{"password": "secret"}])
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert len(shown) == 1, "a stale stored password falls back to the prompt (INV-3)"
    assert widget._stack.currentIndex() == 1


def test_INV4_unencrypted_pdf_never_consults_stored_password(
    qtbot, service, tmp_path, monkeypatch
):
    # INV-4: an unencrypted PDF (no PasswordError) must NOT consult a stored
    # password — the first candidate_tables(None) succeeds before any stored
    # lookup — and must not overwrite it. No dialog is shown.
    acct = _acct(service)
    AccountService(service.vault).set_pdf_password(acct, "unrelated-stored-pw")
    path = _write(tmp_path, "plain.pdf", _fixture("single_table.pdf"))  # unencrypted
    from finbreak.ui import import_wizard

    class _NoDialog:
        def __init__(self, *a, **k):
            raise AssertionError("dialog shown for an unencrypted PDF")

    monkeypatch.setattr(import_wizard, "PasswordDialog", _NoDialog)
    widget = _wizard(qtbot, service, acct)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 1, "unencrypted -> map step, no prompt"
    assert (
        AccountService(service.vault).get_pdf_password(acct) == "unrelated-stored-pw"
    ), "the stored password is neither consulted nor overwritten"


def test_FIBR0057_remembered_pdf_password_follows_a_retarget(
    qtbot, service, tmp_path, monkeypatch
):
    # A locked PDF is decrypted under the provisional (file-select) account, so
    # "remember" persists there (INV-7f). If the user then corrects the
    # destination on the preview step, the remembered password must also serve
    # the account the rows land on — else the auto-apply is defeated in exactly
    # the mis-link case FIBR-0057 exists to fix.
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    credit = accounts.add_account("Credit Card acct", "credit_card").id
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 2, "profile + single table -> preview"
    assert accounts.get_pdf_password(current) is None, "nothing saved before commit"

    # The user corrects the destination to Credit Card, then imports.
    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(credit)
    )
    widget._import_button.click()
    assert accounts.get_pdf_password(credit) == "secret", (
        "the remembered password follows the corrected destination account"
    )


def test_FIBR0249_retarget_MOVES_the_password_off_the_provisional_account(
    qtbot, service, tmp_path, monkeypatch
):
    """FIBR-0249: the carry COPIED, so a statement password stayed permanently on
    an unrelated account. The provisional account is whichever the pick step
    happened to show — since FIBR-0086 auto-detect, routinely not the
    destination — so this is a credential filed against the wrong record, in a
    money app, on a public-repo project that cares about exactly that."""
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    credit = accounts.add_account("Credit Card acct", "credit_card").id
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert accounts.get_pdf_password(current) is None, (
        "nothing is saved before commit, because the destination is not known "
        "until then (FIBR-0465)"
    )

    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(credit)
    )
    widget._import_button.click()

    assert accounts.get_pdf_password(credit) == "secret", "lands on the destination"
    assert accounts.get_pdf_password(current) is None, (
        "and is REMOVED from the provisional account, which never had a password "
        "of its own — a copy leaves this statement's password on an unrelated one"
    )


def test_FIBR0249_a_password_the_provisional_account_already_had_is_restored(
    qtbot, service, tmp_path, monkeypatch
):
    """The half a plain move would break, and the reason the original code copied.

    If the provisional account already had its own remembered password, that one
    is genuinely its own — a failed auto-try is exactly what leads to the manual
    prompt. The old code kept it by never removing anything, which is why the
    wrong-account copy survived. This remembers the prior value instead of
    guessing, so the move restores it rather than destroying it.
    """
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    credit = accounts.add_account("Credit Card acct", "credit_card").id
    accounts.set_pdf_password(current, "its-own-one")
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    # The stored "its-own-one" is auto-tried first, fails, and the user is
    # prompted — the exact sequence the original docstring described.
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(credit)
    )
    widget._import_button.click()

    assert accounts.get_pdf_password(credit) == "secret", "destination gets this one"
    assert accounts.get_pdf_password(current) == "its-own-one", (
        "the provisional account's OWN password is restored, not left overwritten "
        "with a password belonging to a different account"
    )


def test_FIBR0274_a_remembered_password_replaces_the_destinations_failed_one(
    qtbot, service, tmp_path, monkeypatch
):
    """The destination kept its own password, which had just failed on this
    statement, so the one the user asked to remember was kept nowhere and the
    next import asked again (user decision 2026-11-04: replace it)."""
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    credit = accounts.add_account("Credit Card acct", "credit_card").id
    accounts.set_pdf_password(credit, "old-one")
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(credit)
    )
    widget._import_button.click()

    assert accounts.get_pdf_password(credit) == "secret"
    assert accounts.get_pdf_password(current) is None


def test_FIBR0274_a_password_remembered_on_another_account_opens_the_pdf(
    qtbot, service, tmp_path, monkeypatch
):
    """FIBR-0249 moves a remembered password onto the account the rows land on,
    but the next import looked only at the account picked first, so the user
    was asked again every month. Every stored password is the user's own."""
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    credit = accounts.add_account("Credit Card acct", "credit_card").id
    accounts.set_pdf_password(credit, "secret")
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    shown = _patch_dialog(monkeypatch, [{"password": "secret"}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)

    assert shown == [], "prompted although a stored password opens the file"
    assert widget._stack.currentIndex() == 1
    assert accounts.get_pdf_password(current) is None, "nothing new stored"
    assert accounts.get_pdf_password(credit) == "secret"


def test_FIBR0274_each_stored_password_is_tried_once_pick_step_first(
    qtbot, service, tmp_path, monkeypatch
):
    """FIBR-0009 INV-4 as restated: each stored password at most once per
    import, the pick-step account's first, and a wrong one re-prompts."""
    accounts = AccountService(service.vault)
    other = accounts.add_account("Other acct", "current").id
    credit = accounts.add_account("Credit Card acct", "credit_card").id
    picked = accounts.add_account("Picked acct", "current").id
    accounts.set_pdf_password(other, "wrong-1")
    accounts.set_pdf_password(credit, "wrong-0")  # the picked one's, again
    accounts.set_pdf_password(picked, "wrong-0")
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    shown = _patch_dialog(monkeypatch, [{"password": "secret"}])
    tried: list[str | None] = []
    real = PdfImporter.decrypt_to_plaintext

    def _spy(data: bytes, password: str | None) -> bytes:
        tried.append(password)
        return real(data, password)

    monkeypatch.setattr(PdfImporter, "decrypt_to_plaintext", staticmethod(_spy))

    widget = _wizard(qtbot, service, picked)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)

    assert tried == [None, "wrong-0", "wrong-1", "secret"], tried
    assert len(shown) == 1 and retried == [False]
    assert widget._stack.currentIndex() == 1


# --------------------------------------------------------------------------- #
# INV-8 — v4->v5 migration + credential hygiene
# --------------------------------------------------------------------------- #
def test_INV8_v4_upgrades_to_latest_adds_nullable_column(paths):
    # A v4 vault now migrates through v5 (PDF password), v6 (statement provenance)
    # and v7 (category link), so run_migrations lands it at 9 — but the v4->v5
    # column-add coverage is intact: statement_pdf_password still exists after the walk.
    vault_path, sidecar_path = paths
    salt = os.urandom(SALT_LEN)
    build_v4_vault(vault_path, sidecar_path, salt, [("2026-03-01", -1250, "Coffee")])
    conn = keyed_connection(vault_path, salt)
    run_migrations(conn)  # v4 -> latest
    assert (
        conn.execute("SELECT version FROM schema_version").fetchone()[0]
        == LATEST_SCHEMA_VERSION
    )
    cols = [r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()]
    assert "statement_pdf_password" in cols
    row = conn.execute("SELECT statement_pdf_password FROM accounts").fetchone()
    assert row[0] is None, "nullable, defaults to NULL"
    conn.close()


def test_INV8_idempotent_at_latest(paths):
    vault_path, sidecar_path = paths
    salt = os.urandom(SALT_LEN)
    build_v4_vault(vault_path, sidecar_path, salt, [])
    conn = keyed_connection(vault_path, salt)
    run_migrations(conn)  # v4 -> latest
    run_migrations(conn)  # re-run: no-op at latest
    assert (
        conn.execute("SELECT version FROM schema_version").fetchone()[0]
        == LATEST_SCHEMA_VERSION
    )
    conn.close()


def test_INV8_first_run_vault_is_latest(service):
    version = service.vault.connection.execute(
        "SELECT version FROM schema_version"
    ).fetchone()[0]
    assert version == LATEST_SCHEMA_VERSION


def test_INV8_v5_upgrades_to_latest_adds_provenance_column(paths):
    # The v5->v6 provenance-column coverage (FIBR-0052 INV-13a): a v5 vault walks to
    # v7 and, along the way at v5->v6, gains the nullable
    # transactions.statement_period_id provenance column.
    vault_path, sidecar_path = paths
    salt = os.urandom(SALT_LEN)
    build_v5_vault(vault_path, sidecar_path, salt, [("2026-03-01", -1250, "Coffee")])
    conn = keyed_connection(vault_path, salt)
    run_migrations(conn)  # v5 -> latest
    assert (
        conn.execute("SELECT version FROM schema_version").fetchone()[0]
        == LATEST_SCHEMA_VERSION
    )
    cols = [r[1] for r in conn.execute("PRAGMA table_info(transactions)").fetchall()]
    assert "statement_period_id" in cols
    row = conn.execute("SELECT statement_period_id FROM transactions").fetchone()
    assert row[0] is None, "nullable, defaults to NULL for a pre-v6 row with no period"
    conn.close()


def test_INV8_password_not_on_account_object(service):
    account = AccountService(service.vault).list_accounts()[0]
    assert not hasattr(account, "statement_pdf_password"), "credential hygiene (D6)"


# --------------------------------------------------------------------------- #
# INV-9 — PDF is resource-bounded; cell text is inert
# --------------------------------------------------------------------------- #
def test_INV9_too_many_pages_refused(monkeypatch):
    import finbreak.importers.pdf_importer as pdf_mod

    monkeypatch.setattr(pdf_mod, "_MAX_PDF_PAGES", 1)
    with pytest.raises(ValueError):
        PdfImporter().candidate_tables(_fixture("two_page_repeated_header.pdf"))


def test_INV9_too_many_rows_refused(monkeypatch):
    import finbreak.importers.pdf_importer as pdf_mod

    monkeypatch.setattr(pdf_mod, "_MAX_PDF_ROWS", 2)  # single_table has 3 data rows
    with pytest.raises(ValueError):
        PdfImporter().candidate_tables(_fixture("single_table.pdf"))


def test_INV9_caps_are_the_documented_constants():
    assert _MAX_PDF_PAGES == 500
    assert _MAX_PDF_ROWS == 100_000


def test_INV9_formula_cell_stored_inert(service):
    table: list[list[str | None]] = [
        list(_PDF_HEADER),
        ["01/03/2026", "=cmd|'/c calc'!A1", "12.50", ""],
    ]
    text = table_to_text(table)
    preview = ImportService(service.vault).preview(text, _PDF_MAPPING, _acct(service))
    assert [d.description for d in preview.drafts] == ["=cmd|'/c calc'!A1"], "inert str"


# --------------------------------------------------------------------------- #
# INV-10 — PDF feeds the same write pipeline (dedup + atomic period)
# --------------------------------------------------------------------------- #
def test_INV10_pdf_import_then_reimport_adds_zero(service):
    acct, conn = _acct(service), service.vault.connection
    imp = ImportService(service.vault)
    text = table_to_text(
        PdfImporter().candidate_tables(_fixture("single_table.pdf"))[0]
    )
    p1 = imp.preview(text, _PDF_MAPPING, acct)
    assert p1.period_start is not None and p1.period_end is not None
    imp.commit_import(p1, p1.period_start, p1.period_end, "stmt.pdf")
    assert TransactionRepository(conn).count_for_account(acct) == 3
    p2 = imp.preview(text, _PDF_MAPPING, acct)
    assert p2.new_count == 0
    assert p2.period_start is not None and p2.period_end is not None
    imp.commit_import(p2, p2.period_start, p2.period_end, "stmt.pdf")
    assert TransactionRepository(conn).count_for_account(acct) == 3
    assert len(StatementPeriodRepository(conn).list_for_account(acct)) == 1


# --------------------------------------------------------------------------- #
# INV-11 — no secret logged / in an exception message / on the wizard
# --------------------------------------------------------------------------- #
def test_INV11_password_never_logged(service, caplog):
    # Scope capture to our own package: the leak INV-11 guards is *our* code
    # logging the secret. pikepdf consumes the password (C) before pdfminer ever
    # sees plaintext, so the third-party libs never receive it — and their DEBUG
    # stream would otherwise flood the assertion with megabytes of PDF operators.
    enc = _encrypt(_fixture("single_table.pdf"), user="sentinel-pw-42")
    with caplog.at_level(logging.DEBUG, logger="finbreak"):
        PdfImporter().candidate_tables(enc, password="sentinel-pw-42")
        AccountService(service.vault).set_pdf_password(_acct(service), "sentinel-pw-42")
    assert "sentinel-pw-42" not in caplog.text


def test_INV11_password_not_in_exception_message():
    enc = _encrypt(_fixture("single_table.pdf"), user="sentinel-pw-42")
    try:
        PdfImporter().candidate_tables(enc, password="wrong-guess")
    except pikepdf.PasswordError as exc:
        assert "sentinel-pw-42" not in str(exc)
        assert "wrong-guess" not in str(exc)
    else:
        raise AssertionError("expected a PasswordError")


def test_INV11_wizard_defines_no_password_attribute():
    # Credential-hygiene backstop (FIBR-0009 INV-11): the one password the
    # wizard may hold is `_remember_pw`, until commit (FIBR-0465). Only an
    # assignment creates an attribute, so methods such as
    # `_prompt_pdf_password` are not matched. "pw" is matched too: an earlier
    # holder dodged this check by that spelling.
    import finbreak.ui.import_wizard as wizard_module

    src = Path(wizard_module.__file__).read_text(encoding="utf-8")
    assigned = r"self\.(_\w*(?:password|pw))\b(?:\s*:[^=\n]+)?\s*=(?!=)"
    holders = set(re.findall(assigned, src))
    assert holders == {"_remember_pw"}, holders


def test_candidate_tables_maps_pdf_parse_error_to_value_error(monkeypatch):
    """A PDF pikepdf can open but pdfplumber/pdfminer can't parse must fail as a
    friendly ValueError, not an unhandled non-ValueError crash. (indie-review H-D)"""
    import pdfplumber
    from pdfplumber.utils.exceptions import PdfminerException

    import finbreak.importers.pdf_importer as pdf_mod

    monkeypatch.setattr(pdf_mod, "_normalise_to_plaintext", lambda raw, pw: raw)

    def boom(*args, **kwargs):
        raise PdfminerException("bad content stream")

    monkeypatch.setattr(pdfplumber, "open", boom)
    with pytest.raises(ValueError):
        PdfImporter().candidate_tables(b"whatever")


# --------------------------------------------------------------------------- #
# FIBR-0321 — every exit gives the provisional account its password back
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "own", ["the accounts own password", None], ids=["own", "none"]
)
@pytest.mark.parametrize("step", ["preview", "map"])
def test_FIBR0321_cancelling_restores_the_provisional_accounts_own_password(
    qtbot, service, tmp_path, monkeypatch, step, own
):
    """The restore ran only after a SUCCESSFUL commit. Cancel, and ours stayed
    on the provisional account with that account's own password discarded — a
    credential filed against the wrong record, and a real one destroyed.

    FIBR-0465 removed the early write, so there is nothing left to undo;
    this now checks the account ends as it began.

    FIBR-0389 B5: this emitted ``done`` instead of clicking a Cancel, and never
    reached the map step's Cancel (which is not wired straight to ``done``) or
    an account with no password of its own, where the restore is to NONE.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QPushButton

    from finbreak.ui.import_wizard import _STEP_MAP, _STEP_PREVIEW

    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    accounts.set_pdf_password(current, own)
    if step == "preview":  # a matched layout goes straight to Preview
        ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert accounts.get_pdf_password(current) == own, (
        "nothing is saved before commit (FIBR-0465)"
    )
    page_index = _STEP_PREVIEW if step == "preview" else _STEP_MAP
    assert widget._stack.currentIndex() == page_index, "precondition: that step"
    cancel = next(
        b
        for b in widget._stack.widget(page_index).findChildren(QPushButton)
        if b.text() == "Cancel"
    )
    qtbot.mouseClick(cancel, Qt.MouseButton.LeftButton)

    assert accounts.get_pdf_password(current) == own, (
        "cancelling left this statement's password on the provisional account "
        "instead of what the account held before.\n"
        f"  actual:   {accounts.get_pdf_password(current)!r}"
    )


def test_FIBR0321_a_password_is_not_carried_to_the_next_file_picked(
    qtbot, service, tmp_path, monkeypatch
):
    """Remember was ticked for a locked statement the user then left for
    another file: importing that one must not save the first file's password."""
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    accounts.set_pdf_password(current, "the accounts own password")
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    locked = _write(tmp_path, "locked.pdf", enc)
    plain = _write(tmp_path, "plain.pdf", _fixture("single_table.pdf"))
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(locked))
    wait_for_pdf_read(qtbot, widget)
    assert widget._remember_pw == "secret", "precondition: held for a commit"

    widget._select_file(str(plain))  # the user changes their mind about the file
    wait_for_pdf_read(qtbot, widget)
    assert widget._import_button.isEnabled(), "precondition: ready to import"
    widget._import_button.click()

    assert accounts.get_pdf_password(current) == "the accounts own password", (
        "importing the second file saved the first file's password on the account"
    )


def test_FIBR0321_a_completed_import_still_carries_and_does_not_double_settle(
    qtbot, service, tmp_path, monkeypatch
):
    """The success path must be unchanged: the password still MOVES to the
    account the rows landed on (FIBR-0249), and the release that now runs on
    `done` must not then undo the carry — `done` is emitted right after a
    successful commit too.
    """
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    credit = accounts.add_account("Credit Card acct", "credit_card").id
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(credit)
    )
    widget._import_button.click()  # commits, carries, then emits done

    assert accounts.get_pdf_password(credit) == "secret", (
        "the carry to the committed account was undone by the release running "
        "on the same `done` the commit emits"
    )
    assert accounts.get_pdf_password(current) is None, (
        "and the provisional account, which had no password of its own, keeps none"
    )


def test_FIBR0321_remembering_without_retargeting_keeps_the_password(
    qtbot, service, tmp_path, monkeypatch
):
    """The ordinary case, and the one the settle-and-clear protects.

    With no re-target the carry has nothing to move and returns early. If it
    returns WITHOUT clearing the record, the release that now runs on the same
    `done` restores the account to what it held before the import -- nothing --
    so ticking Remember on a straightforward import would silently forget the
    password. Found by mutation_probe: the other legs all re-target, and on
    that path the extra restore is idempotent and invisible.
    """
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    widget._import_button.click()  # same account throughout — no re-target

    assert accounts.get_pdf_password(current) == "secret", (
        "INV-7f: the user ticked Remember and imported to the account it was "
        "stored against, and the password is gone.\n"
        f"  actual:   {accounts.get_pdf_password(current)!r}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0465 — a remembered password is written only when the import commits
# --------------------------------------------------------------------------- #
def test_FIBR0465_an_auto_lock_before_commit_leaves_the_account_untouched(
    qtbot, service, tmp_path, monkeypatch
):
    """The exit FIBR-0321 said it could not repair. An idle auto-lock clears
    the wizard and destroys it without `done`, so an early write to the
    pick-step account was never undone, and that account's own password was
    lost. Writing only at commit leaves nothing to undo."""
    accounts = AccountService(service.vault)
    current = accounts.add_account("Current acct", "current").id
    accounts.set_pdf_password(current, "its-own-one")
    ImportService(service.vault).save_profile("bank", _PDF_HEADER, _PDF_MAPPING)
    enc = _encrypt(_fixture("single_table.pdf"), user="secret")
    path = _write(tmp_path, "locked.pdf", enc)
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(path))
    wait_for_pdf_read(qtbot, widget)
    assert widget._stack.currentIndex() == 2, "precondition: on the preview step"

    widget.clear_rows()  # what the shell does at lock time (FIBR-0322)

    assert accounts.get_pdf_password(current) == "its-own-one", (
        "a lock before commit left this statement's password on the pick-step "
        "account in place of its own.\n"
        f"  actual:   {accounts.get_pdf_password(current)!r}"
    )


def test_FIBR0465_starting_a_batch_drops_the_held_password(
    qtbot, service, tmp_path, monkeypatch
):
    """INV-11: the held password ends when the wizard moves to another file.
    A locked PDF that decrypts and is then refused leaves the wizard on the
    pick step; a single-file pick dropped the password, a 2+-file pick kept it
    for the whole batch. The attribute is asserted because holding it in memory
    is the whole defect: it is never written anywhere."""
    current = AccountService(service.vault).add_account("Current acct", "current").id
    blank = pikepdf.new()
    blank.add_blank_page()
    out = io.BytesIO()
    blank.save(out)
    locked = _write(tmp_path, "no_table.pdf", _encrypt(out.getvalue(), user="secret"))
    first = _write(tmp_path, "a.csv", b"Date,Amount\n2026-01-01,1.00\n")
    second = _write(tmp_path, "b.csv", b"Date,Amount\n2026-01-02,2.00\n")
    _patch_dialog(monkeypatch, [{"password": "secret", "remember": True}])

    widget = _wizard(qtbot, service, current)
    widget._select_file(str(locked))
    wait_for_pdf_read(qtbot, widget)
    assert widget._error.text(), "precondition: the read ended in a refusal"
    assert widget._remember_pw == "secret", "precondition: held after the decrypt"
    assert widget._stack.currentIndex() == 0, "precondition: refused, on the pick step"

    widget._select_files([str(first), str(second)])

    assert widget._remember_pw is None, (
        "a batch started after a refused locked PDF still holds that file's password"
    )


# --------------------------------------------------------------------------- #
# FIBR-0405 — a compression bomb is refused before anything inflates it
# --------------------------------------------------------------------------- #
def _pdf_with_page_content(inflated_mb: int, *, ascii85: bool) -> bytes:
    import base64
    import zlib

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    packed = zlib.compress(b" " * (inflated_mb * 1024 * 1024), 9)
    if ascii85:
        stream = pikepdf.Stream(pdf, base64.a85encode(packed) + b"~>")
        stream.Filter = pikepdf.Array(
            [pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode]
        )
    else:
        stream = pikepdf.Stream(pdf, packed)
        stream.Filter = pikepdf.Name.FlateDecode
    pdf.pages[0].Contents = pdf.make_indirect(stream)
    out = io.BytesIO()
    pdf.save(
        out,
        compress_streams=False,
        stream_decode_level=pikepdf.StreamDecodeLevel.none,
    )
    return out.getvalue()


@pytest.mark.parametrize("ascii85", [False, True], ids=["flate", "ascii85-flate"])
def test_FIBR0405_a_compression_bomb_is_refused(ascii85):
    """Nothing bounded the INFLATED size: a 255 KB file whose page content
    inflates to 256 MB took the import to ~560 MB resident (measured
    2026-09-29), and the 16 MiB input cap allows ~16 GB. The normaliser every
    PDF path goes through now refuses past a decoded-size budget."""
    from finbreak.importers.pdf_importer import PdfImporter

    bomb = _pdf_with_page_content(80, ascii85=ascii85)
    assert len(bomb) < 1024 * 1024, "precondition: the bomb itself is small"
    with pytest.raises(ValueError, match="CSV or OFX"):
        PdfImporter.decrypt_to_plaintext(bomb)


def test_FIBR0405_an_ordinary_sized_pdf_still_opens():
    from finbreak.importers.pdf_importer import PdfImporter

    PdfImporter.decrypt_to_plaintext(_pdf_with_page_content(4, ascii85=True))


def test_FIBR0405_a_stream_that_will_not_decode_is_not_a_crash():
    """The bomb check measures streams by decoding them. One that will not
    decode must not escape as ``zlib.error``, which the wizard does not catch;
    it is left to the table reader's own friendly boundary."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    stream = pikepdf.Stream(pdf, b"this is not deflate data")
    stream.Filter = pikepdf.Name.FlateDecode
    pdf.pages[0].Contents = pdf.make_indirect(stream)
    out = io.BytesIO()
    pdf.save(
        out, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none
    )

    try:
        PdfImporter.decrypt_to_plaintext(out.getvalue())
    except ValueError:
        pass  # a friendly refusal is fine; an uncaught zlib.error is not


class _LibraryFault:
    """A pdfplumber stand-in whose pages raise the library's own ValueError."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    @property
    def pages(self):
        raise ValueError("pdfminer internal: bad xref entry at offset 1234")


@pytest.mark.parametrize("importer", ["generic", "standard_bank"])
def test_FIBR0405_a_library_value_error_is_not_shown_raw(monkeypatch, importer):
    """``except ValueError: raise`` meant to pass OUR page-cap message through,
    and passed the PDF library's internal ValueErrors through with it."""
    import pdfplumber

    from finbreak.importers.pdf_importer import PdfImporter
    from finbreak.importers.standard_bank import StandardBankImporter

    monkeypatch.setattr(pdfplumber, "open", lambda *_a, **_k: _LibraryFault())
    pdf = _pdf_with_page_content(1, ascii85=False)
    with pytest.raises(ValueError) as excinfo:
        if importer == "generic":
            PdfImporter().candidate_tables(pdf)
        else:
            StandardBankImporter().parse(pdf, 2)
    assert "pdfminer internal" not in str(excinfo.value)
    assert "CSV or OFX" in str(excinfo.value)


def _pdf_with_a_bad_rotate() -> bytes:
    """One page whose ``/Rotate`` is a name, not a number: pdfplumber raises a
    raw ``TypeError`` each time it builds that page."""
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Rotate"] = pikepdf.Name("/X")
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


@pytest.mark.parametrize("route", ["read_pdf", "generic", "standard_bank"])
def test_FIBR0470_a_page_that_breaks_closing_still_fails_friendly(route):
    """Closing a pdfplumber document builds its pages again. A refusal that
    closed the document outside the untrusted-PDF boundary let that rebuild's
    raw ``TypeError`` replace the friendly ``ValueError``, and the wizard's and
    the batch's error nets catch neither (FIBR-0470 review)."""
    from finbreak.importers.standard_bank import StandardBankImporter
    from finbreak.services.import_ import read_pdf

    pdf = _pdf_with_a_bad_rotate()
    with pytest.raises(ValueError, match="CSV or OFX"):
        if route == "read_pdf":
            read_pdf(pdf, 2)
        elif route == "generic":
            PdfImporter().candidate_tables(pdf)
        else:
            StandardBankImporter().parse(pdf, 2)


@pytest.mark.parametrize("retry", [False, True])
def test_FIBR0408_the_password_dialog_says_when_the_last_one_failed(qtbot, retry):
    from PySide6.QtWidgets import QLabel

    dialog = PasswordDialog("Current", retry=retry)
    qtbot.addWidget(dialog)
    notes = [
        lbl
        for lbl in dialog.findChildren(QLabel)
        if "didn't work" in lbl.text() and not lbl.isHidden()
    ]
    assert bool(notes) is retry


# --------------------------------------------------------------------------- #
# FIBR-0494 — every stream is charged at what it decodes to, and a page may
# not show more text than a statement does
# --------------------------------------------------------------------------- #
def _pdf_with_contents(
    streams: list[tuple[bytes, list[str]]], parms: dict[str, int] | None = None
) -> bytes:
    """One page whose content is ``streams``, each stored as given with its
    filters, so the test controls exactly what the reader has to decode."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    parts = []
    for data, filters in streams:
        stream = pikepdf.Stream(pdf, data)
        names = [pikepdf.Name(name) for name in filters]
        stream.Filter = names[0] if len(names) == 1 else pikepdf.Array(names)
        if parms is not None:
            stream.DecodeParms = pikepdf.Dictionary(parms)
        parts.append(pdf.make_indirect(stream))
    pdf.pages[0].Contents = parts[0] if len(parts) == 1 else pikepdf.Array(parts)
    out = io.BytesIO()
    pdf.save(
        out, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none
    )
    return out.getvalue()


def _lzw_encode(data: bytes, early_change: int = 1) -> bytes:
    """A plain PDF LZW encoder, for building test streams; qpdf is the oracle
    that says whether it and the reader's decoder agree."""

    def width(next_code: int) -> int:
        size = next_code - 1 + early_change
        return 9 if size < 512 else 10 if size < 1024 else 11 if size < 2048 else 12

    table = {bytes([i]): i for i in range(256)}
    next_code = 258
    codes = [(256, 9)]
    word = b""
    for value in data:
        grown = word + bytes([value])
        if grown in table:
            word = grown
            continue
        codes.append((table[word], width(next_code)))
        table[grown] = next_code
        next_code += 1
        word = bytes([value])
        if next_code >= 4094:
            codes.append((256, width(next_code)))
            table = {bytes([i]): i for i in range(256)}
            next_code = 258
    if word:
        codes.append((table[word], width(next_code)))
        next_code += 1
    codes.append((257, width(next_code)))
    bits = "".join(format(code, f"0{size}b") for code, size in codes)
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def _rl_encode(data: bytes) -> bytes:
    out = bytearray()
    index = 0
    while index < len(data):
        run = 1
        while (
            index + run < len(data) and run < 128 and data[index + run] == data[index]
        ):
            run += 1
        if run > 1:
            out += bytes([257 - run, data[index]])
        else:
            out += bytes([0, data[index]])
        index += run
    return bytes(out + b"\x80")


@pytest.mark.parametrize("early_change", [1, 0])
def test_FIBR0494_the_lzw_decoder_agrees_with_qpdf(early_change):
    """The decoded-size check now decodes LZW itself. Measured against qpdf,
    which decodes the same stream while saving, on data long enough to reach
    12-bit codes and a table reset."""
    import random

    from finbreak.importers.pdf_importer import _lzw_capped

    rng = random.Random(494)
    data = bytes(rng.choice(b"abcdefgh ") for _ in range(30_000))
    pdf = pikepdf.new()
    stream = pikepdf.Stream(pdf, _lzw_encode(data, early_change))
    stream.Filter = pikepdf.Name.LZWDecode
    stream.DecodeParms = pikepdf.Dictionary(EarlyChange=early_change)
    assert stream.read_bytes() == data, "precondition: qpdf reads the test encoder"
    assert _lzw_capped(stream.read_raw_bytes(), 10**9, early_change) == data


def test_FIBR0494_the_run_length_decoder_agrees_with_qpdf():
    from finbreak.importers.pdf_importer import _run_length_capped

    data = b"aaaaabcd" * 300 + b"z" * 1000
    pdf = pikepdf.new()
    stream = pikepdf.Stream(pdf, _rl_encode(data))
    stream.Filter = pikepdf.Name.RunLengthDecode
    decoded = stream.read_bytes(decode_level=pikepdf.StreamDecodeLevel.specialized)
    assert decoded == data, "precondition: qpdf reads the test encoder"
    assert _run_length_capped(stream.read_raw_bytes(), 10**9) == data


@pytest.mark.parametrize("encode", [_lzw_encode, _rl_encode], ids=["lzw", "runlength"])
def test_FIBR0494_lzw_and_runlength_are_charged_what_they_decode_to(encode):
    """Each LZW or RunLength stream passed a worst-case check against the
    budget, then was charged at its ENCODED size, so many small streams
    inflated far past it."""
    from finbreak.importers.pdf_importer import PdfImporter

    name = "/LZWDecode" if encode is _lzw_encode else "/RunLengthDecode"
    one = encode(b" " * (1024 * 1024))
    bomb = _pdf_with_contents([(one, [name])] * 80)
    assert len(bomb) < 2 * 1024 * 1024, "precondition: the file itself is small"
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(bomb)


def test_FIBR0552_an_early_change_0_stream_is_charged_what_it_decodes_to():
    """Only the stream's /DecodeParms says how its LZW codes widen; decoded
    without it the stream breaks off early and is charged almost nothing."""
    from finbreak.importers.pdf_importer import PdfImporter

    one = _lzw_encode(b" " * (1024 * 1024), 0)
    bomb = _pdf_with_contents([(one, ["/LZWDecode"])] * 80, {"/EarlyChange": 0})
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(bomb)


@pytest.mark.parametrize("start", [b"<~", b"~"], ids=["adobe", "tilde"])
def test_FIBR0552_ascii85_with_a_leading_marker_opens(start):
    """pdfminer accepts an optional leading marker, so refusing it would refuse
    a file every reader opens."""
    import base64
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter

    packed = start + base64.a85encode(zlib.compress(b"q Q " * 64)) + b"~>"
    PdfImporter.decrypt_to_plaintext(
        _pdf_with_contents([(packed, ["/ASCII85Decode", "/FlateDecode"])])
    )


def test_FIBR0552_standard_bank_keeps_a_small_statement_s_pages_cached(monkeypatch):
    """The generic table reader follows on a PDF that is not Standard Bank, and
    reuses the page layouts; releasing them doubled its time."""
    import pdfplumber.page

    from finbreak.importers.standard_bank import StandardBankImporter

    closed: list[int] = []
    real_close = pdfplumber.page.Page.close

    def close(self):
        closed.append(self.page_number)
        real_close(self)

    monkeypatch.setattr(pdfplumber.page.Page, "close", close)
    with pdfplumber.open(io.BytesIO(_text_pdf([_shows(5)] * 3))) as pdf:
        StandardBankImporter().parse_document(pdf, 2)
        assert closed == [], f"pages {closed} were released while still reusable"


def test_FIBR0494_odd_ascii_hex_before_flate_is_measured():
    """``bytes.fromhex`` refused an odd last digit, the check skipped the
    stream, and qpdf, which pads it as the PDF spec says, inflated it."""
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter

    digits = zlib.compress(b" " * (80 * 1024 * 1024), 9).hex().encode()[:-1] + b">"
    bomb = _pdf_with_contents([(digits, ["/ASCIIHexDecode", "/FlateDecode"])])
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(bomb)


def test_FIBR0494_an_ordinary_odd_ascii_hex_stream_still_opens():
    """The PDF spec reads an odd last hex digit as if a 0 followed it, and so
    does every other reader; refusing it would refuse a file they all open."""
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter

    content = zlib.compress(b"q Q " * 64)
    digits = content.hex().encode() + b"7>"
    PdfImporter.decrypt_to_plaintext(
        _pdf_with_contents([(digits, ["/ASCIIHexDecode", "/FlateDecode"])])
    )


def test_FIBR0494_a_stream_that_will_not_decode_before_flate_is_refused():
    """A filter that fails part-way through a chain hides what the filters
    after it would inflate, so the file is refused rather than charged at its
    stored size. ``w`` is not an ASCII85 digit."""
    import base64
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter

    packed = base64.a85encode(zlib.compress(b" " * (80 * 1024 * 1024), 9))
    broken = packed[:100] + b"w" + packed[100:] + b"~>"
    with pytest.raises(ValueError, match="CSV or OFX"):
        PdfImporter.decrypt_to_plaintext(
            _pdf_with_contents([(broken, ["/ASCII85Decode", "/FlateDecode"])])
        )


@pytest.mark.parametrize(
    "filters",
    [["/DCTDecode", "/FlateDecode"], ["/CCITTFaxDecode"]],
    ids=["image-then-flate", "ccitt-page-content"],
)
def test_FIBR0494_an_image_filter_cannot_hide_a_stream_pdfminer_decodes(filters):
    """pdfminer passes DCT through and inflates the Flate after it, and it
    decodes CCITT on page content; the check stopped at both."""
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter

    packed = zlib.compress(b" " * (80 * 1024 * 1024), 9)
    with pytest.raises(ValueError, match="CSV or OFX"):
        PdfImporter.decrypt_to_plaintext(_pdf_with_contents([(packed, filters)]))


def test_FIBR0494_a_jpeg_image_still_opens():
    """The image rule must not refuse an ordinary scanned-image statement."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    image = pikepdf.Stream(pdf, b"\xff\xd8 not really a jpeg \xff\xd9")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width = image.Height = 1
    image.ColorSpace, image.BitsPerComponent = pikepdf.Name.DeviceGray, 8
    image.Filter = pikepdf.Name.DCTDecode
    pdf.pages[0].Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(image))
    )
    pdf.pages[0].Contents = pdf.make_indirect(pikepdf.Stream(pdf, b"q /Im0 Do Q"))
    out = io.BytesIO()
    pdf.save(out)
    PdfImporter.decrypt_to_plaintext(out.getvalue())


def _text_pdf(pages: list[bytes], form: bytes | None = None) -> bytes:
    """Pages of ``pages`` content, each able to draw ``form`` as ``/Fm0``."""
    pdf = pikepdf.new()
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
        )
    )
    xobjects = pikepdf.Dictionary()
    if form is not None:
        stream = pikepdf.Stream(pdf, form)
        stream.Type, stream.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        stream.BBox = [0, 0, 612, 792]
        stream.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        indirect = pdf.make_indirect(stream)
        xobjects.Fm0 = indirect
        if b"/Fm0 Do" in form:
            stream.Resources.XObject = pikepdf.Dictionary(Fm0=indirect)
    for content in pages:
        pdf.add_blank_page(page_size=(612, 792))
        page = pdf.pages[-1]
        page.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font), XObject=xobjects
        )
        page.Contents = pdf.make_indirect(pikepdf.Stream(pdf, content))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _shows(glyphs: int) -> bytes:
    return b"BT /F1 1 Tf 10 700 Td (" + b"a" * glyphs + b") Tj ET"


@pytest.mark.parametrize("case", ["one-page", "form-drawn-often", "whole-document"])
def test_FIBR0494_a_pdf_showing_more_text_than_a_statement_is_refused(case):
    """pdfminer builds about 2 KB per letter it reads: a 1 KB file showing
    400 000 letters on one page took 817 MB (measured 2026-11-28), inside
    every byte budget."""
    from finbreak.importers.pdf_importer import (
        _MAX_PAGE_GLYPHS,
        _MAX_PDF_GLYPHS,
        PdfImporter,
    )

    if case == "one-page":
        pdf = _text_pdf([_shows(_MAX_PAGE_GLYPHS + 1)])
    elif case == "form-drawn-often":
        pdf = _text_pdf([b"/Fm0 Do " * 200], form=_shows(1000))
    elif case == "whole-document":
        pages = _MAX_PDF_GLYPHS // _MAX_PAGE_GLYPHS + 1
        pdf = _text_pdf([_shows(_MAX_PAGE_GLYPHS)] * pages)
    with pytest.raises(ValueError, match="far more text"):
        PdfImporter.decrypt_to_plaintext(pdf)


@pytest.mark.timeout(60)
def test_FIBR0545_a_form_that_draws_itself_ends():
    """pdfminer skips a form it is already drawing, so a form that draws
    itself is drawn once. The count runs pdfminer itself, so it ends too."""
    from finbreak.importers.pdf_importer import PdfImporter

    PdfImporter.decrypt_to_plaintext(
        _text_pdf([b"/Fm0 Do"], form=_shows(10) + b" /Fm0 Do")
    )


def test_FIBR0494_a_page_at_the_text_limit_still_opens():
    from finbreak.importers.pdf_importer import _MAX_PAGE_GLYPHS, PdfImporter

    PdfImporter.decrypt_to_plaintext(
        _text_pdf([_shows(_MAX_PAGE_GLYPHS)], form=_shows(10))
    )


@pytest.mark.parametrize("route", ["generic", "standard_bank"])
def test_FIBR0494_each_page_is_released_once_read(monkeypatch, route):
    """Every page pdfplumber built stayed cached on the document until it
    closed, so memory grew with the page count. The memory itself is the harm
    and is not measured here; what is locked is that a page is let go before
    the next one is read, not only when the document closes. The Standard
    Bank pass keeps pages cached up to a letter count, for the generic reader
    after it; set to 0 here so its release is tested too."""
    from contextlib import suppress

    import pdfplumber.page

    from finbreak.importers.standard_bank import StandardBankImporter

    closed: set[int] = set()
    still_open: list[int] = []
    pages_read: set[int] = set()
    real_close = pdfplumber.page.Page.close
    method = "extract_tables" if route == "generic" else "extract_text"
    real_read = getattr(pdfplumber.page.Page, method)

    def close(self):
        closed.add(self.page_number)
        real_close(self)

    def read(self, *args, **kwargs):
        still_open.extend(n for n in range(1, self.page_number) if n not in closed)
        pages_read.add(self.page_number)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(pdfplumber.page.Page, "close", close)
    monkeypatch.setattr(pdfplumber.page.Page, method, read)
    monkeypatch.setattr(
        "finbreak.importers.standard_bank._MAX_CACHED_LETTERS", 0, raising=True
    )
    pdf = _text_pdf([_shows(5)] * 3)
    with suppress(ValueError):
        if route == "generic":
            PdfImporter().candidate_tables(pdf)
        else:
            StandardBankImporter().parse(pdf, 2)
    assert pages_read == {1, 2, 3}, f"precondition: every page read: {pages_read}"
    assert still_open == [], (
        f"pages {still_open} were still cached when a later one was read"
    )


# --------------------------------------------------------------------------- #
# FIBR-0545 — the routes a crafted file took past the FIBR-0494 caps
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"", b"q Tj"),
        (b"", b"xyz Tj"),
        (b"", b"0 sc Tj"),
        (b"", b"Tj#"),
        (b"", b".Tj"),
        (b"", b"'x"),
        (b"ID ", b"Tj ET EI\n"),
        (b"BI /W 1 /H 1 /F /ASCII85Decode ID ~> ", b"Tj ET EI\n"),
        (b"BI /W 1 /H 1 ID x EI a1 ", b"Tj ET EI\n"),
    ],
    ids=[
        "known-operator",
        "unknown-word",
        "colour-operand",
        "hash-after",
        "dot-before",
        "quote-glued",
        "ID-without-BI",
        "ascii85-inline-end",
        "EI-inside-data",
    ],
)
def test_FIBR0545_text_pdfminer_shows_is_counted(before, after):
    """Each of these makes pdfminer show the text while the old counter,
    which read the content with qpdf's tokenizer and a copied operand table,
    saw none: an operand left for a later operator, ``sc`` taking as many
    operands as the colour space has, words qpdf and pdfminer split
    differently, and inline images whose data they end differently."""
    from finbreak.importers.pdf_importer import _MAX_PAGE_GLYPHS, PdfImporter

    content = (
        b"BT /F1 1 Tf 10 700 Td "
        + before
        + b"("
        + b"a" * (_MAX_PAGE_GLYPHS + 1)
        + b") "
        + after
        + b" ET"
    )
    with pytest.raises(ValueError, match="far more text"):
        PdfImporter.decrypt_to_plaintext(_text_pdf([content]))


@pytest.mark.parametrize("name", [b"/F#6d0", b"/F#m0"], ids=["hex", "stray-hash"])
def test_FIBR0545_a_form_named_with_an_escape_is_counted(name):
    """pdfminer reads ``/F#6d0`` and ``/F#m0`` as ``/Fm0`` and draws the
    form; the counter looked up the escaped spelling and skipped it."""
    from finbreak.importers.pdf_importer import PdfImporter

    with pytest.raises(ValueError, match="far more text"):
        PdfImporter.decrypt_to_plaintext(
            _text_pdf([(name + b" Do ") * 200], form=_shows(1000))
        )


def _ccitt_pdf(*, as_content: bool, as_image: bool) -> bytes:
    """A CCITT stream marked ``/Subtype /Image``, used as the page's content,
    as an image XObject, or both."""
    import zlib

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    stream = pikepdf.Stream(pdf, zlib.compress(b" " * (80 * 1024 * 1024), 9))
    stream.Type, stream.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    stream.Width = stream.Height = 1
    stream.ColorSpace, stream.BitsPerComponent = pikepdf.Name.DeviceGray, 1
    stream.Filter = pikepdf.Name.CCITTFaxDecode
    indirect = pdf.make_indirect(stream)
    page = pdf.pages[0]
    if as_image:
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=indirect))
        drawn = pdf.make_indirect(pikepdf.Stream(pdf, b"q /Im0 Do Q"))
        page.Contents = pikepdf.Array([drawn, indirect]) if as_content else drawn
    else:
        page.Contents = indirect
    out = io.BytesIO()
    pdf.save(
        out, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none
    )
    return out.getvalue()


@pytest.mark.parametrize(
    "as_image", [False, True], ids=["content", "content-and-image"]
)
def test_FIBR0545_an_image_subtype_does_not_exempt_page_content(as_image):
    """``/Subtype /Image`` is whatever the file says. pdfminer decodes CCITT on
    any stream it reads as content, so only a stream reached as an image and
    nothing else may stay at its stored size."""
    from finbreak.importers.pdf_importer import PdfImporter, _read_only_as_images

    raw = _ccitt_pdf(as_content=True, as_image=as_image)
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        assert not _read_only_as_images(pdf), "the content stream kept the exemption"
    with pytest.raises(ValueError, match="couldn't read"):
        PdfImporter.decrypt_to_plaintext(raw)


def test_FIBR0545_a_page_named_as_its_own_xobject_map_gains_no_exemption():
    """A page whose ``/XObject`` map is the page itself made its own content
    stream look like a map's image."""
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter, _read_only_as_images

    body = zlib.compress(b" " * (80 * 1024 * 1024), 9)
    raw = (
        b"%PDF-1.5\n" + b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
        b" /Resources << /XObject 3 0 R >> /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length %d /Type /XObject /Subtype /Image /Width 1 /Height 1"
        b" /BitsPerComponent 1 /Filter /CCITTFaxDecode >> stream\n"
        % len(body)
        + body
        + b"\nendstream endobj\ntrailer << /Root 1 0 R /Size 5 >>\n%%EOF"
    )
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        assert not _read_only_as_images(pdf), "the content stream kept the exemption"
    with pytest.raises(ValueError, match="couldn't read"):
        PdfImporter.decrypt_to_plaintext(raw)


def test_FIBR0545_a_ccitt_mask_still_opens():
    """A scanned page's CCITT stencil mask is read only as an image's mask,
    and was accepted before FIBR-0545; it must still open."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    mask = pikepdf.Stream(pdf, b"\x00" * 16)
    mask.Type, mask.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    mask.Width = mask.Height = 1
    mask.ImageMask, mask.Filter = True, pikepdf.Name.CCITTFaxDecode
    image = pikepdf.Stream(pdf, b"\xff\xd8 not really a jpeg \xff\xd9")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width = image.Height = 1
    image.ColorSpace, image.BitsPerComponent = pikepdf.Name.DeviceGray, 8
    image.Filter, image.Mask = pikepdf.Name.DCTDecode, pdf.make_indirect(mask)
    pdf.pages[0].Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(image))
    )
    pdf.pages[0].Contents = pdf.make_indirect(pikepdf.Stream(pdf, b"q /Im0 Do Q"))
    out = io.BytesIO()
    pdf.save(
        out, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none
    )
    PdfImporter.decrypt_to_plaintext(out.getvalue())


def test_FIBR0545_a_ccitt_image_still_opens():
    """A scanned statement's CCITT image is read only as an image: the table
    reader never decodes it, so it must still open."""
    from finbreak.importers.pdf_importer import PdfImporter

    PdfImporter.decrypt_to_plaintext(_ccitt_pdf(as_content=False, as_image=True))


def test_FIBR0545_one_decode_parms_dictionary_applies_to_every_filter():
    """With an array of filters and one ``/DecodeParms`` dictionary, qpdf and
    pdfminer apply it to every filter. The check ignored it, decoded
    ``EarlyChange 0`` data as ``EarlyChange 1``, stopped at a bad code, and
    charged the stream far less than qpdf inflates it to."""
    from finbreak.importers.pdf_importer import PdfImporter

    data = b" " * (1024 * 1024)
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    encoded = _lzw_encode(data, early_change=0)
    parts = []
    for _ in range(80):
        stream = pikepdf.Stream(pdf, encoded)
        stream.Filter = pikepdf.Array([pikepdf.Name.LZWDecode])
        stream.DecodeParms = pikepdf.Dictionary(EarlyChange=0)
        parts.append(pdf.make_indirect(stream))
    assert parts[0].read_bytes() == data, "precondition: qpdf applies the dictionary"
    pdf.pages[0].Contents = pikepdf.Array(parts)
    out = io.BytesIO()
    pdf.save(
        out, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none
    )
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(out.getvalue())


def test_FIBR0545_lzw_saying_early_change_0_is_charged_the_larger_reading():
    """pdfminer ignores ``EarlyChange`` and reads a stream qpdf could not
    decode as if it said 1, so a stream saying 0 is charged the larger."""
    from finbreak.importers.pdf_importer import _lzw_as_read, _lzw_capped

    data = b"abcabcabcd" * 3000
    encoded = _lzw_encode(data, early_change=1)
    assert len(_lzw_capped(encoded, 10**9, 0)) < len(data), (
        "precondition: read with EarlyChange 0 it stops short"
    )
    assert _lzw_as_read(encoded, 10**9, 0) == data


@pytest.mark.parametrize(
    "empty", [False, True], ids=["no-resources", "empty-resources"]
)
def test_FIBR0545_a_form_without_resources_is_counted_on_each_page(empty):
    """A form with no ``/Resources`` of its own, or an empty one, draws from
    the page's, so the same form draws a different ``/X`` on each page. Its
    count was cached from the first page and reused on the second, and an
    empty dictionary was taken as the form's own."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = pikepdf.new()
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
        )
    )

    def form(content: bytes, *, own_resources: bool) -> pikepdf.Object:
        stream = pikepdf.Stream(pdf, content)
        stream.Type, stream.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        stream.BBox = [0, 0, 612, 792]
        if own_resources:
            stream.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        elif empty:
            stream.Resources = pikepdf.Dictionary()
        return pdf.make_indirect(stream)

    shared = form(b"/X Do", own_resources=False)
    small = form(b"", own_resources=True)
    large = form(_shows(1000), own_resources=True)
    for content, inner in ((b"/F Do", small), (b"/F Do " * 200, large)):
        pdf.add_blank_page(page_size=(612, 792))
        page = pdf.pages[-1]
        page.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary(F=shared, X=inner),
        )
        page.Contents = pdf.make_indirect(pikepdf.Stream(pdf, content))
    out = io.BytesIO()
    pdf.save(out)
    with pytest.raises(ValueError, match="far more text"):
        PdfImporter.decrypt_to_plaintext(out.getvalue())


def test_FIBR0545_a_flate_stream_with_a_bad_checksum_is_charged_what_it_inflates_to():
    """A bad checksum makes ``zlib`` raise at the very end, after inflating
    everything. qpdf reads the whole output and pdfminer keeps it too
    (``decompress_corrupted``), so charging the stored size let each such
    stream inflate unmeasured (measured 2026-12-03: 50 MB each)."""
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter

    packed = zlib.compress(b" " * (40 * 1024 * 1024), 9)
    broken = packed[:-4] + bytes(b ^ 0xFF for b in packed[-4:])
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(
            _pdf_with_contents([(broken, ["/FlateDecode"])] * 2)
        )


def _raw_pdf(content_dict: bytes, content: bytes) -> bytes:
    """A one-page PDF written by hand, for a stream dictionary pikepdf will
    not write itself."""
    head = (
        b"%PDF-1.5\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
        b" /Contents [4 0 R 5 0 R] >> endobj\n"
    )
    objects = b"".join(
        b"%d 0 obj << /Length %d " % (number, len(content))
        + content_dict
        + b" >> stream\n"
        + content
        + b"\nendstream endobj\n"
        for number in (4, 5)
    )
    return head + objects + b"trailer << /Root 1 0 R /Size 6 >>\n%%EOF"


@pytest.mark.parametrize(
    ("first", "parms", "refusal"),
    [
        (b"/Crypt", b"<< /Name /Identity >> null", "far more data"),
        (b"/NoSuchFilter", b"null null", "couldn't read"),
    ],
    ids=["crypt", "unknown"],
)
def test_FIBR0545_a_filter_the_check_does_not_know_cannot_hide_flate(
    first, parms, refusal
):
    """qpdf decodes ``[/Crypt /FlateDecode]`` and inflates the Flate behind it
    (measured 2026-12-03: 50 MB from one stream); the check stopped at the
    filter it did not know and charged the stored size."""
    import zlib

    from finbreak.importers.pdf_importer import PdfImporter

    packed = zlib.compress(b" " * (40 * 1024 * 1024), 9)
    pdf = _raw_pdf(
        b"/Filter [" + first + b" /FlateDecode] /DecodeParms [" + parms + b"]", packed
    )
    with pytest.raises(ValueError, match=refusal):
        PdfImporter.decrypt_to_plaintext(pdf)


def test_FIBR0545_shapes_are_bounded_like_text():
    """pdfminer builds an object for each shape a page paints, about 12 KB for
    a rectangle (measured 2026-12-03), so 50 000 rectangles took 589 MB. Only
    text was counted."""
    from finbreak.importers.pdf_importer import PdfImporter

    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(_text_pdf([b"0 0 1 1 re f\n" * 20_000]))


def test_FIBR0545_long_operand_lists_are_bounded(monkeypatch):
    """pdfminer keeps every number in an array as an object, about 118 bytes
    each (measured 2026-12-03), so 64 MiB of them would take gigabytes.
    The page limit is lowered so the test stays fast."""
    from finbreak.importers import pdf_importer

    monkeypatch.setattr(pdf_importer, "_MAX_PAGE_LAYOUT_BYTES", 1024 * 1024)
    content = b"[" + b"1 " * 20_000 + b"] pop"
    with pytest.raises(ValueError, match="far more data"):
        pdf_importer.PdfImporter.decrypt_to_plaintext(_text_pdf([content]))


def test_FIBR0545_an_ordinary_page_of_ruled_text_still_opens():
    """A dense statement page: a few thousand runs of text, each in a ruled
    cell."""
    from finbreak.importers.pdf_importer import PdfImporter

    row = (
        b"BT /F1 8 Tf 40 700 Td (12 Jan  Card purchase  -123.45) Tj ET"
        b" 40 698 500 12 re S\n"
    )
    PdfImporter.decrypt_to_plaintext(_text_pdf([row * 3000]))


def test_FIBR0545_the_pdfminer_code_the_count_relies_on_is_unchanged():
    """The count runs a copy of pdfminer's ``execute`` and charges through
    hooks in its parser and interpreter. An upgrade that changes any of that
    code fails here, and ``_pdf_count`` is read against it again."""
    import hashlib
    import importlib
    import inspect

    from finbreak.importers._pdf_count import (
        PDFMINER_RELIED_ON,
        PDFMINER_RELIED_ON_SHA256,
    )

    digest = hashlib.sha256()
    for path in PDFMINER_RELIED_ON:
        module, *names = path.split(".")
        found = importlib.import_module("pdfminer." + module)
        for name in names:
            found = getattr(found, name)
        digest.update(inspect.getsource(found).encode())
    assert digest.hexdigest() == PDFMINER_RELIED_ON_SHA256


_TOKENS = [
    b"(" + b"A" * 40 + b")",
    b"<4142434445>",
    b"[(AB) 5 (CD)]",
    b"0",
    b"1.5",
    b"/F1",
    b"/Fm0",
    b"Tj",
    b"TJ",
    b"'",
    b'"',
    b"Tf",
    b"q",
    b"Q",
    b"sc",
    b"scn",
    b"cs",
    b"BT",
    b"ET",
    b"Do",
    b"xyz",
    b"null",
    b"true",
    b"[",
    b"]",
    b"<<",
    b">>",
    b"{",
    b"}",
    b"BI",
    b"ID",
    b"EI",
    b"Tj#",
    b".Tj",
    b"'x",
    b"%c\n",
    b"re",
    b"f",
]


def test_FIBR0545_the_count_is_never_below_what_pdfminer_draws():
    """Random content, read by the count and by pdfminer's layout reader: the
    count of text must never be below the letters pdfminer draws."""
    import random

    from pdfminer.converter import PDFPageAggregator
    from pdfminer.layout import LTChar
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser

    from finbreak.importers._pdf_count import CountingInterpreter

    def drawn(layout) -> int:
        pending, total = [layout], 0
        while pending:
            for item in pending.pop():
                if isinstance(item, LTChar):
                    total += 1
                elif hasattr(item, "__iter__"):
                    pending.append(item)
        return total

    def never():
        return AssertionError("refused")

    rng = random.Random(545)
    for _ in range(150):
        content = b"BT /F1 1 Tf " + b" ".join(
            rng.choice(_TOKENS) for _ in range(rng.randint(1, 30))
        )
        plain = _text_pdf([content], form=_shows(7))
        manager = PDFResourceManager()
        device = PDFPageAggregator(manager)
        reader = PDFPageInterpreter(manager, device)
        counter = CountingInterpreter(
            10**9,
            lambda: 10**12,
            refuse_text=never,
            refuse_layout=never,
            refuse_depth=never,
            max_held_fonts=10**12,
        )
        pages = PDFPage.create_pages(PDFDocument(PDFParser(io.BytesIO(plain))))
        for page in pages:
            try:
                glyphs, _layout = counter.count(page)
            except Exception:  # pdfminer's own error, refused in the import
                glyphs = None
            try:
                reader.process_page(page)
            except Exception:  # the reader fails on this page too
                continue
            assert glyphs is not None, (
                f"the count failed where the reader read {content!r}"
            )
            assert glyphs >= drawn(device.get_result()), content


@pytest.mark.parametrize(
    "content",
    [
        b"BI /W 1 /H 1 ID " + b"x" * 300_000 + b" EI\n",
        b"[" * 20_000,
        b"q " * 8_000,
    ],
    ids=["inline-image-data", "open-arrays", "saved-states"],
)
def test_FIBR0545_what_pdfminer_holds_while_parsing_is_charged(monkeypatch, content):
    """pdfminer keeps an inline image's data, each array or dictionary it has
    opened, and each saved graphics state; the count charged a flat 128
    bytes for each, or nothing. The page limit is lowered to 2 MB so the
    test stays fast; each content stays well under it if not charged."""
    from finbreak.importers import pdf_importer

    monkeypatch.setattr(pdf_importer, "_MAX_PAGE_LAYOUT_BYTES", 2 * 1024 * 1024)
    if content.startswith(b"BI"):
        content *= 10
    elif content.startswith(b"["):
        content *= 2
    with pytest.raises(ValueError, match="far more data"):
        pdf_importer.PdfImporter.decrypt_to_plaintext(_text_pdf([content]))


def test_FIBR0545_an_image_in_the_deepest_form_still_opens():
    """The form limit counts forms. An image drawn by the deepest form the
    limit allows was refused, as if it were one form more."""
    from finbreak.importers._pdf_count import _MAX_FORM_DEPTH
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    image = pikepdf.Stream(pdf, b"\x00")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width = image.Height = 1
    image.ColorSpace, image.BitsPerComponent = pikepdf.Name.DeviceGray, 8
    inner = pikepdf.Dictionary(Im0=pdf.make_indirect(image))
    for _ in range(_MAX_FORM_DEPTH):
        form = pikepdf.Stream(pdf, b"/X Do" if "/X" in inner else b"/Im0 Do")
        form.Type, form.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        form.BBox = [0, 0, 612, 792]
        form.Resources = pikepdf.Dictionary(XObject=inner)
        inner = pikepdf.Dictionary(X=pdf.make_indirect(form))
    pdf.pages[0].Resources = pikepdf.Dictionary(XObject=inner)
    pdf.pages[0].Contents = pdf.make_indirect(pikepdf.Stream(pdf, b"/X Do"))
    out = io.BytesIO()
    pdf.save(out)
    PdfImporter.decrypt_to_plaintext(out.getvalue())


def test_FIBR0545_a_page_reached_only_as_an_xobject_map_gains_no_exemption():
    """pdfminer reads any ``/Type /Page`` object as a page when the page tree
    yields none, so a page dictionary is never taken as an image map."""
    from finbreak.importers.pdf_importer import _read_only_as_images

    raw = (
        b"%PDF-1.5\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R /Foo << /XObject 3 0 R >> >>"
        b" endobj\n2 0 obj << /Type /Pages /Kids [5 0 R] /Count 1 >> endobj\n"
        b"5 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>"
        b" endobj\n"
        b"3 0 obj << /Type /Page /MediaBox [0 0 612 792] /Contents 4 0 R >>"
        b" endobj\n4 0 obj << /Length 1 /Type /XObject /Subtype /Image"
        b" /Width 1 /Height 1 /Filter /CCITTFaxDecode >> stream\nx\n"
        b"endstream endobj\ntrailer << /Root 1 0 R /Size 6 >>\n%%EOF"
    )
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        assert (4, 0) not in _read_only_as_images(pdf)


def test_FIBR0545_pages_past_the_page_limit_are_not_counted(monkeypatch):
    """The reader refuses a file past the page limit without reading it, so
    the count stops there too rather than counting every page first."""
    from finbreak.importers import _pdf_count, pdf_importer

    counted: list[object] = []
    real = _pdf_count.CountingInterpreter.count

    def count(self, page):
        counted.append(page)
        return real(self, page)

    monkeypatch.setattr(_pdf_count.CountingInterpreter, "count", count)
    monkeypatch.setattr(pdf_importer, "_MAX_PDF_PAGES", 2)
    pdf_importer.PdfImporter.decrypt_to_plaintext(_text_pdf([_shows(5)] * 5))
    assert len(counted) == 2


# --- FIBR-0562: the work pdfminer does building a font ----------------------


def _cmap(body: bytes) -> bytes:
    return b"begincmap\n" + body + b"\nendcmap\n"


def _type1_font(pdf: pikepdf.Pdf, to_unicode: bytes) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
        ToUnicode=pdf.make_stream(to_unicode),
    )


def _cid_font(
    pdf: pikepdf.Pdf, *, encoding: str = "/Identity-H", **descendant: Any
) -> pikepdf.Dictionary:
    """A Type 0 font over one CID font, with the keys given added to it."""
    cid = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.CIDFontType2,
        BaseFont=pikepdf.Name("/X"),
        CIDSystemInfo=pikepdf.Dictionary(
            Registry=pikepdf.String("Adobe"),
            Ordering=pikepdf.String("Identity"),
            Supplement=0,
        ),
        **descendant,
    )
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type0,
        BaseFont=pikepdf.Name("/X"),
        Encoding=pikepdf.Name(encoding),
        DescendantFonts=pikepdf.Array([pdf.make_indirect(cid)]),
    )


def _truetype_four_tables() -> bytes:
    """A whole font's cmap: the same 50 000 codes in the four Unicode
    subtables a complete font commonly carries."""
    group = _format_12((0x4E00, 0x4E00 + 49_999))
    listings = [(0, 3), (0, 4), (3, 1), (3, 10)]
    offset = 4 + 8 * len(listings)
    cmap = struct.pack(">HH", 0, len(listings))
    cmap += b"".join(struct.pack(">HHL", p, e, offset) for p, e in listings) + group
    return (
        struct.pack(">IHHHH", 0x00010000, 1, 0, 0, 0)
        + struct.pack(">4sIII", b"cmap", 0, 28, len(cmap))
        + cmap
    )


def _truetype(subtable: bytes) -> bytes:
    """A TrueType font holding only a cmap table with one Windows Unicode
    subtable."""
    cmap = struct.pack(">HH", 0, 1) + struct.pack(">HHL", 3, 10, 12) + subtable
    return (
        struct.pack(">IHHHH", 0x00010000, 1, 0, 0, 0)
        + struct.pack(">4sIII", b"cmap", 0, 28, len(cmap))
        + cmap
    )


def _format_12(*groups: tuple[int, int]) -> bytes:
    body = b"".join(struct.pack(">III", first, last, 1) for first, last in groups)
    return struct.pack(">HHIII", 12, 0, 16 + len(body), 0, len(groups)) + body


def _format_4_bmp() -> bytes:
    """Every code from 0 to 0xFFFE mapped, as a font covering the whole basic
    plane does."""
    segments = struct.pack(">2H", 0xFFFE, 0xFFFF) + b"\x00\x00"
    segments += struct.pack(">2H", 0, 0xFFFF) + struct.pack(">2h", 1, 1)
    segments += struct.pack(">2H", 0, 0)
    return struct.pack(">7H", 4, 14 + len(segments), 0, 4, 0, 0, 0) + segments


def _font_file(pdf: pikepdf.Pdf, data: bytes) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Type=pikepdf.Name.FontDescriptor,
        FontName=pikepdf.Name("/X"),
        Flags=4,
        FontFile2=pdf.make_stream(data),
    )


def _font_pdf(make_fonts, *, form_runs: int = 0, direct: bool = False) -> bytes:
    """One page for each font make_fonts returns, showing a letter in it. With
    form_runs, one page drawing a form that many times, the form listing the
    first font, written into the form's resources when direct."""
    pdf = pikepdf.new()
    fonts = make_fonts(pdf)
    shows = b"BT /F1 12 Tf 10 10 Td (a) Tj ET"
    if form_runs:
        font = fonts[0] if direct else pdf.make_indirect(fonts[0])
        form = pikepdf.Stream(pdf, shows)
        form.Type, form.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        form.BBox = [0, 0, 612, 792]
        form.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        pdf.add_blank_page(page_size=(612, 792))
        page = pdf.pages[-1]
        page.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Fm0=pdf.make_indirect(form))
        )
        page.Contents = pdf.make_indirect(pikepdf.Stream(pdf, b"/Fm0 Do " * form_runs))
    else:
        for font in fonts:
            pdf.add_blank_page(page_size=(612, 792))
            page = pdf.pages[-1]
            page.Resources = pikepdf.Dictionary(
                Font=pikepdf.Dictionary(F1=pdf.make_indirect(font))
            )
            page.Contents = pdf.make_indirect(pikepdf.Stream(pdf, shows))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _nested_widths(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    """One width that is an array of references, each to the next array of
    references: pdfminer copies every array it reaches, so eight levels of
    ten reach a hundred million."""
    inner: object = 0
    for _ in range(8):
        inner = pdf.make_indirect(pikepdf.Array([inner] * 10))
    return _cid_font(pdf, W=pikepdf.Array([0, pikepdf.Array([inner])]))


def _truetype_read_again() -> bytes:
    """A cmap listing one format 4 subtable 60 000 times. Its segments map
    nothing, but pdfminer reads the whole table each time it is listed."""
    count = 30_000
    # pdfminer reads no length, so the field is left at 0.
    subtable = struct.pack(">7H", 4, 0, 0, 2 * count, 0, 0, 0)
    subtable += struct.pack(f">{count}H", *[0] * count) + b"\x00\x00"
    subtable += struct.pack(f">{count}H", *[1] * count) + b"\x00" * 4 * count
    listings = 60_000
    header = struct.pack(">HH", 0, listings)
    header += struct.pack(">HHL", 3, 1, 4 + 8 * listings) * listings
    cmap = header + subtable
    return (
        struct.pack(">IHHHH", 0x00010000, 1, 0, 0, 0)
        + struct.pack(">4sIII", b"cmap", 0, 28, len(cmap))
        + cmap
    )


_HUGE_FONTS = {
    "to-unicode-range": lambda pdf: _type1_font(
        pdf, _cmap(b"1 beginbfrange\n<00000000> <FFFFFFFF> <0000>\nendbfrange")
    ),
    "to-unicode-cid-range": lambda pdf: _type1_font(
        pdf, _cmap(b"1 begincidrange\n<00000000> <FFFFFFFF> 0\nendcidrange")
    ),
    "widths-range": lambda pdf: _cid_font(
        pdf, W=pikepdf.Array([0, 4_000_000_000, 500])
    ),
    "vertical-widths-range": lambda pdf: _cid_font(
        pdf,
        encoding="/Identity-V",
        W2=pikepdf.Array([0, 4_000_000_000, -1000, 500, 880]),
    ),
    "truetype-cmap-group": lambda pdf: _cid_font(
        pdf, FontDescriptor=_font_file(pdf, _truetype(_format_12((0, 0xFFFFFFFE))))
    ),
    "to-unicode-long-target": lambda pdf: _type1_font(
        pdf,
        _cmap(b"1 beginbfrange\n<0000> <FFFF> <" + b"00" * 50_000 + b">\nendbfrange"),
    ),
    "nested-width-arrays": _nested_widths,
    "truetype-cmap-read-again": lambda pdf: _cid_font(
        pdf, FontDescriptor=_font_file(pdf, _truetype_read_again())
    ),
}


@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", list(_HUGE_FONTS))
def test_FIBR0562_a_font_mapping_billions_of_codes_is_refused(kind):
    """One line of a font maps up to four billion codes and pdfminer makes an
    entry for each: a 1 KB file mapping a million took 130 to 290 MB
    (measured 2026-12-07). The count handed out a placeholder font, so it
    never saw the work."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = _font_pdf(lambda pdf: [_HUGE_FONTS[kind](pdf)])
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(pdf)


def _codes(count: int) -> bytes:
    return _cmap(b"1 beginbfrange\n<00000000> <%08X> <0000>\nendbfrange" % (count - 1))


@pytest.mark.timeout(60)
def test_FIBR0562_a_font_written_into_a_form_is_built_each_time_the_form_runs():
    """A font written into a form's resources, not referred to, has no object
    number, so pdfminer builds it again each time the form is drawn."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = _font_pdf(
        lambda pdf: [_type1_font(pdf, _codes(100_000))], form_runs=20, direct=True
    )
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(pdf)


@pytest.mark.timeout(60)
def test_FIBR0562_a_font_map_read_again_on_each_form_run_is_charged_each_time(
    monkeypatch,
):
    """A ToUnicode map whose bytes make no entries, comments here, still
    takes pdfminer time to read, and a font written into a form is read
    again each time the form is drawn. The page limit is lowered so the
    test stays fast."""
    from finbreak.importers import pdf_importer

    monkeypatch.setattr(pdf_importer, "_MAX_PAGE_LAYOUT_BYTES", 16 * 1024 * 1024)
    comments = b"% nothing\n" * 40_000
    pdf = _font_pdf(
        lambda pdf: [_type1_font(pdf, _cmap(comments))], form_runs=60, direct=True
    )
    with pytest.raises(ValueError, match="far more data"):
        pdf_importer.PdfImporter.decrypt_to_plaintext(pdf)


@pytest.mark.timeout(60)
def test_FIBR0562_a_whole_font_is_charged_once_per_code_not_per_subtable():
    """A complete font maps its codes in four subtables, and pdfminer keeps
    one entry per code. Charged per subtable, three builds of one such font
    came to over 300 MB, past a page's limit."""
    from finbreak.importers.pdf_importer import PdfImporter

    font = _ORDINARY_FONTS["truetype-four-subtables"]
    PdfImporter.decrypt_to_plaintext(
        _font_pdf(lambda pdf: [font(pdf)], form_runs=3, direct=True)
    )


def test_FIBR0562_a_width_holding_a_dictionary_is_refused():
    """pdfminer expands a dictionary a width reaches in place, inside the
    document, where it stays for the whole read; no font's widths hold
    one."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = _font_pdf(
        lambda pdf: [
            _cid_font(
                pdf,
                W=pikepdf.Array(
                    [0, pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(A=1))])]
                ),
            )
        ]
    )
    with pytest.raises(ValueError, match="CSV or OFX"):
        PdfImporter.decrypt_to_plaintext(pdf)


@pytest.mark.timeout(60)
def test_FIBR0562_a_font_referred_to_is_charged_once():
    """pdfminer builds a font it reaches by reference once and keeps it, so a
    form drawing it twenty times costs one build."""
    from finbreak.importers.pdf_importer import PdfImporter

    PdfImporter.decrypt_to_plaintext(
        _font_pdf(lambda pdf: [_type1_font(pdf, _codes(100_000))], form_runs=20)
    )


@pytest.mark.timeout(60)
def test_FIBR0562_fonts_kept_for_the_whole_read_are_bounded(monkeypatch):
    """pdfminer keeps every font it reaches by reference until the read ends,
    so fonts each within one page's limit add up across pages. The limits
    are lowered so the test stays fast; each page stays under its own."""
    from finbreak.importers import pdf_importer

    monkeypatch.setattr(pdf_importer, "_MAX_PAGE_LAYOUT_BYTES", 16 * 1024 * 1024)
    monkeypatch.setattr(pdf_importer, "_MAX_PDF_FONT_BYTES", 16 * 1024 * 1024)
    pdf = _font_pdf(lambda pdf: [_type1_font(pdf, _codes(12_000)) for _ in range(3)])
    with pytest.raises(ValueError, match="far more data"):
        pdf_importer.PdfImporter.decrypt_to_plaintext(pdf)
    monkeypatch.setattr(pdf_importer, "_MAX_PDF_FONT_BYTES", 64 * 1024 * 1024)
    pdf_importer.PdfImporter.decrypt_to_plaintext(pdf)  # each page is within its own


@pytest.mark.timeout(60)
def test_FIBR0562_each_font_costs_something_however_small():
    """pdfminer builds about 14 KB for a font that is not a standard one,
    widths and encoding included, however little the font holds (measured
    2026-12-07). A page listing 6 000 of them was charged nothing."""
    from finbreak.importers.pdf_importer import PdfImporter

    pdf = pikepdf.new()
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name("/X")
    )
    fonts = pikepdf.Dictionary(
        {f"/F{i}": pdf.make_indirect(font.copy()) for i in range(6_000)}
    )
    pdf.add_blank_page(page_size=(612, 792))
    pdf.pages[0].Resources = pikepdf.Dictionary(Font=fonts)
    out = io.BytesIO()
    pdf.save(out)
    with pytest.raises(ValueError, match="far more data"):
        PdfImporter.decrypt_to_plaintext(out.getvalue())


_ORDINARY_FONTS = {
    "to-unicode-basic-plane": lambda pdf: _type1_font(pdf, _codes(65_536)),
    "widths-basic-plane": lambda pdf: _cid_font(pdf, W=pikepdf.Array([0, 65_535, 500])),
    "truetype-basic-plane": lambda pdf: _cid_font(
        pdf, FontDescriptor=_font_file(pdf, _truetype(_format_4_bmp()))
    ),
    "truetype-four-subtables": lambda pdf: _cid_font(
        pdf, FontDescriptor=_font_file(pdf, _truetype_four_tables())
    ),
    "truetype-cjk-supplement": lambda pdf: _cid_font(
        pdf, FontDescriptor=_font_file(pdf, _truetype(_format_12((0x20000, 0x2FFFF))))
    ),
}


@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", list(_ORDINARY_FONTS))
def test_FIBR0562_a_large_real_font_still_opens(kind):
    """A font covering the whole basic plane, or a CJK font's supplementary
    plane, drawn 50 times by a form."""
    from finbreak.importers.pdf_importer import PdfImporter

    PdfImporter.decrypt_to_plaintext(
        _font_pdf(lambda pdf: [_ORDINARY_FONTS[kind](pdf)], form_runs=50)
    )


def _type1_file_font(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    """A Type 1 font with no encoding, so pdfminer reads one from its file."""
    data = b"".join(b"dup %d /A put\n" % code for code in range(256)) * 20
    fontfile = pdf.make_stream(data)
    fontfile.Length1 = len(data)
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name("/NotAStandardFont"),
        FontDescriptor=pikepdf.Dictionary(
            Type=pikepdf.Name.FontDescriptor, Flags=4, FontFile=fontfile
        ),
    )


_FONT_SAMPLES = {
    **_ORDINARY_FONTS,
    "to-unicode-chars-and-lists": lambda pdf: _type1_font(
        pdf,
        _cmap(
            b"2 beginbfchar\n<01> <0041>\n<02> <0042>\nendbfchar\n"
            b"1 beginbfrange\n<10> <12> [<0043> <0044> <0045>]\nendbfrange"
        ),
    ),
    "to-unicode-cid-range": lambda pdf: _type1_font(
        pdf, _cmap(b"1 begincidrange\n<0000> <7FFF> 0\nendcidrange")
    ),
    "to-unicode-long-target": lambda pdf: _type1_font(
        pdf,
        _cmap(b"1 beginbfrange\n<0000> <03FF> <" + b"0041" * 500 + b">\nendbfrange"),
    ),
    "widths-and-differences": lambda pdf: pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name("/NotAStandardFont"),
        Widths=pikepdf.Array([500] * 300),
        Encoding=pikepdf.Dictionary(
            Differences=pikepdf.Array([1] + [pikepdf.Name.A] * 200)
        ),
    ),
    "no-widths-or-encoding": lambda pdf: pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name("/NotAStandardFont"),
    ),
    "type3": lambda pdf: pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type3,
        FontBBox=[0, 0, 1, 1],
        FontMatrix=[0.001, 0, 0, 0.001, 0, 0],
        FirstChar=0,
        Widths=pikepdf.Array([500] * 2000),
    ),
    "type1-file-encoding": _type1_file_font,
    "widths-lists": lambda pdf: _cid_font(
        pdf, W=pikepdf.Array([0, pikepdf.Array([500] * 400), 1000, 1999, 600])
    ),
    "widths-of-arrays": lambda pdf: _cid_font(
        pdf, W=pikepdf.Array([0, 999, pdf.make_indirect(pikepdf.Array([1] * 20))])
    ),
    "vertical-widths": lambda pdf: _cid_font(
        pdf,
        encoding="/Identity-V",
        W2=pikepdf.Array([0, 9999, -1000, 500, 880]),
    ),
    "truetype-two-groups": lambda pdf: _cid_font(
        pdf,
        FontDescriptor=_font_file(pdf, _truetype(_format_12((0, 999), (5000, 9999)))),
    ),
}


@pytest.mark.parametrize("kind", list(_FONT_SAMPLES))
def test_FIBR0562_the_font_charge_is_never_below_what_pdfminer_builds(kind):
    """Each font built by pdfminer itself, its memory measured: the count's
    charge for it is never below what pdfminer kept, or below the most it
    held while building."""
    import gc
    import logging
    import tracemalloc

    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfinterp import PDFResourceManager
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser
    from pdfminer.pdftypes import dict_value

    from finbreak.importers._pdf_count import charge_font

    plain = _font_pdf(lambda pdf: [_FONT_SAMPLES[kind](pdf)])
    page = next(PDFPage.create_pages(PDFDocument(PDFParser(io.BytesIO(plain)))))
    spec = dict_value(dict_value(dict_value(page.resources)["Font"])["F1"])
    logging.disable(logging.WARNING)  # pdfminer warns about the missing boxes
    try:
        gc.collect()
        tracemalloc.start()
        before = tracemalloc.get_traced_memory()[0]
        font = PDFResourceManager().get_font(None, spec)
        kept, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    finally:
        logging.disable(logging.NOTSET)
    assert font is not None
    charged: list[int] = []
    charge_font(spec, charged.append)
    assert sum(charged) >= max(kept, peak) - before
