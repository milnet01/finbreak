"""FIBR-0086 — the wizard half (INV-7, INV-7a).

Driven through OFX, which carries its account id natively and so reaches the
match path with no PDF fixture. Every account number here is invented (INV-8).

The row that matters is INV-7a. Seeding the destination combo *after* the preview
is built, under a ``QSignalBlocker``, suppresses ``currentIndexChanged`` — so
``_on_confirm_account_changed`` never runs, ``retarget`` is never called, and
``commit_import`` persists a preview aimed at the previous account while the
screen reads "Matched account number …". That is the wrong-account commit this
whole feature exists to prevent, and only the match → seed → preview ordering
stops it.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from conftest import _PW, wait_for_pdf_read
from finbreak.repositories.transactions import TransactionRepository
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService

pytestmark = pytest.mark.features

_OFX_HEADER = (
    "OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
    "ENCODING:USASCII\r\nCHARSET:1252\r\nCOMPRESSION:NONE\r\nOLDFILEUID:NONE\r\n"
    "NEWFILEUID:NONE\r\n\r\n"
)


def _stmt_body(acctid: str, fitid: str) -> str:
    """One ``<STMTTRNRS>`` carrying ``acctid`` as its account id."""
    return (
        "<STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>\n"
        f"<STMTRS><CURDEF>ZAR<BANKACCTFROM><BANKID>250655<ACCTID>{acctid}"
        "<ACCTTYPE>CHECKING</BANKACCTFROM>\n"
        "<BANKTRANLIST><DTSTART>20260101\n<DTEND>20260131\n"
        "<STMTTRN>\n<TRNTYPE>DEBIT\n<DTPOSTED>20260105\n<TRNAMT>-10.00\n"
        f"<NAME>Coffee\n<FITID>{fitid}\n</STMTTRN>\n</BANKTRANLIST>\n"
        "<LEDGERBAL><BALAMT>0.00<DTASOF>20260131</LEDGERBAL>\n"
        "</STMTRS></STMTTRNRS>"
    )


def _ofx(acctid: str) -> bytes:
    """A one-transaction bank statement carrying ``acctid`` as its account id."""
    return (
        _OFX_HEADER
        + "<OFX>\n<BANKMSGSRSV1>"
        + _stmt_body(acctid, "a1")
        + "</BANKMSGSRSV1>\n</OFX>\n"
    ).encode()


@pytest.fixture()
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


def _accounts(service: AuthService) -> AccountService:
    return AccountService(service.vault)


def _wizard(qtbot, service, pick_account_id: int):
    """A wizard whose PICK-step choice is ``pick_account_id``.

    The pick is deliberately the *wrong* account in the matched tests, so a green
    assertion proves auto-detect moved the selection rather than the seeding from
    step 0 happening to be right.
    """
    from finbreak.ui.import_wizard import ImportWizardWidget

    widget = ImportWizardWidget(service)
    qtbot.addWidget(widget)
    widget._account_combo.setCurrentIndex(
        widget._account_combo.findData(pick_account_id)
    )
    return widget


def _write(tmp_path: Path, data: bytes) -> str:
    path = tmp_path / "stmt.ofx"
    path.write_bytes(data)
    return str(path)


# --- INV-7 -------------------------------------------------------------------


def test_match_preselects_but_does_not_commit(qtbot, service, tmp_path):
    """A match changes the default, not the flow: the preview step is shown and
    nothing is written until the user presses Import."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    target = svc.add_account("Savings", "savings", account_number="22 333 444 5").id

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("223334445")))

    # Pre-selected: the combo moved off the pick-step account onto the match.
    assert widget._confirm_account_combo.currentData() == target
    # ...and still on the preview step, with nothing persisted.
    assert widget._stack.currentIndex() == 2
    txns = TransactionRepository(service.vault.connection)
    assert txns.count_for_account(target) == 0
    assert txns.count_for_account(seeded) == 0


