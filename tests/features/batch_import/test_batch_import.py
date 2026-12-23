"""FIBR-0085 — batch statement import. Enforces tests/features/batch_import/spec.md.

The headless half: everything in ``services/batch_import.py`` that the design
spec's § 4.1 claims is testable without Qt — the SCAN classify/parse/match
ladder, the stored-password ladder, ``cumulative_counts``, the REVIEW
re-derivation, the caps, and the per-file RUN step. INV-3, INV-5, INV-7, INV-8
and INV-14 drive real widgets and live in ``test_batch_import_ui.py``.

Every fixture is synthetic (INV-12): CSV text built in the body, OFX assembled
from the same tag builders the ``ofx_import`` suite uses, and a **fake** decrypt
in place of any locked PDF — no ``.pdf`` bytes are committed under this
directory at all. One leg (FIBR-0252 INV-4) reaches across to the SB suite's
committed ``family_a_zero_fee.pdf``, the way ``tests/features/forecast`` already
does: a real statement PDF is the only thing that can carry a RowError through
the whole scan ladder, and it is synthetic too. No real statement data, no
network (testing.md § 6).
"""

import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from conftest import _PW, _acct
from finbreak.errors import FinbreakError, UserMessage
from finbreak.importers.base import ParseResult, SourceAccountHint
from finbreak.importers.csv_importer import read_header
from finbreak.importers.pdf_importer import (
    PasswordError,
    PdfImporter,
    default_table_index,
    table_to_text,
)
from finbreak.models import AccountType, ColumnMapping, TransactionDraft
from finbreak.repositories.statement_periods import StatementPeriodRepository
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.batch_import import (
    CANCELLED,
    CAP_REACHED,
    BatchFile,
    BatchImportService,
    next_question,
    stored_passwords,
)
from finbreak.services.import_ import ImportPreview, ImportService

pytestmark = pytest.mark.features

_OFX_HEADER = (
    "OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
    "ENCODING:USASCII\r\nCHARSET:1252\r\nCOMPRESSION:NONE\r\nOLDFILEUID:NONE\r\n"
    "NEWFILEUID:NONE\r\n\r\n"
)


@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


_HEADER = ["Date", "Details", "Amount"]
_MAPPING = ColumnMapping("Date", "Details", "Amount", None, None, "%Y-%m-%d", False)

# The SB suite's committed synthetic fixtures — nothing is committed under this
# directory (see the module docstring); FIBR-0252 INV-4 reaches across for the
# one statement that carries a RowError.
_SB_FIXTURES = Path(__file__).parent.parent / "standard_bank_pdf" / "fixtures"


@pytest.fixture
def batch(service) -> BatchImportService:
    # Save the profile the CSV fixtures' header matches, so SCAN resolves their
    # mapping the way a returning user's batch does. An UNmatched header is the
    # mapping question, which belongs to ASK — a widget pass, exercised by
    # INV-3's first leg in the UI suite, not here.
    ImportService(service.vault).save_profile("test layout", _HEADER, _MAPPING)
    return BatchImportService(service.vault)


# -- synthetic fixture builders --------------------------------------------- #


def _csv(rows: list[tuple[str, str, str]]) -> str:
    """A minimal three-column statement CSV — the header the seeded import
    profile-less path maps by hand in the tests below."""
    lines = [",".join(_HEADER)]
    lines += [f"{date},{desc},{amount}" for date, desc, amount in rows]
    return "\n".join(lines) + "\n"


def _write(tmp_path: Path, name: str, rows: list[tuple[str, str, str]]) -> str:
    path = tmp_path / name
    path.write_text(_csv(rows), encoding="utf-8")
    return str(path)


def _rows(n: int, *, day_from: int = 1, tag: str = "a") -> list[tuple[str, str, str]]:
    """``n`` distinct rows. ``tag`` varies the description, so two calls with the
    same ``day_from`` and different tags share no dedup key."""
    return [
        (f"2026-01-{day_from + i:02d}", f"{tag}shop{i}", f"-{i + 1}0.00")
        for i in range(n)
    ]


def _ofx_txn(dtposted: str, trnamt: str, name: str, fitid: str) -> str:
    return (
        "<STMTTRN>\n<TRNTYPE>DEBIT\n"
        f"<DTPOSTED>{dtposted}\n<TRNAMT>{trnamt}\n<NAME>{name}\n<FITID>{fitid}\n"
        "</STMTTRN>\n"
    )


def _ofx_stmt(txns: str, acctid: str, start: str, end: str) -> str:
    return (
        "<BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>\n"
        f"<STMTRS><CURDEF>ZAR<BANKACCTFROM><BANKID>250655<ACCTID>{acctid}"
        "<ACCTTYPE>CHECKING</BANKACCTFROM>\n"
        f"<BANKTRANLIST><DTSTART>{start}\n<DTEND>{end}\n{txns}</BANKTRANLIST>\n"
        f"<LEDGERBAL><BALAMT>0.00<DTASOF>{end}</LEDGERBAL>\n"
        "</STMTRS></STMTTRNRS></BANKMSGSRSV1>"
    )


def _write_ofx(tmp_path: Path, name: str, *statements: str) -> str:
    path = tmp_path / name
    body = _OFX_HEADER + "<OFX>\n" + "\n".join(statements) + "\n</OFX>\n"
    path.write_bytes(body.encode())
    return str(path)


# -- driver helpers ---------------------------------------------------------- #
#
# The widget arms one `QTimer.singleShot(0, self, ...)` per turn (§ 4.7); a
# headless test walks the same per-index steps in a plain loop, so both drive
# byte-identical service code.


def _scan_all(batch, files) -> None:
    index = 0
    while index < len(files):
        index = batch.scan_step(files, index)


def _drain_rescans(batch, files) -> None:
    """Run the re-scans an answer queued, one per call as the wizard's chain
    does between turns (§ 4.7)."""
    while batch.rescan_step(files):
        pass


def _run_all(batch, files) -> None:
    index = 0
    while index < len(files):
        index = batch.run_step(files, index)


def _place(batch, files, account_id: int) -> None:
    """Settle every `needs_account` record on `account_id` — the review-screen
    step every CSV batch needs, since a CSV carries no account number (§ 3
    decision 5)."""
    for record in files:
        if record.outcome == "needs_account":
            batch.set_account(record, account_id)


def _count_rows(conn, account_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE account_id = ?", (account_id,)
    ).fetchone()[0]


# -- INV-1 / INV-2 ----------------------------------------------------------- #


def test_INV1_failure_does_not_abort_batch(service, batch, tmp_path, monkeypatch):
    """A file whose commit raises does not stop the batch — the later files are
    still attempted, and the failure is recorded on the failing record only.

    Breaks when the run step lets the exception out of the per-file call, so the
    chain is never re-armed and files 3..N are silently dropped.
    """
    account = _acct(service)
    paths = [
        _write(tmp_path, "a.csv", _rows(2, day_from=1, tag="a")),
        _write(tmp_path, "b.csv", _rows(2, day_from=5, tag="b")),
        _write(tmp_path, "c.csv", _rows(2, day_from=9, tag="c")),
    ]
    real_commit = ImportService.commit_import

    def wedged(self, preview, period_start, period_end, source_filename, *rest):
        if Path(source_filename).name == "b.csv":
            raise ValueError(UserMessage("this statement could not be committed"))
        return real_commit(
            self, preview, period_start, period_end, source_filename, *rest
        )

    monkeypatch.setattr(ImportService, "commit_import", wedged)

    files = batch.build(paths)
    _scan_all(batch, files)
    _place(batch, files, account)
    batch.review(files)
    _run_all(batch, files)

    outcomes = [record.outcome for record in files]
    assert outcomes == ["committed", "failed", "committed"], (
        f"outcomes = {outcomes}, expected the middle file to fail alone"
    )
    assert "could not be committed" in str(files[1].reason), (
        f"the failed record's reason = {files[1].reason!r}, expected the "
        "commit's own message"
    )
    assert files[0].result is not None and files[2].result is not None, (
        "the files either side of the failure must carry their ImportResult"
    )


