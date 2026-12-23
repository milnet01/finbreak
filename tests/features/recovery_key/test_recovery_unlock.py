"""FIBR-0019 INV-9/INV-10 — the recovery unlock route. Enforces spec.md.

Needs ``qtbot`` (§ 7): both invariants are about ``UnlockDialog``'s second
route. § 4.6 fixes that route's BEHAVIOUR and not its attribute names, so the
seams this module binds to are recorded in spec.md § Seams; ``require_seam``
reports a miss as a missing seam rather than as wrong behaviour.

Why this exists: a user arriving by the recovery route has, by construction, no
working password (D6), and a recovery route outside the shared backoff would be
a way around FIBR-0095's throttle -- the kind of thing a later refactor quietly
drops.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from _recovery_helpers import (
    MASTER_PASSWORD,
    NEW_MASTER_PASSWORD,
    code_secret,
    create_v1_vault,
    create_vault,
    faulty_vault,
    forge_wrong_code_with_a_valid_check_symbol,
    keep_recovery_key,
    opens_with,
    read_v2_sidecar,
    require_seam,
    unwrap_slot,
)
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QLineEdit, QToolButton

from finbreak.crypto import derive_key
from finbreak.errors import KdfPolicyError, KeyUnwrapError
from finbreak.keywrap import SLOT_MASTER
from finbreak.services.auth import AuthService
from finbreak.ui._unlock_throttle import UnlockThrottle

pytestmark = pytest.mark.features


@pytest.fixture
def service(paths: tuple[Path, Path]) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    yield svc
    svc.lock()


def _dialog(qtbot: Any, service: AuthService) -> Any:
    from finbreak.ui.unlock import UnlockDialog

    dialog = UnlockDialog(service)
    qtbot.addWidget(dialog)
    return dialog


def _recovery_seams(dialog: Any) -> tuple[Any, Any, Any]:
    field = require_seam(
        dialog,
        "_recovery_code",
        "§ 4.6: UnlockDialog gains a second route -- 'I've forgotten my "
        "password' -- which takes the recovery code as its input.",
    )
    submit = require_seam(
        dialog,
        "_on_recovery_unlock",
        "§ 4.6: the recovery route's submit handler, the counterpart of "
        "_on_unlock, and the place the shared throttle must be consulted.",
    )
    pending = require_seam(
        dialog,
        "recovery_unlocked",
        "§ 4.6 step 4 / D6: a recovery unlock must NOT reach the main window. "
        "It needs a signal distinct from `unlocked` so the shell routes to the "
        "forced new-password step instead.",
    )
    return field, submit, pending


# --------------------------------------------------------------------------- #
# INV-9 — a recovery unlock leaves a working master password behind
# --------------------------------------------------------------------------- #
def test_recovery_unlock_forces_a_new_master_password(
    qtbot: Any, paths: tuple[Path, Path], service: AuthService
) -> None:
    vault_path, sidecar_path = paths

    dialog = _dialog(qtbot, service)
    field, submit, pending = _recovery_seams(dialog)

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    unlocked: list[int] = []
    awaiting_password: list[int] = []
    dialog.unlocked.connect(lambda: unlocked.append(1))
    pending.connect(lambda: awaiting_password.append(1))

    field.setText(code)
    submit()

    qtbot.waitUntil(lambda: bool(awaiting_password), timeout=10_000)

    assert unlocked == [], (
        "INV-9: the recovery route emitted `unlocked`, so the shell shows the "
        "main window. A user arriving this way has, by construction, no working "
        "password -- leaving them unlocked with no way back in tomorrow "
        "reproduces the problem one day later (D6).\n"
        "  expected: `unlocked` not emitted until a new master password is set\n"
        f"  actual:   emitted {len(unlocked)} time(s)"
    )

    # The forced reset. The DEK does not change -- this re-derives KEK-master
    # against a FRESH salt and re-wraps the same 32 bytes (§ 4.6 step 4).
    service.set_master_password(bytearray(NEW_MASTER_PASSWORD))
    service.lock()

    data = read_v2_sidecar(sidecar_path)
    reopened = bytes(unwrap_slot(NEW_MASTER_PASSWORD, data, SLOT_MASTER))
    assert opens_with(vault_path, sidecar_path, bytearray(reopened)), (
        "INV-9: the new master password does not open the vault, so the "
        "recovery route left the user with no working credential at all.\n"
        "  expected: the new password unwraps slots.master and opens vault.db\n"
        "  actual:   SQLCipher refused the resulting key"
    )

    with pytest.raises(KeyUnwrapError):
        unwrap_slot(MASTER_PASSWORD, data, SLOT_MASTER)


def test_FIBR0388_a_code_copied_by_hand_unlocks_through_the_screen(
    qtbot: Any, service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test above types the code exactly as displayed, so the screen's
    handling of a code written down by hand -- lower case, I/L for 1, O for 0,
    spaces for hyphens -- was checked only by the audit's own repros."""
    from types import SimpleNamespace

    from finbreak.services import recovery_code

    # A payload whose 27 symbols run 0, 1, 2, ... so the code carries both
    # folded digits; a random code lacks one of them about one time in six.
    value = sum(i << (5 * i) for i in range(27))
    monkeypatch.setattr(
        recovery_code, "secrets", SimpleNamespace(randbits=lambda _: value)
    )

    dialog = _dialog(qtbot, service)
    field, submit, pending = _recovery_seams(dialog)
    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()
    assert "0" in code and "1" in code, code  # both folds are exercised

    copied = code.lower().replace("-", " ").replace("0", "o")
    copied = copied.replace("1", "l", 1).replace("1", "I")
    awaiting_password: list[int] = []
    pending.connect(lambda: awaiting_password.append(1))

    field.setText(copied)
    submit()

    qtbot.waitUntil(lambda: bool(awaiting_password), timeout=10_000)


# --------------------------------------------------------------------------- #
# INV-10 — the recovery route shares the password route's backoff counter
# --------------------------------------------------------------------------- #
def test_recovery_attempts_share_the_password_backoff(
    qtbot: Any, paths: tuple[Path, Path], service: AuthService
) -> None:
    _vault_path, sidecar_path = paths

    dialog = _dialog(qtbot, service)
    field, submit, _pending = _recovery_seams(dialog)

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    # Leg 1 -- the password allowance is already exhausted. Three recent
    # failures owe delay(3) == 4 s, so a recovery attempt must be refused before
    # anything is derived. A recovery route that skipped the gate would be a way
    # around FIBR-0095 entirely.
    now = datetime.now(UTC)
    seed = UnlockThrottle()
    for _ in range(3):
        seed.record_failure(now)

    field.setText(code)
    submit()

    assert dialog._worker is None, (
        "INV-10: the recovery route spawned a derive worker while the shared "
        "backoff still owed a delay.\n"
        "  expected: no worker, and a countdown message shown\n"
        f"  actual:   worker={dialog._worker!r}"
    )
    assert dialog._error.text().strip(), (
        "INV-10: the refusal must be visible.\n"
        "  expected: a non-empty countdown message\n"
        f"  actual:   {dialog._error.text()!r}"
    )

    # Leg 2, the reverse -- a FAILED recovery attempt advances the counter the
    # password route reads. Not an assertion about instance identity:
    # UnlockThrottle is stateless beyond window.ini and opens a fresh QSettings
    # per method, so two instances share the counter by construction and an
    # invariant written against identity would test nothing.
    UnlockThrottle().reset()
    assert UnlockThrottle().load().fail_count == 0, "precondition: counter cleared"

    forged = forge_wrong_code_with_a_valid_check_symbol(code)
    data = read_v2_sidecar(sidecar_path)
    with pytest.raises(KeyUnwrapError):
        unwrap_slot(code_secret(forged), data, "recovery")

    field.setText(forged)
    submit()

    qtbot.waitUntil(
        lambda: UnlockThrottle().load().fail_count >= 1,
        timeout=10_000,
    )
    assert UnlockThrottle().load().fail_count == 1, (
        "INV-10: a failed recovery attempt must be recorded as a failed unlock "
        "attempt, in the same counter the password route reads -- otherwise the "
        "recovery route is an unthrottled guessing oracle.\n"
        "  expected: fail_count == 1 after one failed recovery attempt\n"
        f"  actual:   {UnlockThrottle().load().fail_count}"
    )