def test_each_outcome_explains_itself_on_screen(qtbot, service, tmp_path):
    """§1's goal is a match made "with a visible statement of *why*".

    Without this, deleting the whole labelling body leaves every other test green:
    the only other label assertion is a negative one, and it passes vacuously
    because a fresh file pick already hid the label.
    """
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.add_account("Savings", "savings", account_number="22 333 444 5")

    widget = _wizard(qtbot, service, seeded)

    # Grouped on the statement, stored unspaced on the account: they normalise
    # alike, so this still matches — and the label must show the GROUPED form.
    widget._select_file(_write(tmp_path, _ofx("22 333 444 5")))
    assert not widget._account_match_label.isHidden()
    # Rendered AS PRINTED, not as the normalised key — the number on screen must
    # be the one the user can read off the paper statement.
    assert "22 333 444 5" in widget._account_match_label.text()
    assert "223334445" not in widget._account_match_label.text()

    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))
    assert not widget._account_match_label.isHidden()
    assert "99 888 777 6" in widget._account_match_label.text()

    svc.add_account("Savings 2", "savings", account_number="0223334445")
    widget._select_file(_write(tmp_path, _ofx("223334445")))
    assert not widget._account_match_label.isHidden()
    assert "more than one" in widget._account_match_label.text()


def test_a_manual_override_retires_the_match_explanation(qtbot, service, tmp_path):
    """Once the user re-points the destination themselves, the explanation no
    longer describes it — and this is the final, irreversible screen."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.add_account("Savings", "savings", account_number="22 333 444 5")

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("223334445")))
    assert not widget._account_match_label.isHidden(), "fixture: expected a match"

    widget._confirm_account_combo.setCurrentIndex(
        widget._confirm_account_combo.findData(seeded)
    )

    assert widget._account_match_label.isHidden()
    assert widget._create_account_button.isHidden()
    assert widget._preview is not None
    assert widget._preview.account_id == seeded


# --- INV-7a ------------------------------------------------------------------


def test_preview_account_matches_displayed_account(qtbot, service, tmp_path):
    """The money row: the preview was computed for the account on screen.

    Goes red if the combo is seeded from the match after ``preview_result`` under
    a blocker — the combo would show the matched account while ``_preview`` stayed
    pointed at the pick-step one, and ``commit_import`` persists ``_preview``.
    """
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    target = svc.add_account("Savings", "savings", account_number="22 333 444 5").id
    assert seeded != target, "the fixture must start on the WRONG account"

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("223334445")))

    assert widget._preview is not None
    assert widget._preview.account_id == widget._confirm_account_combo.currentData()
    assert widget._preview.account_id == target


# --- the degraded outcomes leave the selection alone -------------------------


def test_no_match_leaves_the_pick_step_selection(qtbot, service, tmp_path):
    """Zero matches must not guess — the combo keeps what the pick step gave it."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.add_account("Savings", "savings", account_number="22 333 444 5")

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    assert widget._confirm_account_combo.currentData() == seeded
    assert widget._preview is not None
    assert widget._preview.account_id == seeded
    # ...and creation is offered, prefilled from the statement (§4.6).
    assert not widget._create_account_button.isHidden()


def test_creation_is_offered_only_on_no_match(qtbot, service, tmp_path):
    """`no_number` must never reach the create form.

    A masked or unreadable number would otherwise become an account's permanently
    stored number. CSV carries no number at all, which is the same outcome.
    """
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.add_account("Savings", "savings", account_number="22 333 444 5")

    widget = _wizard(qtbot, service, seeded)
    # An OFX whose account id is masked -> no_number, not no_match.
    widget._select_file(_write(tmp_path, _ofx("xxxx4445")))

    assert widget._create_account_button.isHidden()
    assert widget._account_match_label.isHidden(), "no_number shows no label at all"
    assert widget._confirm_account_combo.currentData() == seeded