def test_INV2_per_file_transaction_boundary(service, batch, tmp_path, monkeypatch):
    """Each file commits in its own transaction: after the mid-batch failure of
    INV-1, the earlier files' rows AND their statement_periods records are
    present, and the failed file has written neither.

    Breaks when the run is wrapped in an outer `owned_transaction`, whose bare
    BEGIN would raise on the first inner call.
    """
    account = _acct(service)
    paths = [
        _write(tmp_path, "a.csv", _rows(2, day_from=1, tag="a")),
        _write(tmp_path, "b.csv", _rows(2, day_from=5, tag="b")),
        _write(tmp_path, "c.csv", _rows(2, day_from=9, tag="c")),
    ]
    real_commit = ImportService.commit_import

    def wedged(self, preview, period_start, period_end, source_filename, *rest):
        if Path(source_filename).name == "b.csv":
            raise ValueError("this statement could not be committed")
        return real_commit(
            self, preview, period_start, period_end, source_filename, *rest
        )

    monkeypatch.setattr(ImportService, "commit_import", wedged)

    files = batch.build(paths)
    _scan_all(batch, files)
    _place(batch, files, account)
    batch.review(files)
    _run_all(batch, files)

    # RE-OPEN the vault before asserting. Querying the connection that did the
    # writing proves nothing about transaction boundaries: the vault runs with
    # `isolation_level = ""`, so that connection can see its OWN uncommitted
    # writes. Against a run wrapped in a single never-committed outer
    # transaction, a same-connection assertion passes and the invariant is
    # vacuous — only a fresh connection reads what actually landed on disk.
    service.lock()
    assert service.unlock(bytearray(_PW)) is True
    conn = service.vault.connection

    assert _count_rows(conn, account) == 4, (
        "only the two surviving files' rows may be present (2 + 2)"
    )
    sources = sorted(
        row[0]
        for row in conn.execute(
            "SELECT source_filename FROM statement_periods WHERE account_id = ?",
            (account,),
        )
    )
    assert sources == ["a.csv", "c.csv"], (
        f"statement_periods = {sources}, expected no row for the failed file"
    )


# -- INV-4 ------------------------------------------------------------------- #


def test_INV4_reviewed_counts_are_the_committed_counts(
    service, batch, tmp_path
) -> None:
    """The New AND Duplicate counts on the review step are what the run
    delivers, for two files in one batch that overlap each other.

    Watched failing twice, per the design spec's § 7: once with
    `cumulative_counts` removed entirely (the second file then reads 8 new · 0
    duplicate, against the empty vault both previews were built for), and once
    with only `new_count` made cumulative (4 new · 0 duplicate — the four shared
    rows vanish from New without appearing under Duplicate, so the row no longer
    accounts for the file's transactions at all). The second assertion below is
    the one that catches the second shape.
    """
    account = _acct(service)
    shared = _rows(4, day_from=1, tag="s")
    first = _write(tmp_path, "jan.csv", shared + _rows(2, day_from=20, tag="x"))
    second = _write(tmp_path, "janfeb.csv", shared + _rows(4, day_from=24, tag="y"))

    files = batch.build([first, second])
    _scan_all(batch, files)
    _place(batch, files, account)
    batch.review(files)

    reviewed = [(f.new_count, f.duplicate_count) for f in files]
    assert reviewed == [(6, 0), (4, 4)], (
        f"reviewed (new, duplicate) = {reviewed}, expected the second file's "
        "four shared rows under Duplicate and not under New"
    )

    _run_all(batch, files)

    for record in files:
        assert record.result is not None, f"{record.path} did not commit"
        assert (record.result.inserted_count, record.result.duplicate_count) == (
            record.new_count,
            record.duplicate_count,
        ), (
            f"{Path(record.path).name}: committed "
            f"({record.result.inserted_count}, {record.result.duplicate_count}) "
            f"!= reviewed ({record.new_count}, {record.duplicate_count})"
        )
    total = _count_rows(service.vault.connection, account)
    assert total == sum(f.new_count for f in files) == 10, (
        f"vault holds {total} rows, expected the sum of the reviewed New counts"
    )


# -- INV-9 ------------------------------------------------------------------- #


def test_INV9_stored_passwords_tried_once_each(service, batch, tmp_path, monkeypatch):
    """Each DISTINCT remembered password is tried at most once per file, before
    any prompt — three accounts, two of them holding the same string.

    Watched failing with the de-duplication removed from `stored_passwords`:
    the working password is the LAST one, so an undeduped ladder makes three
    password-bearing attempts rather than two. The no-password attempt that
    opens the ladder is not counted — asserting a bare total of two would fail
    against conforming code, which makes three calls in all.
    """
    accounts = AccountService(service.vault)
    for name, password in (("A", "alpha"), ("B", "alpha"), ("C", "bravo")):
        account = accounts.add_account(name, AccountType.CURRENT.value)
        accounts.set_pdf_password(account.id, password)

    attempts: list[str] = []

    def fake_decrypt(data, password=None):
        if password:
            attempts.append(password)
        if password != "bravo":
            raise PasswordError("bad password")
        return b"%PDF-plaintext"

    class _StubSb:
        def parse(self, plaintext, exponent, password=None):
            return ParseResult(
                drafts=[TransactionDraft(1, "2026-01-01", -1000, "shop")],
                errors=[],
                period_start="2026-01-01",
                period_end="2026-01-31",
            )

    monkeypatch.setattr(
        "finbreak.services.batch_import.PdfImporter.decrypt_to_plaintext",
        staticmethod(fake_decrypt),
    )
    monkeypatch.setattr(
        "finbreak.services.batch_import.read_pdf",
        lambda plaintext, exponent: _StubSb().parse(plaintext, exponent),
    )

    locked = tmp_path / "locked.pdf"
    locked.write_bytes(b"%PDF-1.7 encrypted")

    files = batch.build([str(locked)])
    _scan_all(batch, files)

    assert attempts == ["alpha", "bravo"], (
        f"password-bearing decrypt attempts = {attempts}, expected each distinct "
        "stored password once, in account order"
    )
    assert files[0].outcome != "needs_password", (
        "a stored password unlocked the file, so no prompt may be raised"
    )


def test_INV9_stored_passwords_dedups_and_keeps_order() -> None:
    """The primitive on its own — the de-duplication INV-9 rests on."""
    stored = {1: "alpha", 2: "alpha", 3: "bravo", 4: None}
    assert stored_passwords(
        [type("A", (), {"id": i})() for i in (1, 2, 3, 4)], stored.get
    ) == ["alpha", "bravo"]


# -- INV-10 ------------------------------------------------------------------ #


def test_INV10_already_imported_is_recomputed_both_ways(service, batch, tmp_path):
    """`already_imported` is re-derived in BOTH directions on every REVIEW pass.

    Three legs, one per way the two-part test can move: an unchanged re-import
    reports `already_imported`; the same span re-issued with extra rows reports
    `ready`; and a record sitting at `already_imported` that is RETARGETED to a
    different account returns to `ready` and commits its rows. The third leg is
    what a one-way `ready -> already_imported` flip loses — silently, since RUN
    commits only `ready` records.
    """
    accounts = AccountService(service.vault)
    first = _acct(service)
    second = accounts.add_account("Second", AccountType.CURRENT.value).id
    rows = _rows(3, day_from=1, tag="r")
    path = _write(tmp_path, "jan.csv", rows)

    # Land it once, so the span and its rows exist.
    files = batch.build([path])
    _scan_all(batch, files)
    _place(batch, files, first)
    batch.review(files)
    _run_all(batch, files)
    assert files[0].outcome == "committed"

    # Leg 1 — the identical file again: the span exists and nothing is new.
    again = batch.build([path])
    _scan_all(batch, again)
    _place(batch, again, first)
    batch.review(again)
    assert again[0].outcome == "already_imported", (
        f"outcome = {again[0].outcome}, expected the unchanged re-import to "
        "report already_imported"
    )

    # Leg 2 — the same span re-issued with three extra transactions.
    reissued = _write(
        tmp_path, "jan-reissued.csv", rows + _rows(3, day_from=1, tag="extra")
    )
    grown = batch.build([reissued])
    _scan_all(batch, grown)
    _place(batch, grown, first)
    batch.review(grown)
    assert grown[0].outcome == "ready", (
        f"outcome = {grown[0].outcome}, expected a re-issue carrying new rows "
        "over the same dates to stay importable"
    )

    # Leg 3 — retarget the already_imported record to the OTHER account.
    batch.set_account(again[0], second)
    batch.review(again)
    assert again[0].outcome == "ready", (
        f"outcome = {again[0].outcome}, expected a retargeted record to return "
        "to ready — a one-way flip strands it unimportable forever"
    )
    _run_all(batch, again)
    assert _count_rows(service.vault.connection, second) == 3, (
        "the retargeted record's rows must land in the account it now names"
    )