# --------------------------------------------------------------------------- #
# INV-20 -- FIBR-0313 M5: a failed recovery attempt must not tell the user to
# check their password
# --------------------------------------------------------------------------- #
def test_recovery_failure_message_does_not_mention_password(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIBR-0313 M5: ``_show_failure`` is shared between the password and
    recovery routes, and its no-countdown branch hardcodes "Check your password
    and try again" -- reachable when ``UnlockThrottle.remaining()`` reports 0
    immediately after ``record_failure``. On a working install that corner is
    NOT reachable: ``BASE_DELAY_SECONDS == 1.0`` makes ``remaining`` > 0 right
    after any recorded failure, so the countdown branch always fires first. It
    is reachable only if the persisted throttle state fails to survive (e.g. an
    unwritable ``window.ini``), which this test forces directly by
    monkeypatching ``remaining()`` rather than trying to break the file on
    disk.
    """
    _vault_path, sidecar_path = paths

    dialog = _dialog(qtbot, service)
    field, submit, _pending = _recovery_seams(dialog)

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    monkeypatch.setattr(dialog._throttle, "remaining", lambda _now: 0.0)

    forged = forge_wrong_code_with_a_valid_check_symbol(code)
    data = read_v2_sidecar(sidecar_path)
    with pytest.raises(KeyUnwrapError):
        unwrap_slot(code_secret(forged), data, "recovery")

    field.setText(forged)
    submit()

    qtbot.waitUntil(lambda: dialog._error.text().strip() != "", timeout=10_000)

    message = dialog._error.text()
    assert "password" not in message.lower(), (
        "FIBR-0313 M5 (INV-20): _show_failure is shared between the password "
        "and recovery routes and its no-countdown branch hardcodes 'Check your "
        "password and try again'. A recovery-code user has, by construction, "
        "no working password to check (D6) -- and is reading this on a screen "
        "that also offers a destructive reset.\n"
        "  expected: no mention of 'password' after a failed RECOVERY attempt\n"
        f"  actual:   {message!r}"
    )


# --------------------------------------------------------------------------- #
# INV-20, second route -- the DERIVATION fails rather than the code being wrong
# --------------------------------------------------------------------------- #
def test_recovery_derivation_failure_message_does_not_mention_password(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other way into INV-20's message, and the one a shared slot hides.

    A failure message is reached twice on the recovery route: from
    ``_on_recovery_derived`` when the code is simply wrong, and from the
    worker's ``failed`` signal when the DERIVATION itself raises. The sibling
    test above covers the first only. The second now goes to
    ``_derivation_failed``, whose message names no credential (FIBR-0367 audit
    row 32).

    The stub worker emits synchronously, so the message is set before
    ``submit()`` returns and there is no state to wait for.
    """
    from PySide6.QtCore import QThread

    from finbreak.ui import unlock as unlock_mod
    from finbreak.ui._worker import DeriveWorker

    class _FailingWorker(DeriveWorker):
        """The real worker, whose thread never starts: start() reports a
        failed derivation at once, so the dialog's settle() has no thread to
        wait for (FIBR-0374)."""

        def __init__(self, secret: bytearray, params: Any, parent: Any = None):
            super().__init__(secret, params, parent)
            # The dialog hands over a live buffer and the real worker owns
            # wiping it; do the same rather than leave key material behind.
            secret[:] = bytes(len(secret))

        def start(
            self, priority: QThread.Priority = QThread.Priority.InheritPriority
        ) -> None:
            self.failed.emit(RuntimeError("the KDF could not run"))

    dialog = _dialog(qtbot, service)
    field, submit, _pending = _recovery_seams(dialog)

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    # Force the no-countdown corner (see the sibling test), then make the
    # derivation itself fail rather than the code be wrong.
    monkeypatch.setattr(dialog._throttle, "remaining", lambda _now: 0.0)
    monkeypatch.setattr(unlock_mod, "DeriveWorker", _FailingWorker)

    field.setText(code)
    submit()

    message = dialog._error.text()
    assert message.strip(), (
        "precondition: the failed derivation must have produced a message at "
        "all, or the check below passes vacuously.\n"
        "  expected: a non-empty error label\n"
        f"  actual:   {message!r}"
    )
    assert "password" not in message.lower(), (
        "FIBR-0313 M5 (INV-20): the recovery worker's `failed` signal reaches "
        "_show_failure too, and routing it through the shared password slot "
        "tells a recovery-code user to check a password they do not have.\n"
        "  expected: no mention of 'password' when a recovery DERIVATION fails\n"
        f"  actual:   {message!r}"
    )


# --------------------------------------------------------------------------- #
# INV-25 -- FIBR-0313 M10: D5's regeneration offer after a recovery unlock
# --------------------------------------------------------------------------- #
def _wait_or_timeout(qtbot: Any, predicate: Any, *, timeout_ms: int) -> None:
    """Poll ``predicate``, swallowing the raw pytest-qt timeout so the
    caller's own assertion -- with expected and actual -- is what a run
    against the live defect reports, rather than a bare TimeoutError with
    only a line number (``test_settings_flows.py``'s
    ``_wait_for_clipboard_clear`` does the same)."""
    import pytestqt.exceptions

    try:
        qtbot.waitUntil(predicate, timeout=timeout_ms)
    except pytestqt.exceptions.TimeoutError:
        pass


def test_recovery_unlock_offers_recovery_code_regeneration(
    qtbot: Any, paths: tuple[Path, Path], service: AuthService
) -> None:
    """FIBR-0313 M10 -- D5 (spec.md line 139): "The UI offers regeneration
    after a recovery unlock for the user who thinks their copy was exposed;
    it does not impose it." No such prompt exists today:
    ``MainWindow._show_recovery_offer`` (called from the end of
    ``_enter_unlocked``) fires in exactly two cases -- a held
    ``_pending_recovery_code`` (first run) or
    ``_service.consume_migration_notice()`` (D7, a just-converted vault). A
    recovery unlock is neither, so ``_on_recovery_unlocked``'s chain into
    ``_enter_unlocked`` reaches the end of ``_show_recovery_offer`` and
    returns ``False`` every time.

    Drives a REAL ``MainWindow`` rather than a standalone ``UnlockDialog``,
    because D5's offer is wired (or, today, not wired) at the shell level --
    the same class the shell uses to launch it against Settings' Add/Replace
    already exists (``build_add_or_replace_offer``), so the missing piece is
    only the connection from a recovery unlock into it.
    """
    from finbreak.ui.main_window import MainWindow
    from finbreak.ui.recovery_key import NewMasterPasswordDialog, RecoveryCodeDialog

    _vault_path, sidecar_path = paths

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    # A locked vault at construction routes MainWindow through _show_unlock()
    # itself (see the `else: self._show_unlock()` branch in __init__) -- no
    # need to call it by hand.
    window = MainWindow(service)
    qtbot.addWidget(window)

    dialog = window._dialog
    field, submit, _pending = _recovery_seams(dialog)

    field.setText(code)
    submit()

    _wait_or_timeout(
        qtbot,
        lambda: isinstance(window._dialog, NewMasterPasswordDialog),
        timeout_ms=10_000,
    )
    new_password_dialog = window._dialog
    assert isinstance(new_password_dialog, NewMasterPasswordDialog), (
        "precondition: D6's forced new-master-password step must be up "
        "before this test can drive past it -- if this fails, INV-9 is "
        "broken too and that is a different defect.\n"
        "  expected: NewMasterPasswordDialog in the shell's _dialog slot\n"
        f"  actual:   {dialog!r} unchanged "
        f"({type(window._dialog).__name__})"
    )

    # D6's forced reset -- the DEK does not change, only the master slot's wrap.
    new_password_dialog._password.setText(NEW_MASTER_PASSWORD.decode())
    new_password_dialog._confirm.setText(NEW_MASTER_PASSWORD.decode())
    new_password_dialog._on_submit()

    _wait_or_timeout(
        qtbot,
        lambda: (
            isinstance(window._dialog, RecoveryCodeDialog)
            and not window._dialog.isHidden()
        ),
        timeout_ms=30_000,
    )
    offer = window._dialog
    assert isinstance(offer, RecoveryCodeDialog) and not offer.isHidden(), (
        "FIBR-0313 M10 (D5, spec.md line 139): the UI must offer to replace "
        "the recovery code once a recovery unlock's forced new master "
        "password is set -- 'for the user who thinks their copy was "
        "exposed'. _show_recovery_offer only fires for a held first-run "
        "code or a just-converted vault, never for a recovery unlock, so no "
        "such offer appears and the workspace is reached directly.\n"
        "  expected: a visible RecoveryCodeDialog in the shell's _dialog "
        "slot, offering a new recovery code\n"
        f"  actual:   {type(offer).__name__ if offer is not None else None}"
        + (
            f" (isHidden={offer.isHidden()})"
            if isinstance(offer, RecoveryCodeDialog)
            else ""
        )
    )

    # Leg 3 -- D5's "it does not impose it": declining must leave the
    # EXISTING recovery code working, not merely stop a new one being written.
    offer.reject()

    data = read_v2_sidecar(sidecar_path)
    new_master_dek = bytes(unwrap_slot(NEW_MASTER_PASSWORD, data, SLOT_MASTER))
    original_code_dek = bytes(unwrap_slot(code_secret(code), data, "recovery"))
    outcome = "matches" if original_code_dek == new_master_dek else "does NOT match"
    assert original_code_dek == new_master_dek, (
        "FIBR-0313 M10 (D5): declining the regeneration offer must not "
        "disturb the recovery code the user already has -- the offer is "
        "declinable, and 'does not impose it' means the original code must "
        "still work afterwards.\n"
        "  expected: the ORIGINAL recovery code still unwraps slots.recovery "
        "to the same DEK the new master password unwraps slots.master to\n"
        f"  actual:   original-code DEK {outcome} the vault's real DEK"
    )

    # Leg 4 -- the offer is owed ONCE. The control test cannot reach this: it
    # builds a fresh window that never had a recovery unlock, so an offer left
    # permanently owed would go on firing on every ordinary unlock of THIS
    # window and no other test would notice. mutation_probe found exactly that
    # -- removing the consume-on-read left the suite green until this leg.
    service.lock()
    window._show_unlock()
    from finbreak.ui.unlock import UnlockDialog

    window._unlocked = False
    ordinary = window._dialog
    assert isinstance(ordinary, UnlockDialog), (
        "precondition: locking must put the shell back on the unlock screen "
        "before this leg can drive an ordinary unlock.\n"
        "  expected: UnlockDialog in the shell's _dialog slot\n"
        f"  actual:   {type(ordinary).__name__}"
    )
    ordinary._password.setText(NEW_MASTER_PASSWORD.decode())
    ordinary._on_unlock()
    _wait_or_timeout(qtbot, lambda: window._unlocked, timeout_ms=10_000)
    assert window._unlocked, (
        "precondition for the leg below: the ordinary unlock must actually "
        "have happened. Without this the next assertion passes vacuously -- a "
        "failed unlock leaves the UnlockDialog in the slot, which is also 'not "
        "a RecoveryCodeDialog'.\n"
        "  expected: window._unlocked is True\n"
        f"  actual:   {window._unlocked} ({type(window._dialog).__name__} in the slot)"
    )

    again = window._dialog
    assert not isinstance(again, RecoveryCodeDialog), (
        "FIBR-0313 M10 (D5): the regeneration offer is owed ONCE, by the "
        "recovery unlock that earned it. An ordinary unlock afterwards must "
        "not re-offer -- D5 offers regeneration to the user who thinks their "
        "copy was exposed, not at every login.\n"
        "  expected: no RecoveryCodeDialog after an ordinary password unlock\n"
        f"  actual:   {type(again).__name__}"
    )


def test_ordinary_unlock_does_not_offer_recovery_code_regeneration(
    qtbot: Any, paths: tuple[Path, Path], service: AuthService
) -> None:
    """The control leg for the test above. D5 ties the regeneration offer to
    a RECOVERY unlock specifically -- "for the user who thinks their copy
    was exposed" -- not to unlocking in general. An implementation that
    shows the offer after every unlock, recovery or not, would pass the
    recovery-route test and still be wrong, which is exactly the kind of
    defect a single-leg test cannot catch.
    """
    from finbreak.ui.main_window import MainWindow
    from finbreak.ui.recovery_key import RecoveryCodeDialog
    from finbreak.ui.unlock import UnlockDialog

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    window = MainWindow(service)
    qtbot.addWidget(window)

    dialog = window._dialog
    assert isinstance(dialog, UnlockDialog), (
        "precondition: a locked vault must route MainWindow through the "
        "real UnlockDialog.\n"
        f"  expected: UnlockDialog\n  actual:   {type(dialog).__name__}"
    )
    dialog._password.setText(MASTER_PASSWORD.decode())
    dialog._on_unlock()

    _wait_or_timeout(qtbot, lambda: window._unlocked, timeout_ms=10_000)
    assert window._unlocked, (
        "precondition: the ordinary password route must actually unlock, "
        "or the leg below passes vacuously.\n"
        "  expected: window._unlocked is True after an ordinary unlock\n"
        f"  actual:   {window._unlocked}"
    )

    offer = window._dialog
    assert not isinstance(offer, RecoveryCodeDialog), (
        "FIBR-0313 M10 (D5): an ORDINARY password unlock must not be "
        "offered recovery-code regeneration -- D5 ties that offer to a "
        "RECOVERY unlock, for a user who just proved their password may be "
        "compromised (D6's forced reset), not to unlocking in general. An "
        "implementation that fires the offer on every unlock passes the "
        "recovery-route test and must fail this one.\n"
        "  expected: no RecoveryCodeDialog after an ordinary password unlock\n"
        f"  actual:   {type(offer).__name__ if offer is not None else None}"
    )


def test_FIBR0498_a_lock_during_the_forced_reset_cancels_the_owed_offer(
    qtbot: Any, service: AuthService
) -> None:
    """An idle auto-lock while D6's forced new-password step is up abandons the
    recovery unlock. D5's offer was owed to that unlock, so the next ORDINARY
    password unlock must not show it (review-code 2026-11-28, lane 10)."""
    from finbreak.ui.main_window import MainWindow
    from finbreak.ui.recovery_key import NewMasterPasswordDialog, RecoveryCodeDialog
    from finbreak.ui.unlock import UnlockDialog

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    window = MainWindow(service)
    qtbot.addWidget(window)
    field, submit, _pending = _recovery_seams(window._dialog)
    field.setText(code)
    submit()
    _wait_or_timeout(
        qtbot,
        lambda: isinstance(window._dialog, NewMasterPasswordDialog),
        timeout_ms=10_000,
    )
    assert isinstance(window._dialog, NewMasterPasswordDialog), (
        "precondition: the recovery unlock reached D6's forced reset"
    )

    service._on_idle_timeout()  # the auto-lock, through production's entry point
    ordinary = window._dialog
    assert isinstance(ordinary, UnlockDialog), (
        f"precondition: the lock re-opened the unlock screen, got {ordinary!r}"
    )
    ordinary._password.setText(MASTER_PASSWORD.decode())  # never changed
    ordinary._on_unlock()
    _wait_or_timeout(qtbot, lambda: window._unlocked, timeout_ms=10_000)
    assert window._unlocked, "precondition: the ordinary unlock happened"

    assert not isinstance(window._dialog, RecoveryCodeDialog), (
        "an ordinary unlock after an abandoned recovery unlock must not offer "
        f"a new recovery code; the slot holds {type(window._dialog).__name__}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 L8 — a check-symbol typo is not an unlock attempt
# --------------------------------------------------------------------------- #
def test_a_check_symbol_typo_does_not_emit_unlock_failed(
    qtbot: Any, paths: tuple[Path, Path], service: AuthService
) -> None:
    """``unlock_failed``'s comment claimed it fires on every failure branch,
    and the check-symbol branch returns without it. The COMMENT is what was
    wrong: the signal is the dialog's "that attempt failed" event, and § 4.6
    says a typo is not an attempt -- it is reported at once and deliberately
    not counted, because the check symbol carries no security weight.

    This leg is what stops the other repair being made later. Emitting here
    would hand any future consumer -- the comment names an attempt counter as
    the shape a slot would take -- a failure that never was one.
    """
    from finbreak.services.recovery_code import (
        CHECK_ALPHABET,
        PAYLOAD_SYMBOLS,
        check_symbol,
        format_code,
        normalise,
        verify_check_symbol,
    )

    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    payload = normalise(code)[:PAYLOAD_SYMBOLS]
    wrong = next(s for s in CHECK_ALPHABET if s != check_symbol(payload))
    mistyped = format_code(payload + wrong)
    assert not verify_check_symbol(normalise(mistyped)), (
        "precondition: the code must FAIL the local check, or this leg drives "
        "the unwrap instead of the branch it is about."
    )

    dialog = _dialog(qtbot, service)
    field, submit, _pending = _recovery_seams(dialog)

    fired: list[int] = []
    dialog.unlock_failed.connect(lambda: fired.append(1))

    field.setText(mistyped)
    submit()

    assert dialog._error.text().strip() != "", (
        "precondition: the typo branch must have reported something, or the "
        "silence below is the silence of a branch that never ran."
    )
    assert fired == [], (
        "§ 4.6: a check-symbol typo was reported as a failed unlock attempt. "
        "The check symbol proves a transcription slip, not a guess, and is "
        "not counted -- a consumer of unlock_failed must not see it.\n"
        "  expected: unlock_failed not emitted\n"
        f"  actual:   emitted {len(fired)} time(s)"
    )


def test_FIBR0328_password_and_recovery_fields_have_accessible_names(qtbot, service):
    """Every password-like field on the unlock and recovery path carries an
    accessible name (2026-08-31 audit, LOW/INFO).

    These five are the ones that had none. The rest of the app's password fields
    sit in a ``QFormLayout``, whose label Qt makes their buddy and therefore
    their accessible name; these are laid out directly, so a placeholder was all
    they had — and a placeholder disappears the moment the user types. A screen
    reader announced an unnamed box on the screens nobody gets past, and on the
    one that shows a recovery code exactly once (WCAG 1.3.1/3.3.2).
    """
    from finbreak.ui.recovery_key import NewMasterPasswordDialog, RecoveryCodeDialog

    create_vault(service)

    unlock = _dialog(qtbot, service)
    assert unlock._password.accessibleName() != "", "the master password field"
    assert unlock._recovery_code.accessibleName() != "", "the recovery-code field"

    shown = RecoveryCodeDialog("ABCD-EFGH-JKMN-PQRS")
    qtbot.addWidget(shown)
    assert shown._display.accessibleName() != "", (
        "the recovery code is displayed once and never again — a reader that "
        "cannot name it costs the user the code itself"
    )

    reset = NewMasterPasswordDialog(service)
    qtbot.addWidget(reset)
    assert reset._password.accessibleName() != "", "the new master password field"
    assert reset._confirm.accessibleName() != "", "the confirm field"


def test_FIBR0497_the_recovery_code_entry_is_masked(qtbot, service):
    """The code typed on the unlock screen opens the vault on its own. Shown in
    Normal echo it was on screen in full, a selection reached X11 PRIMARY, and
    Ctrl+C copied it around the auto-clear guard. Password echo stops all three,
    as it does for the master password beside it."""
    from PySide6.QtWidgets import QLineEdit

    create_vault(service)
    unlock = _dialog(qtbot, service)
    assert unlock._recovery_code.echoMode() == QLineEdit.EchoMode.Password


def test_FIBR0388_every_masked_or_code_field_is_named_for_a_screen_reader(
    qtbot: Any, service: AuthService, tmp_path: Path
) -> None:
    """The test above checks five fields through ``accessibleName()``, which is
    empty on a field named by its ``QFormLayout`` label -- a name only the
    accessibility layer reports. So this reads the name the way a screen reader
    does, on every masked field of every screen that has one, plus the two
    recovery-code fields, and fails if a UI module gains a masked field this
    list does not open."""
    from PySide6.QtGui import QAccessible
    from PySide6.QtWidgets import QLineEdit

    from finbreak.models import Account
    from finbreak.services.reporting import MODE_SPECIFIC_MONTH, ReportPrefs
    from finbreak.ui.accounts import AccountsWidget
    from finbreak.ui.backup_export import BackupExportDialog
    from finbreak.ui.backup_restore import BackupRestoreDialog
    from finbreak.ui.backup_verify import BackupVerifyDialog
    from finbreak.ui.export_dialog import ExportDialog
    from finbreak.ui.first_run import FirstRunDialog
    from finbreak.ui.password_dialog import PasswordDialog
    from finbreak.ui.recovery_key import NewMasterPasswordDialog, RecoveryCodeDialog
    from finbreak.ui.set_hint import SetHintDialog
    from finbreak.ui.unlock import UnlockDialog

    # First run is only ever shown before a vault exists, so it gets its own.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    first_run = FirstRunDialog(
        AuthService(fresh / "vault.db", fresh / "vault.kdf.json")
    )
    create_vault(service)
    account = Account(1, "Current", "current", "2026-01-01T00:00:00Z")
    screens = [
        first_run,
        UnlockDialog(service),
        NewMasterPasswordDialog(service),
        RecoveryCodeDialog("ABCD-EFGH-JKMN-PQRS"),
        SetHintDialog(),
        PasswordDialog("Current"),
        ExportDialog(
            [account],
            ReportPrefs(MODE_SPECIFIC_MONTH, year=2026, month=1),
            None,
            base_currency="ZAR",
        ),
        BackupExportDialog(),
        BackupRestoreDialog(),
        BackupVerifyDialog(),
        AccountsWidget(service),
    ]
    code_fields = {"_recovery_code", "_display"}
    unnamed = []
    for screen in screens:
        qtbot.addWidget(screen)
        fields = [
            field
            for field in screen.findChildren(QLineEdit)
            if field.echoMode() != QLineEdit.EchoMode.Normal
            or field.objectName() in code_fields
            or any(getattr(screen, name, None) is field for name in code_fields)
        ]
        assert fields, f"{type(screen).__name__} has no masked field to check"
        for field in fields:
            iface = QAccessible.queryAccessibleInterface(field)
            if iface is None or not iface.text(QAccessible.Text.Name).strip():
                unnamed.append(f"{type(screen).__name__}: {field.placeholderText()!r}")
    assert unnamed == [], "fields a screen reader announces with no name"

    ui = Path(__file__).resolve().parents[3] / "src" / "finbreak" / "ui"
    with_masks = {
        p.stem
        for p in ui.glob("*.py")
        if "setEchoMode" in p.read_text(encoding="utf-8")
    }
    opened = {type(s).__module__.rsplit(".", 1)[1] for s in screens}
    assert with_masks <= opened, f"not opened here: {sorted(with_masks - opened)}"


# --------------------------------------------------------------------------- #
# FIBR-0402 — an abandoned key-envelope migration is said, not only logged
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("cause", "named"), [("disk", "nearly full"), ("page", "is damaged")]
)
def test_FIBR0402_an_abandoned_migration_is_shown_after_unlock(
    qtbot: Any,
    paths: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
    named: str,
) -> None:
    """FIBR-0019 § 6 says a migration that cannot secure its rollback copy is
    reported so the user can free space and retry. The unlock itself still
    succeeds -- nothing was swapped -- so the report comes after it."""
    import errno

    from _recovery_helpers import create_v1_vault

    import finbreak.ui.main_window as main_window_mod
    from finbreak.services import vault_migration
    from finbreak.ui.main_window import MainWindow
    from finbreak.ui.unlock import UnlockDialog

    vault, _params, _key = create_v1_vault(*paths)
    vault.close()

    def no_space(_path: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    if cause == "disk":
        monkeypatch.setattr(vault_migration, "fsync_file", no_space)
    else:  # FIBR-0588
        size = paths[0].stat().st_size
        with paths[0].open("r+b") as handle:
            handle.seek(size - 4096 + 100)
            byte = handle.read(1)
            handle.seek(-1, 1)
            handle.write(bytes([byte[0] ^ 0xFF]))
    warnings: list[str] = []
    monkeypatch.setattr(
        main_window_mod.QMessageBox,
        "warning",
        lambda _parent, _title, text, *a, **k: warnings.append(text),
    )

    service = AuthService(*paths)
    window = MainWindow(service)
    qtbot.addWidget(window)
    dialog = window._dialog
    assert isinstance(dialog, UnlockDialog)
    dialog._password.setText(MASTER_PASSWORD.decode())
    dialog._on_unlock()

    _wait_or_timeout(qtbot, lambda: window._unlocked, timeout_ms=10_000)
    assert window._unlocked, "precondition: the v1 vault must still unlock"
    assert len(warnings) == 1, warnings
    assert named in warnings[0], warnings[0]
    service.lock()


@pytest.mark.parametrize("dated", [True, False])
def test_FIBR0423_offer_names_the_date_and_the_loss(
    qtbot: Any, service: AuthService, monkeypatch: pytest.MonkeyPatch, dated: bool
) -> None:
    """FIBR-0019 INV-15: the rollback offer says when the copy was taken, and
    that anything added or changed since is lost.

    The copy can sit beside a working vault for weeks, so an undated offer
    reads as "your vault, as it was a moment ago" and a user restores it over
    everything recorded since. With no date to show, the loss sentence stays.
    """
    import finbreak.ui.unlock as unlock_mod
    from finbreak.datetime_format import format_timestamp
    from finbreak.errors import RollbackAvailableError

    taken_at = "2023-11-14T22:13:20+00:00" if dated else None
    shown_date = format_timestamp(
        "2023-11-14T22:13:20+00:00", "system", "system", "system"
    )

    def offer(_raw: bytes) -> None:
        raise RollbackAvailableError("stalled migration", taken_at=taken_at)

    asked: list[str] = []

    def answer_no(_parent: Any, _title: str, text: str, *_a: Any, **_k: Any) -> Any:
        asked.append(text)
        return unlock_mod.QMessageBox.StandardButton.No

    monkeypatch.setattr(service, "complete_unlock", offer)
    monkeypatch.setattr(unlock_mod.QMessageBox, "question", answer_no)

    dialog = _dialog(qtbot, service)
    dialog._on_derived(bytearray(b"derived"))

    assert len(asked) == 1, f"precondition: the offer is made once; asked {asked}"
    text = asked[0]
    assert "lost" in text, (
        "FIBR-0019 INV-15: the offer must say that anything added or changed "
        "after the copy was taken is lost.\n"
        f"  actual: {text!r}"
    )
    if dated:
        assert shown_date in text, (
            "FIBR-0019 INV-15: the offer must show when the copy was taken, in "
            "the operating system's zone and format.\n"
            f"  expected to contain: {shown_date!r}\n"
            f"  actual: {text!r}"
        )
    else:
        assert shown_date not in text and "None" not in text, text


# --------------------------------------------------------------------------- #
# FIBR-0499 — a missing recovery slot is not a wrong code
# --------------------------------------------------------------------------- #
def test_FIBR0499_a_missing_recovery_slot_is_not_a_failed_attempt(
    service: AuthService,
) -> None:
    """``complete_recovery_unlock`` answered a vault with no recovery slot with
    ``False``, the wrong-code answer the screen charges to the throttle.
    ``recovery_params`` answers the same state with "no recovery key"."""
    from finbreak.errors import NoRecoveryKeyError

    create_vault(service)  # Decline: no recovery slot
    service.lock()
    raw = bytearray(b"\x01" * 32)
    with pytest.raises(NoRecoveryKeyError):
        service.complete_recovery_unlock(raw)
    assert raw == bytearray(32), "the key it was handed must still be wiped"


def test_FIBR0499_the_screen_does_not_charge_a_missing_slot(
    qtbot: Any, service: AuthService
) -> None:
    """The slot going between ``recovery_params`` and the derived step: the
    screen says the vault has no recovery code and records no failure."""
    dialog = _dialog(qtbot, service)
    create_vault(service)
    service.lock()
    failed: list[int] = []
    dialog.unlock_failed.connect(lambda: failed.append(1))

    dialog._on_recovery_derived(bytearray(32))

    assert failed == [1], "the route ended in a refusal"
    assert "no recovery code" in dialog._error.text(), dialog._error.text()
    assert UnlockThrottle().remaining(datetime.now(UTC)) == 0, (
        "a vault with no recovery slot was charged as a failed attempt"
    )


# --------------------------------------------------------------------------- #
# FIBR-0571, FIBR-0581 — too little memory and a refusing disk are named, never a
# raise, a wrong password or a damaged vault
# --------------------------------------------------------------------------- #
def _machine_fault(form: str) -> Exception:
    """How SQLite reports what is wrong with the machine, not the vault. A plain
    statement carries its own code; SQL that runs inside another statement, as a
    schema migration's does, an ``OperationalError`` told only by its text."""
    from sqlcipher3.dbapi2 import OperationalError

    if form == "MemoryError":
        return MemoryError()
    text = {"nested memory": "out of memory", "disk": "disk I/O error"}.get(
        form, "database or disk is full"
    )
    fault = OperationalError(text)
    code = 10 | 3 << 8 if form == "disk" else 1  # SQLITE_IOERR_WRITE, SQLITE_ERROR
    fault.sqlite_errorcode = code  # type: ignore[attr-defined]
    return fault


@pytest.mark.parametrize(
    ("form", "named"),
    [
        ("MemoryError", "short of memory"),
        ("nested memory", "short of memory"),
        ("disk", "the disk may be"),
        ("nested disk", "the disk may be"),
    ],
)
@pytest.mark.parametrize("route", ["password", "recovery", "v1 password"])
def test_FIBR0581_an_unlock_the_machine_stops_names_the_cause(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    form: str,
    named: str,
) -> None:
    """Right credential, and too little memory or a disk that refuses while the
    database opens. Each escaped the Qt slot, told the user the vault was
    damaged, or charged a correct password to the backoff (FIBR-0571)."""
    from finbreak import vault as vault_module

    dialog = _dialog(qtbot, service)
    if route == "v1 password":
        v1, _params, key = create_v1_vault(*paths)
        v1.close()
        slot = dialog._on_derived
    else:
        code = create_vault(service)
        keep_recovery_key(service, code)
        service.lock()
        secret = code_secret(code) if route == "recovery" else MASTER_PASSWORD
        params = (
            service.recovery_params() if route == "recovery" else service.load_params()
        )
        key = derive_key(bytearray(secret), params.salt, params)
        slot = (
            dialog._on_recovery_derived if route == "recovery" else dialog._on_derived
        )
    outcomes: list[str] = []
    dialog.unlock_failed.connect(lambda: outcomes.append("failed"))
    dialog.unlocked.connect(lambda: outcomes.append("unlocked"))
    dialog.recovery_unlocked.connect(lambda: outcomes.append("unlocked"))

    def stopped(_conn: Any) -> None:
        raise _machine_fault(form)

    monkeypatch.setattr(vault_module, "run_migrations", stopped)
    slot(key)

    assert outcomes == ["failed"]
    message = dialog._error.text()
    assert named in message, message
    assert "password" not in message.lower(), f"INV-20 names no credential: {message}"
    assert UnlockThrottle().load().fail_count == 0, (
        "a right credential was charged as a failure for what the machine did"
    )
    assert key == bytearray(32), "the key must still be wiped (security-model INV-3)"
    assert not service.vault.is_open


def _stalled_upgrade(paths: tuple[Path, Path], before: str) -> bytearray:
    """A v1 vault whose upgrade was cut short before step ``before``; the key,
    which is KEK-master too (FIBR-0019 § 13.1)."""
    from finbreak.services.vault_migration import migrate_to_v2

    vault, _params, key = create_v1_vault(*paths)
    vault.connection.executemany(
        "INSERT INTO settings(key, value) VALUES (?, ?)",
        [(f"filler-{n}", "x" * 200) for n in range(200)],
    )
    vault.connection.commit()
    vault.close()

    def stop(step: str) -> None:
        if step == before:
            raise RuntimeError("injected crash")

    with pytest.raises(RuntimeError, match="injected crash"):
        migrate_to_v2(*paths, bytearray(key), on_step=stop)
    return key


def _count_offers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer No to every rollback offer, and record it."""
    import finbreak.ui.unlock as unlock_mod

    asked: list[str] = []

    def answer_no(_parent: Any, title: str, *_a: Any, **_k: Any) -> Any:
        asked.append(title)
        return unlock_mod.QMessageBox.StandardButton.No

    monkeypatch.setattr(unlock_mod.QMessageBox, "question", answer_no)
    return asked


_NOMEM_ANSWER = "Tree 3 page 64: unable to get the page. error code=7"
_IOERR_ANSWER = "Tree 3 page 64: unable to get the page. error code=10"


@pytest.mark.parametrize(
    ("before", "sql", "fault", "named"),
    [
        ("S6", "PRAGMA integrity_check", "MemoryError", "short of memory"),
        ("S6", "PRAGMA integrity_check", _NOMEM_ANSWER, "short of memory"),
        ("S6", "PRAGMA integrity_check", _IOERR_ANSWER, "the disk may be"),
        ("S5", "PRAGMA integrity_check", "MemoryError", "short of memory"),
        ("S5", "SELECT count(*)", "MemoryError", "short of memory"),
        ("S5", "SELECT count(*)", "disk", "the disk may be"),
        ("S4", "sqlcipher_export", "nested memory", "short of memory"),
        ("S4", "sqlcipher_export", "nested disk", "the disk may be"),
    ],
)
def test_FIBR0583_a_resumed_upgrade_the_machine_stops_offers_no_old_copy(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    sql: str,
    fault: str,
    named: str,
) -> None:
    """The vault is intact. A shortage in one of the ladder's own reads counted as
    damage, so it offered to put the pre-upgrade copy over the vault, default Yes,
    or deleted the finished replacement."""
    from finbreak.services import vault_migration

    key = _stalled_upgrade(paths, "S5" if before == "S4" else before)
    migrating = vault_migration.migrating_copy_path(paths[0])
    if before == "S4":  # nothing to swap in, so the ladder converts again
        migrating.unlink()
    kept = vault_migration.rollback_copy_paths(*paths)
    asked = _count_offers(monkeypatch)
    dialog = _dialog(qtbot, service)
    injected = fault if fault.startswith("Tree") else _machine_fault(fault)
    real_vault = vault_migration.Vault
    faulty = faulty_vault(sql, injected)

    monkeypatch.setattr(vault_migration, "Vault", faulty)
    spent = bytearray(key)
    dialog._on_derived(spent)

    assert asked == [], "an older copy was offered over an intact vault"
    assert named in dialog._error.text(), dialog._error.text()
    assert UnlockThrottle().load().fail_count == 0
    assert spent == bytearray(32), "security-model INV-3"
    assert all(path.exists() for path in kept), "the way back must stay"
    if before == "S5":
        assert migrating.exists(), "a finished replacement was lost"

    monkeypatch.setattr(vault_migration, "Vault", real_vault)
    unlocked: list[int] = []
    dialog.unlocked.connect(lambda: unlocked.append(1))
    dialog._on_derived(bytearray(key))
    assert unlocked == [1], "with the fault gone the upgrade finishes"


@pytest.mark.parametrize("copy_is_there", [True, False])
def test_FIBR0581_damage_met_by_a_resumed_upgrade_is_answered(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
    copy_is_there: bool,
) -> None:
    """Cut short before the swap, with a damaged page in the live vault. The error
    escaped the slot with nothing shown, and the good pre-upgrade copy beside it
    was never offered."""
    from finbreak.services import vault_migration

    key = _stalled_upgrade(paths, "S5")
    vault_migration.migrating_copy_path(paths[0]).unlink()
    if not copy_is_there:
        for path in vault_migration.rollback_copy_paths(*paths):
            path.unlink()
    pages = paths[0].stat().st_size // 4096
    with paths[0].open("r+b") as handle:  # a page of rows, past the schema
        handle.seek((pages // 2) * 4096 + 100)
        byte = handle.read(1)
        handle.seek(-1, 1)
        handle.write(bytes([byte[0] ^ 0xFF]))
    assert vault_migration._opens(paths[0], key, None), "precondition: it opens"
    asked = _count_offers(monkeypatch)
    dialog = _dialog(qtbot, service)

    dialog._on_derived(key)

    assert len(asked) == (1 if copy_is_there else 0)
    assert "damaged" in dialog._error.text(), dialog._error.text()
    assert "belong together" not in dialog._error.text(), "the key fitted (INV-35)"
    assert UnlockThrottle().load().fail_count == 0
    assert key == bytearray(32), "security-model INV-3"


def test_FIBR0588_a_resumed_upgrades_own_bad_copy_is_not_the_vaults(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The vault is whole and the new copy went bad. The user was told the vault
    is damaged and to restore a backup, over newer data."""
    from finbreak.services import vault_migration

    key = _stalled_upgrade(paths, "S5")
    copy = vault_migration.migrating_copy_path(paths[0])
    copy.unlink()
    real = vault_migration.fsync_file
    spoiled: list[Path] = []

    def spoils_the_copy(path: Path) -> None:
        real(path)
        if path == copy and not spoiled:
            spoiled.append(path)
            with path.open("r+b") as handle:
                handle.seek(-100, 2)
                byte = handle.read(1)
                handle.seek(-1, 1)
                handle.write(bytes([byte[0] ^ 0xFF]))

    monkeypatch.setattr(vault_migration, "fsync_file", spoils_the_copy)
    asked = _count_offers(monkeypatch)
    dialog = _dialog(qtbot, service)
    dialog._on_derived(bytearray(key))

    assert spoiled, "precondition: the new copy was damaged"
    assert asked == [], "an older copy was offered over an intact vault"
    assert "damaged" not in dialog._error.text(), dialog._error.text()
    assert "the disk may be" in dialog._error.text(), dialog._error.text()

    unlocked: list[int] = []
    dialog.unlocked.connect(lambda: unlocked.append(1))
    dialog._on_derived(bytearray(key))
    assert unlocked == [1], "with a good copy the upgrade finishes"


def test_FIBR0588_a_damaged_old_vault_does_not_blame_the_password(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key fits and the open meets a damaged page. A vault from before the
    upgrade answered "wrong password" and made the user wait."""
    import finbreak.vault as vault_module

    vault, _params, key = create_v1_vault(*paths)
    vault.close()
    size = paths[0].stat().st_size
    with paths[0].open("r+b") as handle:
        handle.seek(size - 4096 + 100)
        byte = handle.read(1)
        handle.seek(-1, 1)
        handle.write(bytes([byte[0] ^ 0xFF]))

    def meets_the_page(conn: Any) -> None:
        raise vault_module.dbapi2.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(vault_module, "run_migrations", meets_the_page)
    dialog = _dialog(qtbot, service)
    dialog._on_derived(key)
    assert "damaged" in dialog._error.text(), dialog._error.text()
    assert UnlockThrottle().load().fail_count == 0
    assert key == bytearray(32), "security-model INV-3"


def test_FIBR0588_an_older_copy_the_disk_will_not_give_names_the_disk(
    qtbot: Any,
    paths: tuple[Path, Path],
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing opens and the copy cannot be read just now. It counted as "no
    copy", so the user heard of a damaged vault and never of the disk."""
    from finbreak.services import vault_migration

    key = _stalled_upgrade(paths, "S5")
    vault_migration.migrating_copy_path(paths[0]).unlink()
    paths[0].write_bytes(b"\0" * 8192)

    def refused(*_args: Any) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(vault_migration, "verify_rollback_copy", refused)
    asked = _count_offers(monkeypatch)
    dialog = _dialog(qtbot, service)
    dialog._on_derived(key)
    assert asked == []
    assert "the disk may be" in dialog._error.text(), dialog._error.text()


@pytest.mark.parametrize(
    ("cause", "named"),
    [
        (MemoryError(), "short of memory"),
        (OSError(5, "Input/output error"), "the disk may be"),
        (FileNotFoundError(2, "No such file"), "missing or damaged"),
        (ValueError("torn"), "missing or damaged"),
    ],
    ids=["memory", "disk", "missing", "damaged"],
)
@pytest.mark.parametrize("step", ["load_params", "complete_unlock"])
def test_FIBR0588_a_settings_file_that_cannot_be_read_names_the_cause(
    qtbot: Any,
    service: AuthService,
    monkeypatch: pytest.MonkeyPatch,
    cause: Exception,
    named: str,
    step: str,
) -> None:
    def unreadable(*_args: Any) -> None:
        raise KdfPolicyError("sidecar unreadable or not JSON") from cause

    dialog = _dialog(qtbot, service)
    monkeypatch.setattr(service, step, unreadable)
    if step == "load_params":
        dialog._password.setText(MASTER_PASSWORD.decode())
        dialog._on_unlock()
    else:
        dialog._on_derived(bytearray(32))
    assert named in dialog._error.text(), dialog._error.text()
    assert UnlockThrottle().load().fail_count == 0


# --------------------------------------------------------------------------- #
# FIBR-0505 — the recovery route's own error arm, and the show button
# --------------------------------------------------------------------------- #
def test_FIBR0505_a_disk_error_on_the_recovery_route_is_shown(
    qtbot: Any, service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = _dialog(qtbot, service)

    def disk_full(_raw: bytearray) -> bool:
        raise OSError(28, "RAW No space left on device")

    monkeypatch.setattr(service, "complete_recovery_unlock", disk_full)
    failed: list[int] = []
    dialog.unlock_failed.connect(lambda: failed.append(1))

    dialog._on_recovery_derived(bytearray(32))  # must not raise

    assert failed == [1]
    assert "disk" in dialog._error.text() and "RAW" not in dialog._error.text()
    assert UnlockThrottle().load().fail_count == 0


def _dialog_with_a_code(qtbot: Any, service: AuthService) -> tuple[Any, Any, str]:
    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()
    dialog = _dialog(qtbot, service)
    toggle = dialog.findChild(QToolButton, "unlock_show_recovery_code")
    assert toggle is not None
    return dialog, toggle, code


def test_FIBR0505_the_recovery_code_can_be_shown_and_hidden(
    qtbot: Any, service: AuthService
) -> None:
    """User decision 2026-12-03: hidden by default, shown on request."""
    dialog, toggle, code = _dialog_with_a_code(qtbot, service)
    field = dialog._recovery_code
    field.setText(code)
    assert field.echoMode() == QLineEdit.EchoMode.Password
    hidden_name = toggle.accessibleName()

    toggle.click()
    assert field.displayText() == code
    assert toggle.accessibleName() and toggle.accessibleName() != hidden_name

    toggle.click()
    assert field.echoMode() == QLineEdit.EchoMode.Password
    assert toggle.accessibleName() == hidden_name


def test_FIBR0505_a_shown_code_fits_its_field(qtbot: Any, service: AuthService) -> None:
    """It is shown to be checked, and a clipped one cannot be."""
    dialog, toggle, code = _dialog_with_a_code(qtbot, service)
    dialog.show()
    field = dialog._recovery_code
    field.setText(code)
    toggle.click()
    margins = field.textMargins()
    room = field.contentsRect().width() - margins.left() - margins.right()
    assert field.fontMetrics().horizontalAdvance(code) < room


def test_FIBR0505_a_shown_code_cannot_be_selected_or_copied(
    qtbot: Any, service: AuthService
) -> None:
    """Showing it must not reopen what FIBR-0497 closed: a selection goes to X11
    PRIMARY and Ctrl+C to the clipboard, both around the auto-clear guard."""
    clipboard = QApplication.clipboard()
    clipboard.setText("before")
    dialog, toggle, code = _dialog_with_a_code(qtbot, service)
    field = dialog._recovery_code
    dialog.show()
    field.setText(code)
    field.selectAll()  # made while hidden, still there when the code appears
    toggle.click()
    assert not field.hasSelectedText()

    line = QPoint(4, field.height() // 2)
    for select in (
        field.selectAll,
        lambda: qtbot.keyClick(field, "a", Qt.KeyboardModifier.ControlModifier),
        lambda: qtbot.keyClick(
            field, Qt.Key.Key_Home, Qt.KeyboardModifier.ShiftModifier
        ),
        lambda: qtbot.mouseDClick(field, Qt.MouseButton.LeftButton, pos=line),
    ):
        select()
        assert not field.hasSelectedText()
        qtbot.keyClick(field, "c", Qt.KeyboardModifier.ControlModifier)
        assert clipboard.text() == "before"
    assert field.text() == code, "and the code is still there to correct"
    qtbot.mouseClick(field, Qt.MouseButton.LeftButton, pos=line)  # releases Ctrl


@pytest.mark.parametrize("left_by", ["submit", "typing over it"])
def test_FIBR0505_undo_does_not_bring_a_code_back(
    qtbot: Any, service: AuthService, left_by: str
) -> None:
    """Undo put the submitted code back selected, and without the signal that
    drops a selection, so Ctrl+C then copied it."""
    clipboard = QApplication.clipboard()
    clipboard.setText("before")
    dialog, toggle, code = _dialog_with_a_code(qtbot, service)
    field = dialog._recovery_code
    dialog.show()
    if left_by == "submit":
        qtbot.keyClicks(field, forge_wrong_code_with_a_valid_check_symbol(code))
        dialog._on_recovery_unlock()
        qtbot.waitUntil(lambda: dialog._worker is None, timeout=10_000)
        while dialog._countdown.isActive():
            dialog._tick_countdown()
    else:
        qtbot.keyClicks(field, code)
        field.selectAll()
        qtbot.keyClicks(field, "x")
    left = field.text()
    control = Qt.KeyboardModifier.ControlModifier
    if left_by == "submit":  # while still hidden, too
        qtbot.keyClick(field, "z", control)
        assert field.text() == ""
    toggle.click()
    qtbot.keyClick(field, "z", control)
    assert field.text() == left and not field.hasSelectedText()
    qtbot.keyClick(field, "c", control)
    assert clipboard.text() == "before"
    qtbot.mouseClick(field, Qt.MouseButton.LeftButton)  # releases Ctrl


@pytest.mark.parametrize("route", ["_password", "_recovery_code"])
def test_FIBR0505_a_refused_attempt_gives_the_field_back(
    qtbot: Any, service: AuthService, route: str
) -> None:
    """Focus fell to the show button and stayed there, so a user who typed the
    password again at once typed nothing, and a space showed the code field."""
    dialog, toggle, code = _dialog_with_a_code(qtbot, service)
    dialog.show()
    field = getattr(dialog, route)
    field.setFocus()
    if route == "_password":
        field.setText("not the password")
        dialog._on_unlock()
    else:
        field.setText(forge_wrong_code_with_a_valid_check_symbol(code))
        dialog._on_recovery_unlock()
    qtbot.waitUntil(lambda: dialog._worker is None, timeout=10_000)
    assert dialog._countdown.isActive(), "precondition: the wait runs"
    assert not toggle.isEnabled()
    assert dialog.focusWidget() is None, "nothing a stray key could press"

    while dialog._countdown.isActive():
        dialog._tick_countdown()
    assert toggle.isEnabled()
    assert dialog.focusWidget() is field


@pytest.mark.parametrize("route", ["_password", "_recovery_code"])
def test_FIBR0505_an_uncounted_failure_gives_the_field_back(
    qtbot: Any, service: AuthService, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    dialog, _toggle, code = _dialog_with_a_code(qtbot, service)

    def exhausted(_raw: bytearray) -> bool:
        raise MemoryError

    monkeypatch.setattr(service, "complete_unlock", exhausted)
    monkeypatch.setattr(service, "complete_recovery_unlock", exhausted)
    dialog.show()
    field = getattr(dialog, route)
    field.setFocus()
    if route == "_password":
        field.setText("dummy")
        dialog._on_unlock()
    else:
        field.setText(code)
        dialog._on_recovery_unlock()
    qtbot.waitUntil(lambda: dialog._worker is None, timeout=10_000)
    assert not dialog._countdown.isActive(), "precondition: not charged"
    assert dialog.focusWidget() is field


def test_FIBR0505_a_submit_the_wait_refuses_keeps_its_place(
    qtbot: Any, service: AuthService
) -> None:
    dialog, toggle, _code = _dialog_with_a_code(qtbot, service)
    UnlockThrottle().record_failure(datetime.now(UTC))
    dialog.show()
    dialog._recovery_code.setFocus()
    dialog._recovery_code.setText("ABCD")
    toggle.click()
    dialog._on_recovery_unlock()
    assert dialog._countdown.isActive(), "precondition: the wait refused it"
    assert dialog._recovery_code.echoMode() == QLineEdit.EchoMode.Password, (
        "the button that hides it is off for the whole wait"
    )
    while dialog._countdown.isActive():
        dialog._tick_countdown()
    assert dialog.focusWidget() is dialog._recovery_code


def test_FIBR0505_the_end_of_the_wait_takes_no_focus(
    qtbot: Any, service: AuthService
) -> None:
    dialog, _toggle, _code = _dialog_with_a_code(qtbot, service)
    UnlockThrottle().record_failure(datetime.now(UTC))
    dialog.show()
    dialog._on_unlock()
    dialog._restore_button.setFocus()
    while dialog._countdown.isActive():
        dialog._tick_countdown()
    assert dialog.focusWidget() is dialog._restore_button


def test_FIBR0505_submitting_hides_the_code_again(
    qtbot: Any, service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog, toggle, code = _dialog_with_a_code(qtbot, service)
    toggle.click()
    dialog._recovery_code.setText(code)
    dialog._on_recovery_unlock()
    assert dialog._recovery_code.echoMode() == QLineEdit.EchoMode.Password
    assert not toggle.isChecked()
    qtbot.waitUntil(lambda: dialog._worker is None, timeout=10_000)


def test_FIBR0505_no_show_button_without_a_recovery_code(
    qtbot: Any, service: AuthService
) -> None:
    create_vault(service)
    service.lock()
    dialog = _dialog(qtbot, service)
    assert dialog.findChild(QToolButton, "unlock_show_recovery_code").isHidden()


@pytest.mark.parametrize("cut_pages", [1, 3])
def test_FIBR0588_an_old_vault_cut_short_is_not_a_wrong_password(
    qtbot: Any, paths: tuple[Path, Path], service: AuthService, cut_pages: int
) -> None:
    """Cut between two pages, every page that is left passes its check."""
    vault, _params, key = create_v1_vault(*paths)
    vault.close()
    size = paths[0].stat().st_size
    with paths[0].open("r+b") as handle:
        handle.truncate(size - cut_pages * 4096)
    dialog = _dialog(qtbot, service)
    dialog._on_derived(key)
    assert "file is damaged" in dialog._error.text(), dialog._error.text()
    assert UnlockThrottle().load().fail_count == 0
    assert key == bytearray(32), "security-model INV-3"


def test_FIBR0588_a_settings_file_not_allowed_to_be_read_says_so(
    qtbot: Any, service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Freeing disk space, which it advised, does not help."""

    def refused(*_args: Any) -> None:
        raise KdfPolicyError("unreadable") from PermissionError(13, "Permission denied")

    dialog = _dialog(qtbot, service)
    monkeypatch.setattr(service, "complete_unlock", refused)
    dialog._on_derived(bytearray(32))
    assert "not allowed to read" in dialog._error.text(), dialog._error.text()