def test_a_fresh_pick_drops_the_previous_files_create_offer(qtbot, service, tmp_path):
    """The CSV path never runs the match, so a stale offer would survive into it."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))
    assert not widget._create_account_button.isHidden(), "fixture: expected no_match"

    csv = tmp_path / "next.csv"
    csv.write_text("date,amount,description\n2026-01-05,-10.00,Coffee\n")
    widget._select_file(str(csv))

    assert widget._create_account_button.isHidden()
    assert widget._pending_hint is None


def _open_create_dialog(widget):
    """Click Create and return the live dialog.

    ``show_modal`` is deliberately non-blocking (FIBR-0065 D1) — it shows the
    dialog and wires ``accepted``, rather than returning a code — so the real
    dialog is reachable as a child and the test can drive it. Stubbing the helper
    instead would hide its actual signature, which is how the first draft of this
    suite passed against a call that could not work.
    """
    from finbreak.ui.account_create import CreateAccountDialog

    widget._create_account_button.click()
    dialog = widget.findChild(CreateAccountDialog)
    assert dialog is not None, "Create did not open the dialog"
    return dialog


def test_created_account_receives_the_preview(qtbot, service, tmp_path):
    """Creating from `no_match` retargets the preview onto the new account.

    The mirror image of INV-7a: the preview already exists when this button is
    pressed, so the combo update must NOT be blocked — the signal is what reaches
    `retarget`. Blocking here would leave the preview on the old account while the
    combo showed the new one.
    """
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))
    assert widget._preview is not None
    assert widget._preview.account_id == seeded

    # Stand in for the user: type the name OFX cannot supply, then accept. The
    # prefilled number is left exactly as the dialog received it.
    dialog = _open_create_dialog(widget)
    assert dialog.entered_number() == "99 888 777 6", "prefilled as printed"
    dialog._name.setText("New Savings")
    # OFX determines no type, so the user picks one (FIBR-0086 § 4.6).
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    dialog.accept()

    created = [a for a in svc.list_accounts() if a.id != seeded]
    assert len(created) == 1
    new_id = created[0].id
    # Stored AS PRINTED, not as the normalised key.
    assert created[0].account_number == "99 888 777 6"
    # A Bank box left blank stores NULL (FIBR-0283 INV-12).
    assert created[0].bank is None
    assert widget._confirm_account_combo.currentData() == new_id
    assert widget._preview.account_id == new_id, "the preview followed the new account"


def test_FIBR0283_INV8_wizard_combos_label_an_account_with_its_bank(qtbot, service):
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.add_account("Cheque", "current", bank="Nedbank")
    widget = _wizard(qtbot, service, seeded)
    for combo in (widget._account_combo, widget._confirm_account_combo):
        texts = [combo.itemText(i) for i in range(combo.count())]
        assert "Cheque (Nedbank)" in texts, texts
        assert "Default" in texts, texts


def test_FIBR0283_INV12_create_stores_the_bank_and_labels_the_new_item(
    qtbot, service, tmp_path
):
    """The bank typed in the Create dialog is stored, the dialog suggests the
    vault's banks, and both combos name the new account with its bank."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.update_account(
        seeded,
        "Default",
        "current",
        account_number=None,
        note=None,
        bank="Absa",
        currency="ZAR",
    )
    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    dialog = _open_create_dialog(widget)
    suggestions = dialog._bank.completer().model().stringList()
    assert suggestions == svc.bank_suggestions(), suggestions
    dialog._name.setText("New Savings")
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    dialog._bank.setText(" Nedbank ")
    dialog.accept()

    created = next(a for a in svc.list_accounts() if a.name == "New Savings")
    assert created.bank == "Nedbank"
    for combo in (widget._account_combo, widget._confirm_account_combo):
        index = combo.findData(created.id)
        assert combo.itemText(index) == "New Savings (Nedbank)"


def test_FIBR0283_create_after_a_lock_is_silent(qtbot, service, tmp_path, monkeypatch):
    """The suggestions read in Create meets a locked vault silently, like every
    sibling slot here: no dialog, no exception out of the slot."""
    from finbreak.errors import VaultLockedError
    from finbreak.ui.account_create import CreateAccountDialog

    seeded = _accounts(service).list_accounts()[0].id
    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    def locked(_self):
        raise VaultLockedError("locked")

    monkeypatch.setattr(AccountService, "bank_suggestions", locked)
    widget._on_create_account()
    assert widget.findChild(CreateAccountDialog) is None


def test_FIBR0283_INV8_password_prompt_names_the_bank(qtbot, service):
    """The PDF-password prompt names the account the way the combo shows it
    (spec § 4.3's password-prompt row)."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    cheque = svc.add_account("Cheque", "current", bank="Nedbank").id
    widget = _wizard(qtbot, service, seeded)
    combo = widget._confirm_account_combo
    combo.setCurrentIndex(combo.findData(cheque))
    assert widget._account_name() == "Cheque (Nedbank)"


def test_create_with_no_name_surfaces_the_error(qtbot, service, tmp_path):
    """OFX and families B/D print no name, so the box arrives empty and the user
    must fill it. Accepting anyway must say so, not fail silently."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    dialog = _open_create_dialog(widget)
    assert dialog.entered_name() == "", "OFX carries no name to prefill"
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    dialog.accept()

    assert len(svc.list_accounts()) == 1, "nothing created"
    assert "name" in widget._error.text().lower()
    # Still offered, so the user can correct it rather than losing the path.
    assert not widget._create_account_button.isHidden()