def test_INV10_a_peers_retarget_returns_a_record_to_ready(service, batch, tmp_path):
    """The transition `review` alone must make — and the one leg 3 above cannot.

    Leg 3 calls `set_account` on the very record it then checks, and
    `set_account` already sets `ready` itself, so a one-way `review` (flip to
    `already_imported`, never back) passes it. The move that ONLY `review` can
    make is on a record nobody touched: X is `already_imported` because a batch
    PEER claimed its drafts, the peer is retargeted elsewhere, X's cumulative
    new count rises again, and X must return to `ready`.

    Under a one-way derivation X stays `already_imported` forever and RUN — which
    commits only `ready` records — drops it without a word. That is the silent
    data loss INV-10 exists for.
    """
    accounts = AccountService(service.vault)
    first = _acct(service)
    second = accounts.add_account("Second", AccountType.CURRENT.value).id

    # An earlier import records the SPAN for `first` while carrying different
    # rows — so the span-exists half of the two-part test holds for P and X
    # without their rows being in the vault.
    # The SAME date span as P and X below (three rows from 2026-01-01), with
    # different descriptions — so it records the span without contributing any
    # matching dedup key. A shorter file would record a DIFFERENT span and
    # `id_for_span` would miss, leaving X plain `ready`.
    span_only = _write(tmp_path, "span.csv", _rows(3, day_from=1, tag="z"))
    seed = batch.build([span_only])
    _scan_all(batch, seed)
    _place(batch, seed, first)
    batch.review(seed)
    _run_all(batch, seed)

    # P and X are identical files covering that same span.
    shared = _rows(3, day_from=1, tag="p")
    peer = _write(tmp_path, "p.csv", shared)
    twin = _write(tmp_path, "x.csv", shared)
    files = batch.build([peer, twin])
    _scan_all(batch, files)
    _place(batch, files, first)
    batch.review(files)

    p, x = files
    assert (p.outcome, x.outcome) == ("ready", "already_imported"), (
        f"outcomes = {(p.outcome, x.outcome)} — the precondition is that X is "
        "already_imported ONLY because its peer claimed the same drafts"
    )

    # Retarget the PEER. Nothing touches X.
    batch.set_account(p, second)
    batch.review(files)

    assert x.outcome == "ready", (
        f"X's outcome = {x.outcome}. Its peer moved to another account, so its "
        "rows are new again — a one-way derivation strands it unimportable"
    )
    _run_all(batch, files)
    assert x.result is not None and x.result.inserted_count == 3, (
        "X must commit the rows the review screen said it would"
    )


# -- INV-11 ------------------------------------------------------------------ #


def test_INV11_batch_caps(service, batch, tmp_path, monkeypatch):
    """Both caps bind, and neither raises.

    Leg 1 pins that the file cap counts SELECTED FILES and is applied before
    anything is read: the 201 paths do not exist, so a build that touched the
    disk would report `failed`, not `not_attempted`. Leg 2 drives the draft cap
    with a small stand-in — INV-11 proves the cap is enforced, not that 200,000
    is the right number (design spec § 11).
    """
    # Leg 1 — over the file cap. The refusal must SURVIVE THE SCAN: marking the
    # records in `build` and then letting the chain read them anyway leaves the
    # cap purely decorative. Real, REAL files here, so "nothing was read" is
    # observable as `parsed is None` rather than as an incidental failure.
    over = [
        _write(tmp_path, f"over{i:03d}.csv", _rows(1, day_from=1, tag=f"o{i}"))
        for i in range(201)
    ]
    refused = batch.build(over)
    assert len(refused) == 201
    assert {record.outcome for record in refused} == {"not_attempted"}
    assert "limit" in str(refused[0].reason), (
        f"reason = {refused[0].reason!r}, expected it to name the size limit"
    )
    _scan_all(batch, refused)
    assert {record.outcome for record in refused} == {"not_attempted"}, (
        "the scan re-scanned a refused batch — the file cap is decorative if "
        "SCAN does not honour it"
    )
    assert all(record.parsed is None for record in refused), (
        "a refused file must never be read, let alone parsed and held in memory"
    )

    # Leg 1b — the boundary. EXACTLY the cap is allowed; a `>=` comparison here
    # would refuse a legitimate 200-file batch, which is a user-visible bug the
    # over-cap leg alone cannot see.
    at_cap = [str(tmp_path / f"over{i:03d}.csv") for i in range(200)]
    assert {r.outcome for r in batch.build(at_cap)} == {"waiting"}, (
        "a selection of exactly the cap is allowed through"
    )

    # Leg 2 — the draft cap. `>=` before each file, per INV-11's "once 200,000
    # are held"; the stand-in is small because INV-11 proves the cap is
    # enforced, not that 200,000 is well chosen (design spec § 11).
    monkeypatch.setattr("finbreak.services.batch_import._MAX_BATCH_DRAFTS", 4)
    paths = [
        _write(tmp_path, f"{n}.csv", _rows(2, day_from=1 + 4 * i, tag=n))
        for i, n in enumerate(("a", "b", "c"))
    ]
    files = batch.build(paths)
    _scan_all(batch, files)

    # 2 drafts after a (< 4, so b is scanned), 4 after b (>= 4, so c is not).
    # This pins the comparison as well as the cap: under `>` rather than `>=`,
    # c would be scanned too.
    assert files[2].outcome == "not_attempted", (
        f"outcome = {files[2].outcome}, expected the scan to stop once the "
        "draft cap was reached"
    )
    assert "limit" in str(files[2].reason)
    assert files[0].parsed is not None and files[1].parsed is not None, (
        "the files scanned before the cap keep their parse"
    )
    assert files[2].parsed is None, "the capped file must not have been read"


def test_INV11_the_draft_cap_binds_an_answered_file_too(
    service, batch, tmp_path, monkeypatch
):
    """§ 4.3: an answered file "runs the rest of the ladder, INCLUDING the
    draft-cap check".

    The cap lives on the scan STEP, but ASK re-enters the ladder through
    `answer`, which is a different door. Without the check there, a batch of
    unmapped CSVs walks past the cap by one file per question answered — the
    memory bound § 10 argues for is then not a bound at all.
    """
    monkeypatch.setattr("finbreak.services.batch_import._MAX_BATCH_DRAFTS", 3)
    # An unmatched header, so this file is a mapping QUESTION rather than a scan.
    # Names chosen so the UNMAPPED file sorts FIRST: it must reach
    # `needs_mapping` while the batch is still under the cap, and the big file
    # must push it over afterwards. Reversed, the scan cap refuses the odd file
    # before it can become a question and the ASK door is never exercised.
    odd = tmp_path / "a-odd.csv"
    odd.write_text("When,What,How much\n2026-01-02,shop,-10.00\n", encoding="utf-8")
    paths = [str(odd), _write(tmp_path, "b-big.csv", _rows(4, day_from=1, tag="b"))]

    files = batch.build(paths)
    _scan_all(batch, files)
    held = batch.draft_total(files)
    assert held >= 3, "precondition: the first file alone already reaches the cap"

    pending = next_question(files)
    assert pending is not None and pending.outcome == "needs_mapping"
    batch.answer(
        files,
        pending,
        ColumnMapping("When", "What", "How much", None, None, "%Y-%m-%d", False),
    )

    assert batch.draft_total(files) == held, (
        f"drafts grew {held} -> {batch.draft_total(files)} — an answered file "
        "parsed past the cap the scan had already stopped at"
    )
    assert pending.outcome == "not_attempted", (
        f"outcome = {pending.outcome}, expected the answered file to be refused "
        "by the same cap the scan honours"
    )


def test_INV3_nothing_is_importable_until_every_file_is_settled(
    service, batch, tmp_path
):
    """`Import all` must stay off while ANY record is still unsettled —
    including one merely `waiting` to be scanned.

    This is the headless half of INV-3, and it is what stops RUN starting
    mid-SCAN. The batch table is on screen from the first scan turn (§ 6), so a
    button enabled the moment file 1 matches is a button the user can press
    while thirty files are still unread: the run then commits against a review
    table showing New = 0 for every row (nothing has been counted yet), which is
    a direct INV-4 breach, and every later file is silently never asked.

    An OFX file is used because it carries its own account number and so reaches
    `ready` unaided — a CSV always stops at `needs_account`, which would gate the
    button on a different clause and make the test vacuous.
    """
    accounts = AccountService(service.vault)
    accounts.add_account("One", AccountType.CURRENT.value, account_number="000123456")

    matched = _write_ofx(
        tmp_path,
        "bank.ofx",
        _ofx_stmt(
            _ofx_txn("20260105", "-10.00", "shop one", "F1"),
            "000123456",
            "20260101",
            "20260131",
        ),
    )
    later = _write(tmp_path, "zz-later.csv", _rows(2, day_from=10, tag="l"))

    files = batch.build([matched, later])
    index = batch.scan_step(files, 0)  # ONE turn: file 1 only
    assert files[0].outcome == "ready", "precondition: the OFX matched its account"
    assert files[index].outcome == "waiting", "precondition: file 2 is unscanned"

    assert not BatchImportService.can_import(files), (
        "Import all was live with a file still waiting to be scanned — RUN can "
        "then start while the SCAN chain is still armed"
    )


# -- INV-13 ------------------------------------------------------------------ #


def test_INV13_undated_file_fails_before_commit(service, batch, tmp_path, monkeypatch):
    """A record whose parse yields EITHER period endpoint None never reaches
    `commit_import` — two legs, one per endpoint, since both are independently
    `str | None`.

    Breaks when either endpoint is passed through: it reaches
    `ImportService._validate_span`, whose `date.fromisoformat(None)` surfaces
    "period endpoints must be valid ISO-8601 dates" — a message about malformed
    dates for a file that had none at all. Guarding only `period_start` leaves
    the second leg red.
    """
    account = _acct(service)
    commits: list[str] = []
    real_commit = ImportService.commit_import

    def counting(self, preview, period_start, period_end, source_filename, *rest):
        commits.append(source_filename)
        return real_commit(
            self, preview, period_start, period_end, source_filename, *rest
        )

    monkeypatch.setattr(ImportService, "commit_import", counting)

    # Leg 1 — a real CSV whose every date is unparseable, so the parse yields no
    # dated row and both endpoints come back None.
    undated = _write(tmp_path, "undated.csv", [("not-a-date", "shop", "-10.00")] * 2)
    files = batch.build([undated])
    _scan_all(batch, files)
    assert files[0].outcome == "failed", (
        f"outcome = {files[0].outcome}, expected an undated file to fail at SCAN"
    )
    assert "date" in str(files[0].reason).lower(), (
        f"reason = {files[0].reason!r}, expected it to name the absent dates"
    )

    # Leg 2 — a start with no end. Only a synthetic ParseResult can produce it:
    # a real parse sets both endpoints or neither.
    class _HalfDated:
        def parse(self, text, mapping, exponent):
            return ParseResult(
                drafts=[TransactionDraft(1, "2026-01-01", -1000, "shop")],
                errors=[],
                period_start="2026-01-01",
                period_end=None,
            )

    monkeypatch.setattr("finbreak.services.batch_import.CsvImporter", _HalfDated)
    half = _write(tmp_path, "half.csv", _rows(1))
    files = batch.build([half])
    _scan_all(batch, files)
    _place(batch, files, account)
    batch.review(files)
    _run_all(batch, files)

    assert files[0].outcome == "failed", (
        f"outcome = {files[0].outcome}, expected a half-dated parse to fail too"
    )
    assert commits == [], (
        f"commit_import was called for {commits}, expected an undated record "
        "never to reach it"
    )


# -- INV-15 ------------------------------------------------------------------ #


def test_INV15_multi_statement_ofx_fans_out(service, batch, tmp_path):
    """One OFX file carrying N statements produces N records, each with its own
    account, preview and review row. No statement is discarded.

    Breaks when SCAN stores `OfxImporter.parse`'s LIST into the single `parsed`
    slot and keeps only `[0]` — which reads as natural, because every other
    format returns one ParseResult.
    """
    accounts = AccountService(service.vault)
    one = accounts.add_account(
        "One", AccountType.CURRENT.value, account_number="000123456"
    ).id
    two = accounts.add_account(
        "Two", AccountType.SAVINGS.value, account_number="000999888"
    ).id

    path = _write_ofx(
        tmp_path,
        "bank.ofx",
        _ofx_stmt(
            _ofx_txn("20260105", "-10.00", "shop one", "F1"),
            "000123456",
            "20260101",
            "20260131",
        ),
        _ofx_stmt(
            _ofx_txn("20260206", "-20.00", "shop two", "F2")
            + _ofx_txn("20260207", "-30.00", "shop three", "F3"),
            "000999888",
            "20260201",
            "20260228",
        ),
    )

    files = batch.build([path])
    _scan_all(batch, files)

    assert len(files) == 2, (
        f"{len(files)} record(s) for a two-statement OFX — every statement after "
        "the first was discarded"
    )
    assert [f.statement_index for f in files] == [0, 1]
    assert [f.path for f in files] == [path, path], (
        "both records share the file they were fanned out of"
    )
    assert {f.account_id for f in files} == {one, two}, (
        f"account_ids = {[f.account_id for f in files]}, expected each statement "
        "matched to its own account by its printed number"
    )

    batch.review(files)
    _run_all(batch, files)

    conn = service.vault.connection
    assert (_count_rows(conn, one), _count_rows(conn, two)) == (1, 2), (
        "each statement's rows land in its own account"
    )
    periods = StatementPeriodRepository(conn)
    assert periods.id_for_span(one, "2026-01-01", "2026-01-31") is not None
    assert periods.id_for_span(two, "2026-02-01", "2026-02-28") is not None


# -- FIBR-0252 INV-4 (service half) ------------------------------------------ #


def test_FIBR0252_error_count_is_set_for_a_standard_bank_file(service, batch):
    """FIBR-0252 INV-4 — a Standard Bank file with an unimportable row lands a
    non-zero `error_count` on its record.

    `error_count` is a FIBR-0085 § 4.2 deliverable that had no test at all, and
    on the Standard Bank path it was a constant zero: `_settle_parse` sets it
    from `len(parsed.errors)`, and `StandardBankImporter.parse` returned `[]`.

    Goes through the REAL `PdfImporter.decrypt_to_plaintext` via `_scan_pdf` —
    the fixture is unencrypted, so the `password=None` rung of the ladder returns
    usable plaintext and this suite's fake decrypt is not involved.

    The rendered half of INV-4 is `test_batch_import_ui.py::
    test_FIBR0252_errors_column_shows_the_count`: `BatchReviewWidget._number`
    returns `""` for a zero, so the field and its rendering are separate claims
    and only the second is what the user sees.
    """
    # Not discarded by accident: `_acct` creates nothing, it returns the seeded
    # account's id. Calling it asserts the vault HAS an account, which is the
    # precondition for `match_account` to run at all.
    _acct(service)
    files = batch.build([str(_SB_FIXTURES / "family_a_zero_fee.pdf")])
    _scan_all(batch, files)

    assert len(files) == 1
    assert files[0].error_count == 1, (
        f"error_count = {files[0].error_count} — the statement's waived-fee row "
        "was dropped without being counted"
    )


def test_FIBR0474_wrong_bank_keeps_the_create_prefill(
    service, batch, tmp_path, monkeypatch
):
    """FIBR-0086 §4.6 offers Create from ``no_match`` AND ``wrong_bank``. The
    review-screen test drives OFX, which names no bank, so only this leg sees
    the second outcome: the statement's number is on file, at another bank.
    The read is stubbed because every committed Standard Bank fixture prints an
    all-zero number, which matching treats as no number at all."""
    from finbreak.importers.base import SourceAccountHint

    printed = SourceAccountHint(number="447556667", bank="Standard Bank")
    monkeypatch.setattr(
        "finbreak.services.batch_import.PdfImporter.decrypt_to_plaintext",
        staticmethod(lambda data, password=None: b"%PDF-1.7 plain"),
    )
    monkeypatch.setattr(
        "finbreak.services.batch_import.read_pdf",
        lambda plaintext, exponent: ParseResult(
            drafts=[TransactionDraft(1, "2026-03-05", -1000, "Fake Row")],
            errors=[],
            period_start="2026-03-01",
            period_end="2026-03-31",
            source_account=printed,
        ),
    )
    AccountService(service.vault).add_account(
        "Elsewhere",
        AccountType.CURRENT.value,
        account_number="447556667",
        bank="Nedbank",
    )
    statement = tmp_path / "statement.pdf"
    statement.write_bytes(b"%PDF-1.7")

    files = batch.build([str(statement)])
    _scan_all(batch, files)
    assert files[0].outcome == "needs_account"
    assert files[0].hint == printed