def test_standard_bank_pdf_matches_before_it_previews(qtbot, service):
    """INV-7a on the PDF path — the feature's PRIMARY target.

    Families A, B and D are PDF-only; the corpus behind this design contains zero
    OFX files. So locking the ordering on OFX alone leaves the path that actually
    matters unguarded: reordering `_continue_after_decrypt` so the match runs after
    `_show_preview` is the wrong-account commit, and it would ship green.

    Asserts the ORDER of the two calls, the property §4.5 makes load-bearing.
    This fixture's all-zeros number normalises to empty, so it matches nothing;
    the numbered fixture's test below follows a match through to Import.
    """
    calls: list[str] = []
    svc = _accounts(service)
    widget = _wizard(qtbot, service, svc.list_accounts()[0].id)

    real_match = widget._apply_account_match
    real_preview = widget._imports.preview_result

    def spy_match(result):
        calls.append("match")
        return real_match(result)

    def spy_preview(result, account_id):
        calls.append("preview")
        return real_preview(result, account_id)

    widget._apply_account_match = spy_match
    widget._imports.preview_result = spy_preview

    pdf = (
        Path(__file__).resolve().parents[1]
        / "standard_bank_pdf"
        / "fixtures"
        / "family_a_current.pdf"
    ).read_bytes()
    widget._continue_after_decrypt(pdf)
    wait_for_pdf_read(qtbot, widget)

    assert calls == ["match", "preview"], (
        "the match must be seeded into the combo BEFORE the preview is built "
        "against it; reversed, commit_import persists a preview aimed at the "
        "previous account while the screen names the matched one"
    )
    # ...and the preview really was built for whatever the combo ended up showing.
    assert widget._preview is not None
    assert widget._preview.account_id == widget._confirm_account_combo.currentData()


def test_standard_bank_pdf_imports_into_the_account_it_names(qtbot, service):
    """A Standard Bank PDF's printed number reaches the account holding it: the
    wizard selects that account over the picked one, and Import files its rows."""
    svc = _accounts(service)
    picked = svc.list_accounts()[0].id
    target = svc.add_account("Savings", "savings", account_number="111111111").id
    widget = _wizard(qtbot, service, picked)
    pdf = (
        Path(__file__).resolve().parents[1]
        / "standard_bank_pdf"
        / "fixtures"
        / "family_a_numbered.pdf"
    ).read_bytes()

    widget._continue_after_decrypt(pdf)
    wait_for_pdf_read(qtbot, widget)
    assert widget._confirm_account_combo.currentData() == target
    widget._import_button.click()

    rows = TransactionRepository(service.vault.connection).list_all()
    assert [row.account_id for row in rows] == [target] * 3


def test_a_second_ofx_statement_does_not_inherit_the_first_ones_match(
    qtbot, service, tmp_path
):
    """A multi-statement OFX must not file statement 2 under statement 1's match.

    `_apply_account_match` runs again per statement, and on a non-matched outcome
    "leave the combo alone" is only the same as "the pick step's account" on the
    FIRST statement. On the second it may still hold the account auto-matched for
    the first — an app-made guess drawn from a different statement's number, shown
    with no label to explain it.
    """
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    matched = svc.add_account("Savings", "savings", account_number="22 333 444 5").id

    # Statement 0 matches Savings; statement 1 carries a number nothing matches.
    two = (
        _OFX_HEADER
        + "<OFX>\n<BANKMSGSRSV1>\n"
        + _stmt_body("223334445", "a1")
        + _stmt_body("99 888 777 6", "b1")
        + "</BANKMSGSRSV1>\n</OFX>\n"
    ).encode()

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, two))
    assert widget._confirm_account_combo.currentData() == matched, (
        "fixture: st.0 matched"
    )

    widget._ofx_statement_combo.setCurrentIndex(1)

    assert widget._confirm_account_combo.currentData() == seeded, (
        "statement 1 matched nothing, so it must fall back to the PICK STEP's "
        "account — not stay on the account statement 0 was matched to"
    )
    assert widget._preview is not None
    assert widget._preview.account_id == seeded