def test_FIBR0085_4_4_an_answered_password_unlocks_the_rest_of_the_batch(
    batch, tmp_path, monkeypatch
) -> None:
    """Section 4.4's headline promise: a password typed during this run joins the
    list for every later file BEFORE any further prompting.

    Its stated reason is that a first batch of thirty same-bank PDFs is
    otherwise thirty prompts -- an unattended feature asking thirty questions.

    The ordering defeated it. The UI runs SCAN over the WHOLE list before the
    first prompt, so every locked file is already `needs_password` by the time
    anything joins `_run_passwords`; the list is empty for the entire scan pass.
    `answer` then re-scanned only the ONE record it was handed, and
    `next_question` hands out the next blocked record without re-running its
    ladder -- so the only entry the list ever contributed was the password just
    typed for the record being re-scanned, which `pending_password` already
    held.

    Three same-password files: answering the first must settle all three.
    """
    prompts: list[str] = []

    def fake_decrypt(data: bytes, password: str | None) -> bytes:
        prompts.append(password or "")
        if password != "sesame":
            raise PasswordError("wrong password")
        return b"%PDF-1.7 plain"

    class _StubSb:
        @staticmethod
        def parse(data, exponent, password=None):
            return ParseResult(
                drafts=[TransactionDraft(1, "2026-01-05", -1000, "Fake Row")],
                errors=[],
                period_start="2026-01-01",
                period_end="2026-01-31",
            )

    monkeypatch.setattr(
        "finbreak.services.batch_import.PdfImporter.decrypt_to_plaintext",
        staticmethod(fake_decrypt),
    )
    monkeypatch.setattr(
        "finbreak.services.batch_import.read_pdf",
        lambda plaintext, exponent: _StubSb().parse(plaintext, exponent),
    )

    paths = []
    for n in range(3):
        p = tmp_path / f"locked{n}.pdf"
        p.write_bytes(b"%PDF-1.7 encrypted")
        paths.append(str(p))

    files = batch.build(paths)
    _scan_all(batch, files)
    assert [f.outcome for f in files] == ["needs_password"] * 3, (
        "precondition: SCAN must block all three before the first prompt -- that "
        "ordering is what the defect turned on"
    )

    # The user answers the FIRST question only.
    asked = next_question(files)
    assert asked is not None
    batch.answer(files, asked, "sesame")
    _drain_rescans(batch, files)  # § 4.7: one per turn

    assert next_question(files) is None, (
        "one answered password must settle the whole same-password batch; a "
        "second question here is the thirty-prompts failure 4.4 forbids"
    )
    assert not [f for f in files if f.outcome == "needs_password"]


def test_FIBR0319_an_answered_mapping_settles_the_rest_of_the_batch(
    batch, service, tmp_path
) -> None:
    """The twin of § 4.4's password promise, and it fails the same way.

    SCAN runs over the WHOLE list before the first question, so every CSV whose
    header matched no profile is already `needs_mapping` by the time the user
    answers one. The wizard saves the profile BEFORE calling `answer`
    (`_on_map_next` saves, then answers), so `match_profile` would resolve for
    every file sharing that header -- but `answer` re-scanned only the ONE
    record it was handed, and `next_question` hands out the next blocked record
    without re-running its ladder. `match_profile` was consulted once per file
    at scan time and never again.

    § 4.3's decision 1 is what this is measured against: re-asking a question
    already answered is babysitting.
    """
    odd_header = "When,What,How much"
    paths = []
    for n in range(3):
        p = tmp_path / f"odd{n}.csv"
        p.write_text(
            f"{odd_header}\n2026-01-0{n + 1},shop{n},-1{n}.00\n", encoding="utf-8"
        )
        paths.append(str(p))

    files = batch.build(paths)
    _scan_all(batch, files)
    assert [f.outcome for f in files] == ["needs_mapping"] * 3, (
        "precondition: SCAN must block all three before the first question -- "
        "that ordering is what the defect turns on"
    )

    asked = next_question(files)
    assert asked is not None

    # What the wizard does, in its order: save the profile, THEN answer.
    mapping = ColumnMapping("When", "What", "How much", None, None, "%Y-%m-%d", False)
    ImportService(service.vault).save_profile(
        "odd layout", odd_header.split(","), mapping
    )
    batch.answer(files, asked, mapping)
    _drain_rescans(batch, files)  # § 4.7: one per turn

    assert next_question(files) is None, (
        "one answered mapping must settle the whole same-header batch; a second "
        "question here is the thirty-prompts failure the password half already "
        "fixed for its own question"
    )
    assert not [f for f in files if f.outcome == "needs_mapping"]


def test_FIBR0319_the_mapping_retry_leaves_already_settled_records_alone(
    batch, service, tmp_path
) -> None:
    """The retry re-scans only records still blocked on a MAPPING.

    Without that guard it would reset every other record to `waiting` and scan
    it again -- including one the user has already given an account on the
    review screen, and one already resolved to `already_imported`, which the
    service's own comment calls the silent data loss INV-10 exists to stop.
    Found by mutation_probe: dropping the outcome test survived the leg above,
    which has three files in the SAME state and so cannot see it.
    """
    settled = _write(tmp_path, "a-known.csv", _rows(2, day_from=1, tag="k"))
    odd = tmp_path / "b-odd.csv"
    odd.write_text("When,What,How much\n2026-02-01,shop,-10.00\n", encoding="utf-8")

    files = batch.build([settled, str(odd)])
    _scan_all(batch, files)

    known, unmapped = files
    assert unmapped.outcome == "needs_mapping", "precondition: the odd header blocks"

    # The state that a re-scan actually destroys: an account the USER chose on
    # the review screen. `_settle_parse` re-runs `match_account`, which does not
    # know that choice, so a re-scan drops the record back to `needs_account`.
    # A record that merely auto-matched re-scans to the same answer and would
    # make this leg vacuous.
    assert known.outcome == "needs_account", (
        "precondition: the known file must be awaiting an account, or the "
        "review-screen answer this leg protects does not exist here.\n"
        f"  actual:   {known.outcome!r}"
    )
    batch.set_account(known, _acct(service))
    before_outcome = known.outcome
    before_account = known.account_id
    assert before_outcome == "ready", (
        "precondition: setting the account must settle the record, or there is "
        "nothing settled for the retry to disturb.\n"
        f"  actual:   {before_outcome!r}"
    )

    mapping = ColumnMapping("When", "What", "How much", None, None, "%Y-%m-%d", False)
    ImportService(service.vault).save_profile(
        "odd layout", ["When", "What", "How much"], mapping
    )
    batch.answer(files, unmapped, mapping)

    assert known.outcome == before_outcome and known.account_id == before_account, (
        "answering one file's mapping re-scanned a record that was already "
        "settled, dropping it back to needs_account -- which is the account the "
        "user chose on the review screen going missing.\n"
        f"  expected: {before_outcome!r} pointing at account {before_account}\n"
        f"  actual:   {known.outcome!r} pointing at {known.account_id}"
    )


def test_FIBR0319_the_password_retry_leaves_already_settled_records_alone(
    batch, service, tmp_path, monkeypatch
) -> None:
    """The same guard on the password side, which nothing measured.

    Found while pinning the mapping twin: dropping `other.outcome !=
    "needs_password"` from `_retry_blocked_on_password` survived the whole
    suite, because its own leg uses three files in the SAME state. The hazard
    is identical -- `_settle_parse` re-runs `match_account`, which knows
    nothing of a choice made on the review screen, so a re-scan drops that
    record back to `needs_account`.
    """

    def fake_decrypt(data: bytes, password: str | None) -> bytes:
        if password != "sesame":
            raise PasswordError("wrong password")
        return b"%PDF-1.7 plain"

    class _StubSb:
        @staticmethod
        def parse(data, exponent, password=None):
            return ParseResult(
                drafts=[TransactionDraft(1, "2026-03-05", -1000, "Fake Row")],
                errors=[],
                period_start="2026-03-01",
                period_end="2026-03-31",
            )

    monkeypatch.setattr(
        "finbreak.services.batch_import.PdfImporter.decrypt_to_plaintext",
        staticmethod(fake_decrypt),
    )
    monkeypatch.setattr(
        "finbreak.services.batch_import.read_pdf",
        lambda plaintext, exponent: _StubSb().parse(plaintext, exponent),
    )

    locked = tmp_path / "b-locked.pdf"
    locked.write_bytes(b"%PDF-1.7 encrypted")
    known = _write(tmp_path, "a-known.csv", _rows(2, day_from=1, tag="p"))

    files = batch.build([known, str(locked)])
    _scan_all(batch, files)
    csv_record, pdf_record = files

    assert pdf_record.outcome == "needs_password", "precondition: the PDF blocks"
    assert csv_record.outcome == "needs_account", (
        "precondition: the CSV must be awaiting an account.\n"
        f"  actual:   {csv_record.outcome!r}"
    )
    batch.set_account(csv_record, _acct(service))
    before_outcome = csv_record.outcome
    before_account = csv_record.account_id
    assert before_outcome == "ready", "precondition: setting the account settles it"

    batch.answer(files, pdf_record, "sesame")

    assert (
        csv_record.outcome == before_outcome and csv_record.account_id == before_account
    ), (
        "answering one file's password re-scanned a settled record, dropping "
        "it back to needs_account -- the account the user chose on the review "
        "screen going missing.\n"
        f"  expected: {before_outcome!r} pointing at account {before_account}\n"
        f"  actual:   {csv_record.outcome!r} pointing at {csv_record.account_id}"
    )


def _stub_locked_pdfs(monkeypatch, password: str = "sesame") -> None:
    """Every PDF opens with ``password`` alone and parses to one draft."""

    def fake_decrypt(data: bytes, given: str | None) -> bytes:
        if given != password:
            raise PasswordError("wrong password")
        return b"%PDF-1.7 plain"

    class _StubSb:
        @staticmethod
        def parse(data, exponent, password=None):
            return ParseResult(
                drafts=[TransactionDraft(1, "2026-03-05", -1000, "Fake Row")],
                errors=[],
                period_start="2026-03-01",
                period_end="2026-03-31",
            )

    monkeypatch.setattr(
        "finbreak.services.batch_import.PdfImporter.decrypt_to_plaintext",
        staticmethod(fake_decrypt),
    )
    monkeypatch.setattr(
        "finbreak.services.batch_import.read_pdf",
        lambda plaintext, exponent: _StubSb().parse(plaintext, exponent),
    )


def test_row21_the_password_retry_honours_the_draft_cap(
    batch, tmp_path, monkeypatch
) -> None:
    """Audit 2026-09-27 row 21: one answered password re-scans every other
    locked file, and that retry called `scan` directly — which has no cap
    check — so a batch of locked PDFs walked past INV-11's draft bound."""
    monkeypatch.setattr("finbreak.services.batch_import._MAX_BATCH_DRAFTS", 2)
    _stub_locked_pdfs(monkeypatch)
    paths = []
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        (tmp_path / name).write_bytes(b"%PDF-1.7 encrypted")
        paths.append(str(tmp_path / name))
    files = batch.build(paths)
    _scan_all(batch, files)
    assert [f.outcome for f in files] == ["needs_password"] * 3, "precondition"

    batch.answer(files, files[0], "sesame")
    _drain_rescans(batch, files)  # § 4.7: one per turn

    assert batch.draft_total(files) == 2, "the retry stopped at the cap"
    assert files[2].outcome == "not_attempted"
    assert files[2].reason == CAP_REACHED


def test_row21_a_typed_password_does_not_outlive_its_batch(
    batch, tmp_path, monkeypatch
) -> None:
    """§ 4.4: a password typed during a run is held "for the run only". It was
    held for the service's life, which is the wizard's, so the next batch's
    locked files were silently unlocked with it."""
    _stub_locked_pdfs(monkeypatch)
    first = tmp_path / "first.pdf"
    first.write_bytes(b"%PDF-1.7 encrypted")
    files = batch.build([str(first)])
    _scan_all(batch, files)
    batch.answer(files, files[0], "sesame")
    assert files[0].outcome != "needs_password", "precondition: it unlocked"

    second = tmp_path / "second.pdf"
    second.write_bytes(b"%PDF-1.7 encrypted")
    files = batch.build([str(second)])
    _scan_all(batch, files)
    assert files[0].outcome == "needs_password", (
        "a new batch asks again rather than reusing the last batch's password"
    )


def test_FIBR0407_an_answer_scans_one_file_and_queues_the_rest(
    batch, tmp_path, monkeypatch
) -> None:
    """§ 4.7: one file per event-loop turn. ``answer`` re-scanned every other
    locked file inside the one slot the reply arrived on, freezing the window
    for the whole batch. It now scans the answered file and queues the others
    for ``rescan_step``, which the wizard runs one per turn."""
    _stub_locked_pdfs(monkeypatch)
    paths = []
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        (tmp_path / name).write_bytes(b"%PDF-1.7 encrypted")
        paths.append(str(tmp_path / name))
    files = batch.build(paths)
    _scan_all(batch, files)

    scanned: list[str] = []
    real_scan = type(batch).scan

    def counting_scan(self, record):
        scanned.append(record.path)
        return real_scan(self, record)

    monkeypatch.setattr(type(batch), "scan", counting_scan)
    batch.answer(files, files[0], "sesame")
    assert scanned == [files[0].path], "an answer scans only the answered file"

    assert batch.rescan_step(files) is True
    assert batch.rescan_step(files) is True
    assert batch.rescan_step(files) is False
    assert len(scanned) == 3
    assert next_question(files) is None


def test_FIBR0407_a_rescan_tries_only_the_new_password(
    batch, tmp_path, monkeypatch
) -> None:
    """INV-9: each distinct remembered password is tried at most once per file,
    and only before the user is prompted. The re-scan after an answer ran the
    whole ladder again, retrying every stored password on every locked file
    after every prompt."""
    attempts: dict[str, list[str | None]] = {}

    def fake_decrypt(data: bytes, password: str | None) -> bytes:
        attempts.setdefault(data.decode(), []).append(password)
        if password != "sesame":
            raise PasswordError("wrong password")
        return b"%PDF-1.7 plain"

    _stub_locked_pdfs(monkeypatch)
    monkeypatch.setattr(
        "finbreak.services.batch_import.PdfImporter.decrypt_to_plaintext",
        staticmethod(fake_decrypt),
    )
    monkeypatch.setattr(
        batch, "_password_ladder", lambda: ["stored-one", *batch._run_passwords]
    )
    paths = []
    for name in ("a", "b"):
        (tmp_path / f"{name}.pdf").write_bytes(name.encode())
        paths.append(str(tmp_path / f"{name}.pdf"))
    files = batch.build(paths)
    _scan_all(batch, files)
    batch.answer(files, files[0], "sesame")
    _drain_rescans(batch, files)

    assert attempts["b"] == [None, "stored-one", "sesame"], attempts["b"]


def test_FIBR0407_a_failed_file_leaves_a_log_line_naming_only_the_error_type(
    batch, tmp_path, monkeypatch, caplog
) -> None:
    """``_fail`` and ``_commit`` dropped the exception without a trace, so a
    report line had nothing behind it in the log. The TYPE is logged and never
    the message, which can carry a statement's own text."""
    import logging

    def boom(*_a, **_k):
        raise ValueError("Salary ACME 12 345.67 -- statement text")

    monkeypatch.setattr(type(batch), "_scan_csv", boom)
    (tmp_path / "a.csv").write_text("x")
    files = batch.build([str(tmp_path / "a.csv")])
    with caplog.at_level(logging.WARNING, logger="finbreak.services.batch_import"):
        _scan_all(batch, files)

    assert files[0].outcome == "failed"
    assert "ValueError" in caplog.text
    assert "statement text" not in caplog.text and "ACME" not in caplog.text


def test_FIBR0407_a_failed_retarget_leaves_the_account_where_it_was(
    batch, monkeypatch
) -> None:
    """``set_account`` pointed the record at the new account BEFORE building its
    preview, so a raise left the account shown on screen and the preview's
    target apart -- the wrong-account shape INV-5 exists to stop."""
    from finbreak.services.batch_import import BatchFile

    record = BatchFile(path="/tmp/a.pdf")
    record.parsed = ParseResult(
        drafts=[TransactionDraft(1, "2026-03-05", -1000, "Fake Row")],
        errors=[],
        period_start="2026-03-01",
        period_end="2026-03-31",
    )
    record.outcome = "needs_account"

    def refuse(*_a, **_k):
        raise ValueError("the account was deleted meanwhile")

    monkeypatch.setattr(batch._imports, "preview_result", refuse)
    with pytest.raises(ValueError):
        batch.set_account(record, 42)
    assert record.account_id is None