def test_create_dialog_prefills_from_the_statement(qapp) -> None:
    """Family B determines the type; family A does not (it spans three types).

    Takes ``qapp``: it builds dialogs, and without the fixture it only passed
    when an earlier test in the same worker had made the QApplication."""
    from finbreak.ui.account_create import CreateAccountDialog

    loan = CreateAccountDialog(number="447556667", name=None, family="B")
    assert loan.entered_number() == "447556667"
    assert loan.entered_name() == ""
    assert loan.entered_type() == "home_loan"

    current = CreateAccountDialog(
        number="11 222 333 4", name="PRESTIGE CURRENT ACCOUNT", family="A"
    )
    assert current.entered_name() == "PRESTIGE CURRENT ACCOUNT"
    assert current.entered_type() is None, "family A infers nothing; the user picks"


def test_ambiguous_leaves_the_pick_step_selection(qtbot, service, tmp_path):
    """Two accounts on one number is the case a first-candidate-wins implementation
    would resolve silently and wrongly. Stored in two spellings so the collision
    has to survive normalisation."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.add_account("Savings", "savings", account_number="22 333 444 5")
    svc.add_account("Savings 2", "savings", account_number="0223334445")

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("223334445")))

    assert widget._confirm_account_combo.currentData() == seeded
    assert widget._preview is not None
    assert widget._preview.account_id == seeded


def test_FIBR0407_family_a_create_makes_the_user_pick_a_type(qtbot):
    """FIBR-0086 § 4.6: family A spans current, savings and revolving credit,
    "so it yields no type and the user picks". The combo fell to its first
    entry, Current, so an OK without looking filed a savings account as one."""
    from PySide6.QtWidgets import QDialogButtonBox

    from finbreak.models import AccountType
    from finbreak.ui.account_create import CreateAccountDialog

    dialog = CreateAccountDialog(number="1234", name="PURESAVE", family="A")
    qtbot.addWidget(dialog)
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    ok = box.button(QDialogButtonBox.StandardButton.Ok)

    assert dialog._type.currentData() is None
    assert not ok.isEnabled(), "OK must wait for a type to be chosen"
    dialog._type.setCurrentIndex(dialog._type.findData(AccountType.SAVINGS.value))
    assert ok.isEnabled()
    assert dialog.entered_type() == AccountType.SAVINGS

    loan = CreateAccountDialog(number="447556667", name=None, family="B")
    qtbot.addWidget(loan)
    loan_box = loan.findChild(QDialogButtonBox)
    assert loan_box is not None
    loan_ok = loan_box.button(QDialogButtonBox.StandardButton.Ok)
    assert loan_ok.isEnabled(), "a family that determines the type needs no pick"


@pytest.mark.parametrize("keep_number", [True, False])
def test_FIBR0408_create_it_shows_its_confirmation(
    qtbot, service, tmp_path, keep_number
):
    """FIBR-0086 § 4.6: after "Create it" the wizard says what was stored - the
    matched number, or that the account has none. Selecting the new account in
    the combo fires the override handler, which hides the label, and the text
    then went into a hidden label."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))
    dialog = _open_create_dialog(widget)
    dialog._name.setText("New Savings")
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    if not keep_number:
        dialog._number.clear()
    dialog.accept()

    label = widget._account_match_label
    assert not label.isHidden(), f"hidden: {label.text()!r}"
    expected = "99 888 777 6" if keep_number else "no account number"
    assert expected in label.text(), label.text()


# --- FIBR-0284: the account's bank (INV-15, INV-16) --------------------------


def _ofx_names_standard_bank(monkeypatch) -> None:
    """Make the OFX reader name a bank on its hint, as the Standard Bank reader
    does. OFX itself reads no bank (FIBR-0086 § 4.1), and the committed Standard
    Bank PDF fixtures print an all-zeros number that cannot match, so this is the
    one route that reaches the wizard with a matchable number AND a bank."""
    import functools

    from finbreak.importers import ofx_importer
    from finbreak.importers.base import SourceAccountHint

    monkeypatch.setattr(
        ofx_importer,
        "SourceAccountHint",
        functools.partial(SourceAccountHint, bank="Standard Bank"),
    )


def test_wrong_bank_keeps_the_pick_and_offers_create(
    qtbot, service, tmp_path, monkeypatch
):
    """INV-15. The only account on the statement's number is at another bank: a
    collision, not a match. The destination stays where the pick step put it,
    the label says why, and Create is offered."""
    _ofx_names_standard_bank(monkeypatch)
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    svc.add_account(
        "Savings", "savings", account_number="22 333 444 5", bank="Other Bank"
    )

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("223334445")))

    assert widget._confirm_account_combo.currentData() == seeded
    assert widget._preview is not None
    assert widget._preview.account_id == seeded
    label = widget._account_match_label
    assert not label.isHidden()
    assert "different bank" in label.text(), label.text()
    assert "Standard Bank" in label.text(), label.text()
    assert not widget._create_account_button.isHidden()