# -- INV-16 ------------------------------------------------------------------ #


def test_INV16_remembered_password_written_only_on_commit(service, batch, tmp_path):
    """A Remember-ticked password is written only for a file RUN commits, and
    only to the account it commits to; Cancel before RUN writes none
    (FIBR-0427).

    Breaks when the write happens as the destination settles, in
    ``set_account``: Cancel then keeps a password the review step promises to
    discard, and a retargeted file writes to every account it visited.
    """
    accounts = AccountService(service.vault)
    first = _acct(service)
    second = accounts.add_account("Second", AccountType.CURRENT.value).id
    files = batch.build([_write(tmp_path, "a.csv", _rows(2, tag="a"))])
    _scan_all(batch, files)
    record = files[0]
    record.pending_password, record.remember_password = "s3cret", True

    batch.set_account(record, first)
    batch.set_account(record, second)
    assert accounts.get_pdf_password(first) is None
    assert accounts.get_pdf_password(second) is None, "written before RUN"

    batch.review(files)
    _run_all(batch, files)
    assert record.outcome == "committed"
    assert accounts.get_pdf_password(second) == "s3cret"
    assert accounts.get_pdf_password(first) is None, "written to a visited account"

    # A second batch, abandoned before RUN the way Cancel does it.
    third = accounts.add_account("Third", AccountType.CURRENT.value).id
    files = batch.build([_write(tmp_path, "b.csv", _rows(2, day_from=9, tag="b"))])
    _scan_all(batch, files)
    files[0].pending_password, files[0].remember_password = "other", True
    batch.set_account(files[0], third)
    batch.stop_from(files, 0, CANCELLED)
    batch.discard_passwords()
    assert accounts.get_pdf_password(third) is None


def test_INV1_failed_password_write_leaves_the_file_committed(
    service, batch, tmp_path, monkeypatch
):
    """The RUN-time password write has its own handler: a write that raises is
    logged, the committed file stays ``committed``, and the batch goes on
    (§ 4.3, INV-1)."""
    account = _acct(service)
    files = batch.build(
        [
            _write(tmp_path, "a.csv", _rows(2, tag="a")),
            _write(tmp_path, "b.csv", _rows(2, day_from=9, tag="b")),
        ]
    )
    _scan_all(batch, files)
    _place(batch, files, account)
    files[0].pending_password, files[0].remember_password = "s3cret", True

    def wedged(*_a, **_k):
        raise FinbreakError("the vault refused the write")

    monkeypatch.setattr(batch._accounts, "set_pdf_password", wedged)
    batch.review(files)
    _run_all(batch, files)
    assert [r.outcome for r in files] == ["committed", "committed"]


def test_FIBR0470_a_pdf_from_another_bank_is_opened_once(monkeypatch):
    """``read_pdf`` tries the Standard Bank reader first, then the generic table
    reader. Each opened the PDF itself, so another bank's statement had its pages
    parsed twice; on a long statement that was most of the wait (FIBR-0470).
    Both readers now share one opened document."""
    import pdfplumber

    from finbreak.importers.pdf_importer import PdfImporter
    from finbreak.services.import_ import read_pdf

    pdf_path = (
        Path(__file__).parents[1] / "pdf_import" / "fixtures" / "single_table.pdf"
    )
    plaintext = PdfImporter.decrypt_to_plaintext(pdf_path.read_bytes())
    expected = PdfImporter().candidate_tables(plaintext)

    real_open = pdfplumber.open
    opens: list[object] = []

    def counted(*args, **kwargs):
        opens.append(args)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(pdfplumber, "open", counted)
    assert read_pdf(plaintext, 2) == expected, "precondition: a generic table read"
    assert len(opens) == 1, f"the PDF was opened {len(opens)} times, not once"


def test_FIBR0479_a_held_password_stays_out_of_the_record_s_printed_form():
    """A record's repr reaches log lines, assertion diffs and debuggers; the
    password held for it until commit must not appear there."""
    record = BatchFile(path="/statements/june.pdf", pending_password="pw-FIBR0479")
    assert record.pending_password == "pw-FIBR0479", "precondition: it is held"
    assert "pw-FIBR0479" not in repr(record)


def test_FIBR0483_statement_contents_stay_out_of_the_record_s_printed_form():
    """A record's repr reaches log lines, assertion diffs and debuggers; the
    statement's text, rows and printed account number must not appear there."""
    record = BatchFile(
        path="/statements/june.pdf",
        source_text="Date,Amount,Description\n2026-06-01,-10.00,src-FIBR0483",
        parsed=ParseResult(
            [TransactionDraft(1, "2026-06-01", -1000, "parsed-FIBR0483")],
            [],
            None,
            None,
        ),
        preview=ImportPreview(
            1,
            [TransactionDraft(1, "2026-06-01", -1000, "preview-FIBR0483")],
            [],
            1,
            0,
            None,
            None,
        ),
        hint=SourceAccountHint(number="hint-FIBR0483"),
    )
    printed = repr(record)
    for marker in (
        "src-FIBR0483",
        "parsed-FIBR0483",
        "preview-FIBR0483",
        "hint-FIBR0483",
    ):
        assert marker not in printed, f"{marker} is in the record's repr"


# --------------------------------------------------------------------------- #
# FIBR-0494 — the batch's held text is bounded
# --------------------------------------------------------------------------- #
def _unmapped(tmp_path: Path, count: int, body_rows: int = 1) -> list[str]:
    paths = []
    for n in range(count):
        p = tmp_path / f"odd{n}.csv"
        rows = "".join(
            f"2026-01-0{n + 1},shop{n}x{r},-1{n}.00\n" for r in range(body_rows)
        )
        p.write_text("When,What,How much\n" + rows, encoding="utf-8")
        paths.append(str(p))
    return paths


def test_FIBR0494_a_parsed_record_lets_go_of_its_text(batch, service, tmp_path):
    """Every record kept its whole decoded file for the rest of the run, held
    by neither batch cap; once parsed, nothing reads it again."""
    ImportService(service.vault).save_profile("plain", _HEADER, _MAPPING)
    files = batch.build([_write(tmp_path, "a.csv", _rows(3))])
    _scan_all(batch, files)
    assert files[0].parsed is not None, "precondition: the file was parsed"
    assert files[0].source_text is None


def test_FIBR0494_an_unnamed_answer_still_maps_the_same_layout(batch, tmp_path):
    """The answered record's text now goes once it parses, and the same-layout
    retry reads its header: the header must be taken before the text goes."""
    files = batch.build(_unmapped(tmp_path, 3))
    _scan_all(batch, files)
    asked = next_question(files)
    assert asked is not None
    batch.answer(
        files,
        asked,
        ColumnMapping("When", "What", "How much", None, None, "%Y-%m-%d", False),
    )
    _drain_rescans(batch, files)
    assert next_question(files) is None, "a same-layout file was asked about again"
    # Not asked is not enough: failed or skipped files are not asked about either.
    assert [f.outcome for f in files] == ["needs_account"] * 3


def test_FIBR0494_the_batch_stops_once_its_held_text_reaches_the_cap(
    batch, tmp_path, monkeypatch
):
    """200 unmapped 16 MiB CSVs passed both caps and held about 3.2 GiB at
    once: a file with no drafts adds nothing to the draft cap."""
    paths = _unmapped(tmp_path, 3, body_rows=20)
    one_file = len(Path(paths[0]).read_text(encoding="utf-8"))
    monkeypatch.setattr(
        "finbreak.services.batch_import._MAX_BATCH_HELD_BYTES",
        2 * one_file,
        raising=False,
    )
    files = batch.build(paths)
    _scan_all(batch, files)
    assert [f.outcome for f in files[:2]] == ["needs_mapping"] * 2
    assert files[2].outcome == "not_attempted", (
        f"outcome = {files[2].outcome}: the scan read a file past the held-text cap"
    )
    assert "limit" in str(files[2].reason)


def test_FIBR0494_an_answer_honours_the_held_text_cap(batch, tmp_path, monkeypatch):
    """ASK is a second door into the ladder (§ 4.3), and each door checks
    every memory cap, not only the draft cap."""
    first = tmp_path / "a.csv"
    first.write_text("When,What,How much\n2026-01-01,shop,-1.00\n", encoding="utf-8")
    second = tmp_path / "b.csv"
    second.write_text("On,Item,Sum\n2026-01-02,shop,-2.00\n", encoding="utf-8")
    files = batch.build([str(first), str(second)])
    _scan_all(batch, files)
    assert [f.outcome for f in files] == ["needs_mapping"] * 2, "precondition"
    # The cap is what the two waiting files hold, measured by the service's own
    # meter, so the first answer trips it.
    monkeypatch.setattr(
        "finbreak.services.batch_import._MAX_BATCH_HELD_BYTES",
        batch.held_bytes(files),
        raising=False,
    )
    batch.answer(
        files,
        files[0],
        ColumnMapping("When", "What", "How much", None, None, "%Y-%m-%d", False),
    )
    assert files[0].outcome == "not_attempted", files[0].outcome
    # FIBR-0548: the refused record lets go of its text (§ 4.3), so the meter
    # drops and the cap refuses that one record, not every later answer.
    assert files[0].source_text is None, "the refused record kept its text"
    batch.answer(
        files,
        files[1],
        ColumnMapping("On", "Item", "Sum", None, None, "%Y-%m-%d", False),
    )
    assert files[1].outcome != "not_attempted", (
        "one cap trip refused every later answer"
    )


# -- FIBR-0548 / FIBR-0502 ---------------------------------------------------- #


def _unmapped_csv(tmp_path: Path, name: str, extra: str = "") -> str:
    """A CSV no saved profile matches, so SCAN leaves it waiting for a mapping."""
    path = tmp_path / name
    path.write_text(
        f"When,What,How much\n2026-01-01,shop{extra},-1.00\n", encoding="utf-8"
    )
    return str(path)


def test_FIBR0548_every_exit_from_the_wait_lets_go_of_the_text(
    batch, tmp_path, monkeypatch
):
    """A record leaving needs_mapping other than by a parse — declined, refused
    by a cap at a re-scan, or stopped by an error — must not keep its text, or
    the held meter counts a file nothing will ever read (§ 4.3)."""
    files = batch.build([_unmapped_csv(tmp_path, f"{n}.csv") for n in "abc"])
    _scan_all(batch, files)
    assert [f.outcome for f in files] == ["needs_mapping"] * 3, "precondition"

    batch.answer(files, files[0], None)
    assert files[0].outcome == "skipped"
    assert files[0].source_text is None, "a declined record kept its text"

    files[1].rescan = True
    monkeypatch.setattr(
        "finbreak.services.batch_import._MAX_BATCH_HELD_BYTES", 0, raising=False
    )
    batch.rescan_step(files)
    assert files[1].outcome == "not_attempted"
    assert files[1].source_text is None, "a cap-refused re-scan kept its text"

    BatchImportService.stop_on_error(files, None)
    assert files[2].outcome == "not_attempted"
    assert files[2].source_text is None, "a record stopped by an error kept its text"


def test_FIBR0548_the_held_meter_counts_memory_not_characters(batch, tmp_path):
    """Python stores a whole string at four bytes a character once it holds one
    character outside the Basic Multilingual Plane, so a character count lets
    the 256 MiB cap admit about 1 GiB."""
    files = batch.build([_unmapped_csv(tmp_path, "a.csv", extra="\U0001f600" * 50)])
    _scan_all(batch, files)
    text = files[0].source_text
    assert text is not None, "precondition: the file waits for a mapping"
    assert batch.held_bytes(files) >= 4 * len(text), batch.held_bytes(files)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_FIBR0548_a_named_pipe_does_not_block_the_batch_sniff(batch, tmp_path):
    """Batch SCAN sniffs a file with no known extension by reading its head.
    A named pipe blocks a plain open() until something writes to it, which
    froze the window before the FIBR-0494 regular-file check was reached."""
    from finbreak.importers.sniff import looks_like_ofx, looks_like_pdf

    pipe = tmp_path / "statement"
    os.mkfifo(pipe)
    answered = threading.Event()

    def sniff() -> None:
        looks_like_ofx(str(pipe))
        looks_like_pdf(str(pipe))
        answered.set()

    worker = threading.Thread(target=sniff, daemon=True)
    worker.start()
    if not answered.wait(5):
        # Release the blocked open() so the thread can end.
        os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(5)
        pytest.fail("sniffing a named pipe blocked")

    files = batch.build([str(pipe)])
    _scan_all(batch, files)
    assert files[0].outcome == "failed", files[0].outcome


def test_FIBR0502_a_re_entered_scan_leaves_a_parsed_record_alone(batch, tmp_path):
    """A chain that steps over a record already parsed must not parse it again:
    a multi-statement OFX would splice its statements in a second time."""
    path = _write_ofx(
        tmp_path,
        "bank.ofx",
        _ofx_stmt(
            _ofx_txn("20260105", "-10.00", "one", "F1"), "1", "20260101", "20260131"
        ),
        _ofx_stmt(
            _ofx_txn("20260206", "-20.00", "two", "F2"), "2", "20260201", "20260228"
        ),
    )
    files = batch.build([path])
    _scan_all(batch, files)
    assert len(files) == 2, "precondition: one record per statement"
    parsed = [f.parsed for f in files]

    batch.scan_step(files, 0)

    assert len(files) == 2, f"{len(files)} records: the OFX fanned out again"
    assert all(f.parsed is p for f, p in zip(files, parsed, strict=True))


def test_FIBR0502_an_error_stop_keeps_a_committed_record(tmp_path):
    """A file whose rows landed stays committed when an error stops the batch;
    reporting it "Not imported" would be false."""
    landed, waiting = BatchFile(path="/tmp/a.pdf"), BatchFile(path="/tmp/b.pdf")
    landed.outcome, waiting.outcome = "committed", "ready"

    BatchImportService.stop_on_error([landed, waiting], landed)

    assert landed.outcome == "committed", landed.outcome
    assert waiting.outcome == "not_attempted", waiting.outcome


# -- FIBR-0552 ---------------------------------------------------------------- #

_TABLE_PDF = Path(__file__).parent.parent / "pdf_import" / "fixtures"


def _two_table_pdfs(tmp_path: Path) -> list[str]:
    paths = []
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes((_TABLE_PDF / "single_table.pdf").read_bytes())
        paths.append(str(tmp_path / name))
    return paths


def test_FIBR0552_a_worker_read_pdf_lets_go_of_its_text_once_parsed(service, tmp_path):
    """The wizard reads a PDF on a worker and settles it afterwards; that route
    must drop the parsed file's text just as an inline scan does."""
    deferred = BatchImportService(service.vault, defer_pdf_reads=True)
    files = deferred.build(_two_table_pdfs(tmp_path)[:1])
    _scan_all(deferred, files)
    pending = deferred.take_pdf_read(files)
    assert pending is not None, "precondition: the PDF waits to be read"
    record, job = pending
    tables = job()
    assert isinstance(tables, list), "precondition: a generic table read"
    header = read_header(table_to_text(tables[default_table_index(tables)]))
    date, details, amount = header[:3]
    mapping = ColumnMapping(date, details, amount, None, None, "%Y-%m-%d", False)
    ImportService(service.vault).save_profile("table", header, mapping)

    deferred.settle_pdf_read(record, tables)

    assert record.parsed is not None, "precondition: the file was parsed"
    assert record.source_text is None, "the parsed file's text was kept"


def test_FIBR0552_the_held_cap_counts_decrypted_pdf_bytes(
    service, tmp_path, monkeypatch
):
    """A decrypted PDF waiting for its worker read is held in memory, so it
    counts towards the cap like text does."""
    deferred = BatchImportService(service.vault, defer_pdf_reads=True)
    paths = _two_table_pdfs(tmp_path)
    plaintext = PdfImporter.decrypt_to_plaintext(Path(paths[0]).read_bytes())
    monkeypatch.setattr(
        "finbreak.services.batch_import._MAX_BATCH_HELD_BYTES", len(plaintext)
    )
    files = deferred.build(paths)

    _scan_all(deferred, files)

    assert files[0].plaintext is not None, "precondition: the first PDF is held"
    assert files[1].outcome == "not_attempted", files[1].outcome