def test_create_prefills_the_statements_bank(qtbot, service, tmp_path, monkeypatch):
    """INV-16, the wizard half. Accepting Create with the Bank box untouched
    stores the bank the statement named."""
    _ofx_names_standard_bank(monkeypatch)
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    dialog = _open_create_dialog(widget)
    assert dialog.entered_bank() == "Standard Bank"
    dialog._name.setText("New Savings")
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    dialog.accept()

    created = next(a for a in svc.list_accounts() if a.name == "New Savings")
    assert created.bank == "Standard Bank"


@pytest.mark.parametrize(
    "edit", ["bank", "number"], ids=["bank-changed", "number-changed"]
)
def test_create_claims_a_match_only_when_the_statement_matches_it(
    qtbot, service, tmp_path, monkeypatch, edit
):
    """INV-18. After Create, "Matched account number … printed on this
    statement" promises that later statements file themselves. With the
    prefilled bank or number edited, they will not — this statement's own
    hint no longer matches the new account — so the label must not say so."""
    _ofx_names_standard_bank(monkeypatch)
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id

    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    dialog = _open_create_dialog(widget)
    dialog._name.setText("New Savings")
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    if edit == "bank":
        dialog._bank.setText("Other Bank")
    else:
        dialog._number.setText("11 222 333 4")
    dialog.accept()

    label = widget._account_match_label.text()
    assert "Matched" not in label, label
    assert "will not file themselves" in label, label


def test_FIBR0480_a_created_account_name_is_shown_as_typed_not_as_markup(
    qtbot, service, tmp_path, monkeypatch
):
    """The label after Create echoes the account name the user typed; the
    error label echoes exception text, which can quote a file's contents. A
    QLabel left on AutoText renders either as HTML when it looks like markup."""
    _ofx_names_standard_bank(monkeypatch)
    svc = _accounts(service)
    widget = _wizard(qtbot, service, svc.list_accounts()[0].id)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    dialog = _open_create_dialog(widget)
    dialog._name.setText("<b>Bold</b> Savings")
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    dialog._number.setText("11 222 333 4")  # so the label names the account
    dialog.accept()

    assert "<b>Bold</b> Savings" in widget._account_match_label.text()
    assert widget._account_match_label.textFormat() is Qt.TextFormat.PlainText
    assert widget._error.textFormat() is Qt.TextFormat.PlainText


def test_FIBR0087_INV15_create_stores_the_chosen_currency(qtbot, service, tmp_path):
    """The Create dialog offers the vault's currencies, base first, and the
    account it creates stores the one chosen."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("99 888 777 6")))

    dialog = _open_create_dialog(widget)
    codes = [dialog._currency.itemData(i) for i in range(dialog._currency.count())]
    assert codes == svc.currency_choices() and codes[0] == "ZAR"
    assert dialog.entered_currency() == "ZAR"
    dialog._name.setText("Offshore")
    dialog._type.setCurrentIndex(dialog._type.findData("savings"))
    dialog._currency.setCurrentIndex(dialog._currency.findData("USD"))
    dialog.accept()

    created = next(a for a in svc.list_accounts() if a.name == "Offshore")
    assert created.currency == "USD"


def test_FIBR0087_INV13_preview_shows_the_target_accounts_currency(
    qtbot, service, tmp_path
):
    """A statement filed into a USD account previews its amounts in dollars."""
    svc = _accounts(service)
    seeded = svc.list_accounts()[0].id
    usd = svc.add_account(
        "Offshore", "savings", account_number="556667778", currency="USD"
    ).id
    widget = _wizard(qtbot, service, seeded)
    widget._select_file(_write(tmp_path, _ofx("556667778")))
    assert widget._preview is not None and widget._preview.account_id == usd

    table = widget._preview_table
    texts = [
        str(table.model().index(row, col).data() or "")
        for row in range(table.rowCount())
        for col in range(table.columnCount())
    ]
    amounts = [t for t in texts if any(ch.isdigit() for ch in t) and "." in t]
    assert amounts and all("$" in a and "R" not in a for a in amounts), texts
