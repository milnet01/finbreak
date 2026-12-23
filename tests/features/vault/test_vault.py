"""FIBR-0004 — the security-spine vertical slice. Enforces tests/features/vault/spec.md.

The crypto/vault/service/repository layers are unit- and feature-tested
headless; the two UI round-trips (INV-5 first-run widget, INV-6 unlock widget +
main window) use the pytest-qt `qtbot` fixture. Every on-disk vault lives under
`tmp_path`; no test touches the network or real financial data (testing.md § 6).
"""

import ast
import json
import logging
import os
import re
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from argon2.exceptions import HashingError
from PySide6.QtWidgets import QStackedWidget, QTabWidget
from sqlcipher3.dbapi2 import DatabaseError

import finbreak
from conftest import _PW, default_cipher_level, read_cipher_defaults
from finbreak import crypto
from finbreak.crypto import (
    ARGON2_MEMORY_KIB,
    ARGON2_PARALLELISM,
    ARGON2_TIME_COST,
    KEY_LEN,
    SALT_LEN,
    derive_key,
    load_and_validate_params,
    validate_params,
)
from finbreak.errors import KdfPolicyError, VaultLockedError, VaultStateError
from finbreak.migrations import (
    _MIGRATIONS,
    DEFAULT_ACCOUNT_NAME,
    LATEST_SCHEMA_VERSION,
)
from finbreak.models import FORMAT_VERSION, KdfParams
from finbreak.repositories.accounts import AccountRepository
from finbreak.services.auth import AuthService
from finbreak.services.categorization import CategorizationService
from finbreak.services.transactions import (
    TransactionService,
    parse_transaction,
    to_display_decimal,
    to_minor,
)
from finbreak.vault import Vault

# These enforce tests/features/vault/spec.md, so the whole module is a
# feature-conformance suite — without the marker `pytest -m features` would
# silently run zero security-spine tests (testing.md § 3.2).
pytestmark = pytest.mark.features


def _params(salt: bytes) -> KdfParams:
    """A valid, at-floor KdfParams for the given salt."""
    return KdfParams(
        format_version=FORMAT_VERSION,
        memory_kib=ARGON2_MEMORY_KIB,
        time_cost=ARGON2_TIME_COST,
        parallelism=ARGON2_PARALLELISM,
        key_len=KEY_LEN,
        salt_len=SALT_LEN,
        salt=salt,
    )


@pytest.fixture
def service(paths) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    yield svc
    svc.lock()


def _default_id(service: AuthService) -> int:
    """The seeded Default account's id (resolved by name), for the account_id
    every transaction now requires (FIBR-0005). Call after first_run/unlock."""
    accounts = AccountRepository(service._vault.connection).list_all()
    return next(a.id for a in accounts if a.name == DEFAULT_ACCOUNT_NAME)


# --------------------------------------------------------------------------- #
# INV-1 — encrypted at rest, integrity-checked
# --------------------------------------------------------------------------- #
def test_INV1_encrypted_at_rest_hmac_and_tamper_detection(paths):
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    params = _params(salt)

    vault = Vault(vault_path, sidecar_path)
    vault.create(derive_key(bytearray(_PW), salt, params), params, "ZAR", 2)
    vault.close()

    magic = vault_path.read_bytes()[:16]
    assert magic != b"SQLite format 3\x00", (
        "vault must be ciphertext, not SQLite plaintext"
    )

    # Correct raw key re-opens and reports the HMAC defaults.
    reopened = Vault(vault_path, sidecar_path)
    reopened.open(derive_key(bytearray(_PW), salt, params))
    conn = reopened.connection
    assert conn.execute("PRAGMA cipher_use_hmac").fetchone()[0] == "1"
    assert conn.execute("PRAGMA cipher_hmac_algorithm").fetchone()[0] == "HMAC_SHA512"
    reopened.close()

    # Wrong key raises DatabaseError on first read.
    wrong = derive_key(bytearray(b"the wrong password"), salt, params)
    with pytest.raises(DatabaseError):
        Vault(vault_path, sidecar_path).open(wrong)

    # A flipped body byte fails the HMAC → DatabaseError even with the right key.
    # Flip inside page 1 (past the 16-byte plaintext salt) — the page the schema
    # read below checks, per INV-1's stated first-read mechanism.
    raw = bytearray(vault_path.read_bytes())
    raw[100] ^= 0xFF
    vault_path.write_bytes(raw)
    with pytest.raises(DatabaseError):
        Vault(vault_path, sidecar_path).open(derive_key(bytearray(_PW), salt, params))


def test_connection_pins_hmac_and_busy_timeout(paths):
    """Every connection pins the defense-in-depth PRAGMAs: HMAC integrity is set
    explicitly ON (FIBR-0077, not left resting on the SQLCipher-4 default a dep
    bump could flip) and a 5s busy_timeout is applied so a transient lock (a
    second instance, a slow backup/AV) waits instead of raising a raw
    OperationalError (FIBR-0076)."""
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    params = _params(salt)

    v = Vault(vault_path, sidecar_path)
    v.create(derive_key(bytearray(_PW), salt, params), params, "ZAR", 2)
    v.close()

    reopened = Vault(vault_path, sidecar_path)
    reopened.open(derive_key(bytearray(_PW), salt, params))
    conn = reopened.connection
    assert conn.execute("PRAGMA cipher_use_hmac").fetchone()[0] == "1"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    reopened.close()


# --------------------------------------------------------------------------- #
# INV-2 — strong, pinned, non-downgradeable KDF
# --------------------------------------------------------------------------- #
def test_INV2a_derivation_length_deterministic_salt_sensitive():
    salt = bytes(SALT_LEN)
    key1 = derive_key(bytearray(_PW), salt, _params(salt))
    key2 = derive_key(bytearray(_PW), salt, _params(salt))
    assert isinstance(key1, bytearray) and len(key1) == KEY_LEN
    assert bytes(key1) == bytes(key2), "same inputs must derive the same key"

    other_salt = bytes([7]) * SALT_LEN
    key3 = derive_key(bytearray(_PW), other_salt, _params(other_salt))
    assert bytes(key3) != bytes(key1), "a different salt must give a different key"


def test_INV2b_memory_floor_is_directional():
    below = _params(bytes(SALT_LEN))
    below.memory_kib = ARGON2_MEMORY_KIB - 1
    with pytest.raises(KdfPolicyError):
        validate_params(below)

    validate_params(_params(bytes(SALT_LEN)))  # exactly at the floor — allowed

    above = _params(bytes(SALT_LEN))
    above.memory_kib = ARGON2_MEMORY_KIB + 1024
    validate_params(above)  # above the floor — allowed (creation pin can rise)


@pytest.mark.parametrize("field", ["time_cost", "parallelism"])
def test_INV2b_cost_floor_refuses_below_one_as_policy_error(field):
    """INV-2 floors iterations and parallelism at 1, Argon2id's own minimum, so
    a recorded 0 (or less) is a clean ``KdfPolicyError`` on open rather than an
    uncaught ``HashingError`` / ``OverflowError`` out of ``derive_key``
    (FIBR-0341). The floor is one-sided like the memory floor: at 1 and far
    above it still pass, because a ceiling here would bind existing vaults."""
    for bad in (0, -1):
        params = _params(bytes(SALT_LEN))
        setattr(params, field, bad)
        with pytest.raises(KdfPolicyError):
            validate_params(params)

    # Far above 1, but still a record Argon2id can run: parallelism is bounded
    # by its 8 KiB of memory per lane (FIBR-0499).
    far_above = 10_000 if field == "time_cost" else ARGON2_MEMORY_KIB // 8
    for good in (1, far_above):
        params = _params(bytes(SALT_LEN))
        setattr(params, field, good)
        validate_params(params)


@pytest.mark.parametrize(
    ("field", "value", "memory_kib"),
    [
        ("memory_kib", 2**32, 2**32),
        ("time_cost", 2**32, ARGON2_MEMORY_KIB),
        # Under 8 KiB per lane.
        ("parallelism", ARGON2_MEMORY_KIB // 8 + 1, ARGON2_MEMORY_KIB),
        # Past Argon2's lane limit, with the memory those lanes would need, so
        # the per-lane check above cannot be what refuses it.
        ("parallelism", 2**24, 8 * 2**24),
    ],
)
def test_FIBR0499_a_record_argon2id_cannot_run_is_a_policy_error(
    field, value, memory_kib
):
    """``validate_params`` refused only the low side, so a damaged record
    Argon2id cannot run passed it and escaped ``derive_key`` as HashingError
    or OverflowError, which the unlock worker reports as an unexpected
    failure rather than as damaged settings."""
    params = _params(bytes(SALT_LEN))
    params.memory_kib = memory_kib
    setattr(params, field, value)
    if value != 2**24:  # cheap to prove; deriving 128 GiB is not
        with pytest.raises((HashingError, OverflowError)):
            derive_key(bytearray(b"pw"), params.salt, params)  # really unrunnable
    with pytest.raises(KdfPolicyError):
        validate_params(params)


def test_INV2c_exact_format_rejects_wrong_lengths():
    wrong_key_len = _params(bytes(SALT_LEN))
    wrong_key_len.key_len = KEY_LEN * 2
    with pytest.raises(KdfPolicyError):
        validate_params(wrong_key_len)

    long_salt = _params(bytes(SALT_LEN + 1))
    with pytest.raises(KdfPolicyError):
        validate_params(long_salt)

    lying_salt_len = _params(bytes(SALT_LEN))
    lying_salt_len.salt_len = SALT_LEN + 1  # field disagrees with the real salt
    with pytest.raises(KdfPolicyError):
        validate_params(lying_salt_len)


@pytest.mark.parametrize(
    "content",
    [
        "this is not json{",
        "",
        json.dumps({"format_version": 1}),  # missing the other six fields
        json.dumps({"format_version": 1, "memory_kib": ARGON2_MEMORY_KIB}),
        json.dumps(  # all fields present, but one has the wrong type
            {
                "format_version": 1,
                "memory_kib": "not-an-int",
                "time_cost": ARGON2_TIME_COST,
                "parallelism": ARGON2_PARALLELISM,
                "key_len": KEY_LEN,
                "salt_len": SALT_LEN,
                "salt_hex": "00" * SALT_LEN,
            }
        ),
        json.dumps(  # salt_hex is not valid hexadecimal
            {
                "format_version": 1,
                "memory_kib": ARGON2_MEMORY_KIB,
                "time_cost": ARGON2_TIME_COST,
                "parallelism": ARGON2_PARALLELISM,
                "key_len": KEY_LEN,
                "salt_len": SALT_LEN,
                "salt_hex": "zz" * SALT_LEN,
            }
        ),
        json.dumps(  # an unknown/future format_version is refused, not reinterpreted
            {
                "format_version": FORMAT_VERSION + 1,
                "memory_kib": ARGON2_MEMORY_KIB,
                "time_cost": ARGON2_TIME_COST,
                "parallelism": ARGON2_PARALLELISM,
                "key_len": KEY_LEN,
                "salt_len": SALT_LEN,
                "salt_hex": "00" * SALT_LEN,
            }
        ),
        json.dumps(  # a hand-edited zero cost: the open path's clean refusal
            {  # (FIBR-0341), never argon2's HashingError from derive_key
                "format_version": 1,
                "memory_kib": ARGON2_MEMORY_KIB,
                "time_cost": 0,
                "parallelism": ARGON2_PARALLELISM,
                "key_len": KEY_LEN,
                "salt_len": SALT_LEN,
                "salt_hex": "00" * SALT_LEN,
            }
        ),
    ],
)
def test_INV2c_malformed_sidecar_raises_kdf_policy_error(tmp_path, content):
    sidecar = tmp_path / "vault.kdf.json"
    sidecar.write_text(content)
    with pytest.raises(KdfPolicyError):
        load_and_validate_params(sidecar)


# --------------------------------------------------------------------------- #
# INV-3 — key lifetime and wipe
# --------------------------------------------------------------------------- #
def test_INV3_lock_wipes_key_and_locks_out_queries(service):
    service.first_run(bytearray(_PW), "ZAR")
    key_buffer = service._key
    assert key_buffer is not None and any(key_buffer), "an unlocked service holds a key"

    service.lock()
    assert bytes(key_buffer) == bytes(len(key_buffer)), "lock must zero the key buffer"
    assert service._key is None

    with pytest.raises(VaultLockedError):
        TransactionService(service._vault).list_transactions()


def test_INV3_idle_autolock_wipes_key(service):
    service.first_run(bytearray(_PW), "ZAR")
    key_buffer = service._key
    service._on_idle_timeout()
    assert bytes(key_buffer) == bytes(len(key_buffer))
    assert service._key is None


def test_INV3_idle_timeout_noop_when_already_locked(service):
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    fired = []
    service.on_auto_lock = lambda: fired.append(True)
    service._on_idle_timeout()  # a stale queued fire when already locked
    assert fired == [], "must not route/notify the UI when there is no key held"


class _SpyTimer:
    """A stand-in QTimer that records start() calls and models active state — it
    stands in for an ARMED timer, so isActive() is True until stop() (FIBR-0114;
    the isActive() gate is FIBR-0135's "Never" guard in notify_activity)."""

    def __init__(self) -> None:
        self.starts = 0
        self._active = True

    def start(self, *args: object) -> None:
        self.starts += 1
        self._active = True

    def stop(self) -> None:
        self._active = False

    def isActive(self) -> bool:
        return self._active


def test_FIBR0114_notify_activity_restarts_running_idle_timer(service):
    # The auto-lock is an INACTIVITY timer: user activity must RESET the countdown so
    # the timeout is measured from the last interaction, not from unlock (FIBR-0114).
    service.first_run(bytearray(_PW), "ZAR")  # unlock -> _key held
    service._timer = _SpyTimer()  # stand in for the armed timer (headless has none)
    service.notify_activity()
    assert service._timer.starts == 1, "activity must re-arm the idle countdown"


def test_FIBR0114_notify_activity_noop_when_locked(service):
    # A stray input event after the vault locks must not touch a (non-existent) timer.
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    service._timer = _SpyTimer()
    service.notify_activity()
    assert service._timer.starts == 0, "no key held -> no re-arm"


def test_INV3_exit_handler_wipes_and_is_noop_when_locked(service):
    service.first_run(bytearray(_PW), "ZAR")
    key_buffer = service._key
    service.on_about_to_quit()
    assert bytes(key_buffer) == bytes(len(key_buffer))
    service.on_about_to_quit()  # already locked — must be a no-op, not a crash
    assert service._key is None, "the exit handler leaves no key behind"


def test_INV3_password_buffer_is_wiped_on_every_entry_point(service, paths):
    first_run_pw = bytearray(_PW)
    service.first_run(first_run_pw, "ZAR")
    assert bytes(first_run_pw) == bytes(len(first_run_pw)), (
        "first_run must wipe the password"
    )
    service.lock()

    good_pw = bytearray(_PW)
    assert service.unlock(good_pw) is True
    assert bytes(good_pw) == bytes(len(good_pw)), "unlock must wipe on success"
    service.lock()

    bad_pw = bytearray(b"the wrong password")
    assert service.unlock(bad_pw) is False
    assert bytes(bad_pw) == bytes(len(bad_pw)), (
        "unlock must wipe on the wrong-password path"
    )
    assert service._key is None

    other = AuthService(*paths)
    pw, confirm = bytearray(b"aaa"), bytearray(b"bbb")
    with pytest.raises(ValueError):
        other.validate_first_run(pw, confirm, "ZAR")
    assert bytes(pw) == bytes(len(pw)) and bytes(confirm) == bytes(len(confirm))


# --------------------------------------------------------------------------- #
# INV-4 — one transaction, one DB transaction, exact money
# --------------------------------------------------------------------------- #
def test_INV4a_failed_write_rolls_back(service, monkeypatch):
    service.first_run(bytearray(_PW), "ZAR")
    from finbreak.repositories.transactions import TransactionRepository

    def boom(self):
        # The INSERT has run on this connection but is not committed. Prove it's
        # live HERE, so the post-reopen absence proves a real rollback — not that
        # the INSERT never happened (which would also yield 0 rows).
        live = self._conn.execute("SELECT count(*) FROM transactions").fetchone()[0]
        assert live == 1, "the INSERT must be visible on the connection pre-commit"
        raise RuntimeError("simulated failure after INSERT, before commit")

    monkeypatch.setattr(TransactionRepository, "_commit", boom)
    with pytest.raises(RuntimeError):
        TransactionService(service._vault).add_transaction(
            _default_id(service), "2026-07-01", "-12.34", "coffee"
        )

    service.lock()
    service.unlock(bytearray(_PW))
    rows = TransactionService(service._vault).list_transactions()
    assert len(rows) == 0, f"a rolled-back INSERT must be invisible; found {len(rows)}"


def test_INV4a_money_round_trips_exactly(service):
    service.first_run(bytearray(_PW), "ZAR")
    txs = TransactionService(service._vault)
    txs.add_transaction(_default_id(service), "2026-07-01", "-12.34", "coffee")

    rows = txs.list_transactions()
    assert len(rows) == 1
    transaction, display, _account, _category = rows[0]
    assert transaction.amount_minor == -1234, (
        "money is stored as signed integer minor units"
    )
    assert display == Decimal("-12.34"), (
        "and reconstructs exactly, with no float round-trip"
    )


@pytest.mark.parametrize(
    "occurred_on, amount, description",
    [
        ("2026-07-01", "1.005", "too many fractional digits"),
        ("2026-07-01", "0", "zero"),
        ("2026-07-01", "0.00", "zero"),
        ("2026-07-01", "abc", "not a number"),
        ("2026-07-01", "nan", "not finite"),
        ("2026-07-01", "inf", "not finite"),
        ("2026-07-01", "-12.34", ""),
        ("2026-07-01", "-12.34", "   "),
        ("not-a-date", "-12.34", "bad date"),
        # FIBR-0216 — past SQLite's signed 64-bit INTEGER. These used to sail
        # through here and fail at the INSERT as an OverflowError, a class no
        # caller catches, escaping ManualEntryDialog's slot.
        ("2026-07-01", "1E19", "too large"),
        ("2026-07-01", "-1E19", "too large, negative"),
        ("2026-07-01", "92233720368547758.08", "one minor unit over the bound"),
        # FIBR-0222 — an exponent large enough to overflow the Decimal context
        # inside the scaling itself, one step BEFORE the 64-bit bound above is
        # compared. `decimal.Overflow` is an ArithmeticError, not a ValueError,
        # so it escaped ManualEntryDialog's handler exactly like FIBR-0216's
        # OverflowError did — same class of crash, one guard too late.
        ("2026-07-01", "1e999999", "huge exponent"),
        ("2026-07-01", "-1e999999", "huge exponent, negative"),
    ],
)
def test_INV4b_rejects_bad_money_input(occurred_on, amount, description):
    with pytest.raises(ValueError):
        parse_transaction(occurred_on, amount, description, exponent=2)


def test_INV4b_dialog_refuses_a_huge_exponent_instead_of_dying(qtbot, service):
    """FIBR-0222 — the rejection above is only worth anything if it reaches the
    user. A `decimal.Overflow` walked straight through `_on_add`'s `except
    ValueError` and killed the Qt slot, silently: no error text, no row, no
    traceback the user could see. Drives the DIALOG, not the parser, because
    that class distinction is invisible from `parse_transaction`'s side."""
    from finbreak.ui.manual_entry import ManualEntryDialog

    service.first_run(bytearray(_PW), "ZAR")
    transactions = TransactionService(service._vault)
    dialog = ManualEntryDialog(service)
    qtbot.addWidget(dialog)
    dialog._amount.setText("1e999999")
    dialog._description.setText("huge")
    dialog._add_button.click()

    assert dialog._error.text() != "", "the refusal is shown in-dialog"
    assert transactions.list_transactions() == [], "and nothing is stored"


@pytest.mark.parametrize(
    ("spelling", "canonical"),
    [
        ("2026-07-15", "2026-07-15"),
        ("20260715", "2026-07-15"),  # compact ISO — fromisoformat accepts it
        ("2026-W29-3", "2026-07-15"),  # ISO week date — same day, same value
    ],
)
def test_INV4b_date_is_canonicalised_not_just_validated(spelling, canonical):
    """FIBR-0216 — `date.fromisoformat` accepts more spellings of one day than it
    looks like, and everything downstream compares `occurred_on` as a STRING, so
    storing the input verbatim would sort and group two spellings of the same date
    apart. Latent (every current caller arrives via `strptime().isoformat()` or a
    QDateEdit), which is why it is cheap to close now."""
    assert parse_transaction(spelling, "-12.34", "x", 2)[0] == canonical


def test_INV4b_accepts_the_largest_storable_amount():
    """The bound is inclusive, so the largest value SQLite can hold still parses —
    a guard that rejected it would be an off-by-one nobody would notice (FIBR-0216).
    """
    at_bound = parse_transaction("2026-07-01", "92233720368547758.07", "max", 2)[1]
    assert at_bound == 2**63 - 1


def test_INV4b_accepts_either_sign_and_large_magnitude():
    assert parse_transaction("2026-07-01", "-12.34", "out", 2)[1] == -1234
    assert parse_transaction("2026-07-01", "50.00", "in", 2)[1] == 5000
    # trailing zeros beyond the exponent are the same value — accepted, not
    # rejected as "too many fractional digits" (12.340 == 12.34).
    assert parse_transaction("2026-07-01", "12.340", "trailing zero", 2)[1] == 1234
    assert parse_transaction("2099-01-01", "10.00", "future date allowed", 2)[1] == 1000
    big = parse_transaction("2026-07-01", "90000000000000.00", "big", 2)[1]
    assert big == 9_000_000_000_000_000


def test_INV4b_to_display_decimal_inverts_scaling():
    assert to_display_decimal(-1234, 2) == Decimal("-12.34")
    assert to_display_decimal(5000, 2) == Decimal("50.00")


# --- to_minor: the forward conversion the five call-sites share (FIBR-0181) --- #
@pytest.mark.parametrize(
    "amount,exponent,expected",
    [
        (Decimal("12.34"), 2, 1234),
        (Decimal("-12.34"), 2, -1234),
        (Decimal("0"), 2, 0),
        (Decimal("50.00"), 2, 5000),
        (Decimal("12.340"), 2, 1234),  # trailing zero is the same value
        (Decimal("7"), 0, 7),  # zero-decimal currency (JPY-style)
        (Decimal("1.234"), 3, 1234),  # three-decimal currency (KWD-style)
        (Decimal("90000000000000.00"), 2, 9_000_000_000_000_000),
    ],
)
def test_FIBR0181_to_minor_scales_exactly(amount, exponent, expected):
    assert to_minor(amount, exponent) == expected


def test_FIBR0181_to_minor_inverts_to_display_decimal():
    # The pair is a round-trip in both directions for every stored value.
    for minor in (-9999, -1234, -1, 0, 1, 5000, 123456789):
        assert to_minor(to_display_decimal(minor, 2), 2) == minor


@pytest.mark.parametrize(
    "amount,expected",
    [
        (Decimal("0.005"), 0),  # exactly .5 minor → half-EVEN → down to 0
        (Decimal("0.015"), 2),  # exactly 1.5 minor → half-EVEN → up to 2
        (Decimal("0.004"), 0),
        (Decimal("0.006"), 1),
        (Decimal("-0.005"), 0),
        (Decimal("-0.006"), -1),
    ],
)
def test_FIBR0181_to_minor_rounds_half_even_below_the_minor_unit(amount, expected):
    # Sub-minor input can't reach here through parse_transaction (INV-4b rejects
    # it), but the helper is shared — pin the rounding rather than leave it
    # implicit. Half-even matches Decimal.to_integral_value()'s default.
    assert to_minor(amount, 2) == expected


def test_FIBR0181_to_minor_matches_both_replaced_idioms():
    # The five call-sites this helper replaces used two spellings: `* 10**exp`
    # (alerts, forecast, standard_bank, ofx) and `.scaleb(exp)` (parse_transaction).
    # Lock that they agree, so the consolidation changed no stored value.
    for amount in (
        Decimal("12.34"),
        Decimal("-0.01"),
        Decimal("0.005"),
        Decimal("999999.99"),
        Decimal("1E+3"),
        Decimal("1.2345678901234567890123456"),
    ):
        assert to_minor(amount, 2) == int((amount * (10**2)).to_integral_value())
        assert to_minor(amount, 2) == int(amount.scaleb(2).to_integral_value())


# --------------------------------------------------------------------------- #
# INV-5 — first-run vs unlock routing, with mixed-state guard
# --------------------------------------------------------------------------- #
def test_INV5_routes_first_run_when_neither_file_present(service):
    assert service.state() == "first_run"


def test_INV5_routes_unlock_when_both_present(service):
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    assert service.state() == "unlock"


def test_INV5_sidecar_without_vault_is_mixed_state(paths):
    _, sidecar_path = paths
    sidecar_path.write_text("{}")
    with pytest.raises(VaultStateError):
        AuthService(*paths).state()


def test_INV5_vault_without_sidecar_is_mixed_state(paths):
    vault_path, _ = paths
    vault_path.write_bytes(b"not empty")
    with pytest.raises(VaultStateError):
        AuthService(*paths).state()


def test_INV5_first_run_validation_rejects_and_writes_nothing(service, paths):
    vault_path, sidecar_path = paths
    with pytest.raises(ValueError):
        service.validate_first_run(bytearray(_PW), bytearray(b"different"), "ZAR")
    with pytest.raises(ValueError):
        service.validate_first_run(bytearray(_PW), bytearray(_PW), "XYZ")
    with pytest.raises(ValueError):
        service.validate_first_run(bytearray(b""), bytearray(b""), "ZAR")
    assert not vault_path.exists() and not sidecar_path.exists()


def test_INV5_first_run_creates_settings_and_both_files(service, paths):
    vault_path, sidecar_path = paths
    service.first_run(bytearray(_PW), "ZAR")
    conn = service._vault.connection
    assert (
        conn.execute("SELECT value FROM settings WHERE key='base_currency'").fetchone()[
            0
        ]
        == "ZAR"
    )
    assert (
        conn.execute(
            "SELECT value FROM settings WHERE key='minor_unit_exponent'"
        ).fetchone()[0]
        == "2"
    )
    # First-run now migrates the fresh v1 baseline straight to the latest
    # schema (FIBR-0005 D1), so a new vault lands at LATEST_SCHEMA_VERSION,
    # not v1.
    assert (
        conn.execute("SELECT version FROM schema_version").fetchone()[0]
        == LATEST_SCHEMA_VERSION
    )
    assert vault_path.exists() and sidecar_path.exists()


def test_create_failure_after_conn_live_resets_lock_state(paths, monkeypatch):
    """A failure in run_migrations / _write_sidecar — after the connection is
    live — must close it and reset the vault to locked, never leak an open,
    unlocked connection (which silently defeats the VaultLockedError guard).
    Mirrors open()'s existing close-and-reset. (indie-review H-A)"""
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    params = _params(salt)

    def boom(self, _params):
        raise RuntimeError("simulated failure after the connection is live")

    monkeypatch.setattr(Vault, "_write_sidecar", boom)
    vault = Vault(vault_path, sidecar_path)
    with pytest.raises(RuntimeError):
        vault.create(derive_key(bytearray(_PW), salt, params), params, "ZAR", 2)

    with pytest.raises(VaultLockedError):
        _ = vault.connection  # the leaked connection must be gone → locked


def test_INV5_first_run_writes_vault_before_sidecar(service, paths, monkeypatch):
    vault_path, sidecar_path = paths

    # The ORDER is the contract and it is unchanged; what moved is which
    # function writes the sidecar. FIBR-0019 § 4.5 step 6 takes create() off the
    # sidecar entirely (`write_sidecar=False`) and step 7 writes the v2 slots
    # object instead, precisely so a crash between the two cannot leave a v1
    # sidecar standing over a DEK-keyed database. So the crash is injected into
    # the writer first-run now calls.
    def boom(sidecar_path, sidecar):
        raise RuntimeError("simulated crash before the sidecar is written")

    monkeypatch.setattr("finbreak.services.auth.write_sidecar_v2", boom)
    with pytest.raises(RuntimeError):
        service.first_run(bytearray(_PW), "ZAR")

    assert vault_path.exists(), "the vault is created first"
    assert not sidecar_path.exists(), (
        "the sidecar is written last — absent after a mid-write crash"
    )
    with pytest.raises(VaultStateError):
        AuthService(*paths).state()  # the next launch catches the mixed state


# --------------------------------------------------------------------------- #
# INV-6 — unlock/lock round-trip (headless core + UI)
# --------------------------------------------------------------------------- #
def test_INV6_unlock_lock_roundtrip_headless(service):
    service.first_run(bytearray(_PW), "ZAR")
    TransactionService(service._vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "coffee"
    )
    service.lock()

    assert service.unlock(bytearray(b"the wrong password")) is False
    assert service._key is None, "a wrong password retains no key"

    assert service.unlock(bytearray(_PW)) is True
    assert len(TransactionService(service._vault).list_transactions()) == 1
    service.lock()
    assert service._key is None


def test_INV6_unlock_widget_roundtrip(qtbot, service):
    # Re-homed FIBR-0051: UnlockWidget(QWidget) → UnlockDialog(QDialog); the
    # signals + fields (._password/._unlock_button/.unlocked/.unlock_failed) are
    # unchanged, so this round-trip is a mechanical rename.
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")
    TransactionService(service._vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "coffee"
    )
    service.lock()

    widget = UnlockDialog(service)
    qtbot.addWidget(widget)

    # 15 s, not 5 s: each click runs a real 47 MiB Argon2id derivation on a
    # worker thread; a loaded/constrained CI runner can approach 5 s (flake).
    widget._password.setText("the wrong password")
    with qtbot.waitSignal(widget.unlock_failed, timeout=15000):
        widget._unlock_button.click()
    assert service._key is None
    assert widget._error.text() != "", "a failed unlock shows a message"

    # FIBR-0095: a wrong attempt now imposes a 1 s backoff (button disabled + the
    # entry gate owes a delay). Clear it so this FIBR-0004 round-trip exercises the
    # unlock path, not the separately-tested throttle (tests/features/unlock_throttle).
    widget._countdown.stop()
    widget._throttle.reset()
    widget._set_submit_enabled(True)

    widget._password.setText(_PW.decode())
    with qtbot.waitSignal(widget.unlocked, timeout=15000):
        widget._unlock_button.click()
    assert service._key is not None


def test_INV6_unlock_ignores_reentrant_submit_while_deriving(qtbot, service):
    # A second submit while a derivation is in flight must be ignored — else it
    # would spawn a second worker and orphan the first (guard: unlock.py).
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    widget = UnlockDialog(service)
    qtbot.addWidget(widget)

    widget._password.setText(_PW.decode())
    sentinel: Any = object()  # a stand-in, never run as a DeriveWorker
    widget._worker = sentinel  # simulate a derivation already running
    widget._on_unlock()
    assert widget._worker is sentinel, "a re-entrant submit must not replace the worker"
    assert widget._password.text() == _PW.decode(), "the password field is untouched"


def test_INV6_main_window_lists_saved_transaction(qtbot, service):
    # Re-homed FIBR-0051 into HomeView, then relocated to the Transactions tab when
    # Home became the dashboard (FIBR-0012 D7); the assertion re-points there.
    from finbreak.ui.transactions import TransactionsView

    service.first_run(bytearray(_PW), "ZAR")
    TransactionService(service._vault).add_transaction(
        _default_id(service), "2026-07-01", "-12.34", "coffee"
    )

    view = TransactionsView(
        TransactionService(service._vault), CategorizationService(service._vault)
    )
    qtbot.addWidget(view)
    assert view._table.model().rowCount() == 1, (
        "the saved transaction appears in the table"
    )


def test_main_window_date_field_renders_unambiguous_iso(qtbot, service):
    # The date picker shows YYYY/MM/DD, not the locale's ambiguous M/D/YY — a
    # 2026-07-04 date must read "2026/07/04" to any user regardless of locale.
    # Re-homed FIBR-0051: the manual-entry form (incl. the date field) moved from
    # MainWindow into ManualEntryDialog (D3).
    from PySide6.QtCore import QDate

    from finbreak.ui.manual_entry import ManualEntryDialog

    service.first_run(bytearray(_PW), "ZAR")
    dialog = ManualEntryDialog(service)
    qtbot.addWidget(dialog)
    dialog._date.setDate(QDate(2026, 7, 4))
    assert dialog._date.text() == "2026/07/04"


def test_INV6_idle_autolock_routes_ui_back_to_unlock(qtbot, service):
    # An idle auto-lock wipes the key + closes the vault; the shell must return
    # to the locked shell, else the next action hits a locked vault and crashes.
    # Rewritten FIBR-0051 (INV-4a) / reshaped FIBR-0052 (INV-3): AppShell/whole-
    # window-swap → a persistent MainWindow(QMainWindow) whose *content widget*
    # (now the tabbed workspace) is destroyed and swapped for the 🔒 Locked
    # placeholder + a re-opened UnlockDialog (same window instance).
    from finbreak.ui.main_window import MainWindow
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")  # leaves the service unlocked
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()  # drive past locked-file routing to a live workspace
    content = window.centralWidget()
    assert isinstance(content, QStackedWidget)
    workspace = content.currentWidget()
    assert isinstance(workspace, QTabWidget)
    assert workspace.objectName() == "workspace"
    home = workspace.currentWidget()
    assert home is not None
    assert home.objectName() == "tab_home"

    service._on_idle_timeout()  # the 10-minute idle timer fires
    assert service._key is None, "idle auto-lock wipes the key"
    locked = content.currentWidget()
    assert locked is not None
    assert locked.objectName() == "placeholder_locked"
    assert isinstance(window._dialog, UnlockDialog), (
        "the UI returns to the locked shell so no action reaches the locked vault"
    )


# --------------------------------------------------------------------------- #
# INV-7 — no plaintext secret on disk or in logs; 0o600 perms
# --------------------------------------------------------------------------- #
def test_INV7_sidecar_holds_no_secret(service, paths):
    """FIBR-0004 INV-7, in the weaker form FIBR-0019 leaves it.

    The sidecar no longer holds "only the salt + non-secret KDF parameters +
    format version": it now carries a WRAPPED DEK, which is none of those three.
    The honest replacement claim is *no UNWRAPPED key material*, and it is
    strictly weaker — FIBR-0019 § 4.4 says so rather than glossing it, and
    FIBR-0019 INV-4 is where the full scan lives (every form of the DEK, both
    KEKs, the password and the recovery code, in hex, base32 and raw bytes).
    What stays here is the shape: an exact key set, so a debug field or a cached
    derived key cannot be added to this file unnoticed.
    """
    _, sidecar_path = paths
    service.first_run(bytearray(_PW), "ZAR")
    text = sidecar_path.read_text(encoding="utf-8")
    assert _PW.decode() not in text
    assert set(json.loads(text)) == {"sidecar_version", "kdf", "slots"}
    assert set(json.loads(text)["kdf"]) == {
        "memory_kib",
        "time_cost",
        "parallelism",
        "key_len",
        "salt_len",
    }


def test_INV7_lifecycle_logs_carry_no_secret(service, caplog):
    password = _PW.decode()
    with caplog.at_level(logging.INFO, logger="finbreak"):
        service.first_run(bytearray(_PW), "ZAR")
        TransactionService(service._vault).add_transaction(
            _default_id(service), "2026-07-01", "-12.34", "coffee"
        )
        service.lock()
        service.unlock(bytearray(_PW))
        service.lock()
        service.unlock(bytearray(b"the wrong password"))

    messages = [record.getMessage() for record in caplog.records]
    joined = "\n".join(messages)
    assert password not in joined, "the master password must never be logged"
    assert "12.34" not in joined, "transaction amounts must not be logged"
    # The derived key — and its 64-char hex form (a plausible leak is logging
    # the `PRAGMA key = "x'<hex>'"` statement at DEBUG) — must never appear.
    params = service.load_params()
    key = derive_key(bytearray(_PW), params.salt, params)
    assert bytes(key).hex() not in joined, "the derived key (hex) must never be logged"
    assert bytes(key) not in joined.encode(), "the derived key bytes must not be logged"
    assert messages, "the cycle must emit at least one non-secret lifecycle line"


@pytest.mark.skipif(
    not hasattr(__import__("os"), "getuid"), reason="POSIX mode bits only"
)
def test_INV7_vault_and_sidecar_are_owner_only(service, paths):
    vault_path, sidecar_path = paths
    service.first_run(bytearray(_PW), "ZAR")
    assert vault_path.stat().st_mode & 0o777 == 0o600
    assert sidecar_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX mode bits only")
def test_INV7_data_dir_is_owner_only(tmp_path, monkeypatch):
    """The app-data directory itself is owner-only, not just the two files
    inside it — else another local user can stat the dir and read file
    existence/size/mtime metadata. (indie-review M-crypto2)"""
    from PySide6.QtCore import QStandardPaths

    from finbreak import paths as paths_mod

    target = tmp_path / "appdata" / "finbreak"
    monkeypatch.setattr(
        QStandardPaths, "writableLocation", staticmethod(lambda _loc: str(target))
    )
    created = paths_mod.data_dir()
    assert created == target
    assert created.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(
    not (hasattr(os, "symlink") and hasattr(os, "O_NOFOLLOW")),
    reason="POSIX symlink + O_NOFOLLOW",
)
def test_INV7_sidecar_write_refuses_to_follow_symlink(paths, tmp_path):
    """The sidecar's temp-file write refuses to follow a pre-planted symlink at
    its temp path, rather than truncating/writing through it. (indie-review
    M-crypto3) The temp name is random (FIBR-0544), so it is pinned here to
    the name the symlink sits at: the case an attacker who guessed it makes."""
    vault_path, sidecar_path = paths
    target = tmp_path / "evil-target"
    tmp_link = sidecar_path.with_name(sidecar_path.name + "." + "0" * 16 + ".tmp")
    os.symlink(target, tmp_link)

    vault = Vault(vault_path, sidecar_path)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(crypto.secrets, "token_hex", lambda _n: "0" * 16)
        with pytest.raises(OSError):
            vault._write_sidecar(_params(bytes(SALT_LEN)))
    assert not target.exists(), "the write must not follow the symlink to its target"


# --------------------------------------------------------------------------- #
# INV-8 — no network dependency introduced
# --------------------------------------------------------------------------- #
_BANNED_NETWORK = {"socket", "http", "urllib", "requests", "ftplib"}


def _banned_string_arg(node: ast.Call) -> str | None:
    """The banned top-level module named by a dynamic-import call, if any.

    Catches ``__import__("socket")`` and ``importlib.import_module("urllib.x")``
    with a string-literal first argument — the forms a plain Import/ImportFrom
    walk misses.
    """
    func = node.func
    # __import__("x"), importlib.import_module("x"), or a bare import_module("x")
    # after `from importlib import import_module`.
    is_dunder = isinstance(func, ast.Name) and func.id == "__import__"
    is_attr_module = isinstance(func, ast.Attribute) and func.attr == "import_module"
    is_bare_module = isinstance(func, ast.Name) and func.id == "import_module"
    if not (is_dunder or is_attr_module or is_bare_module) or not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        top = first.value.split(".")[0]
        return top if top in _BANNED_NETWORK else None
    return None


# The ONE file allowed to import `urllib` — the opt-in update check's sole
# networked module (FIBR-0054 INV-12/D12). Keyed on the package-relative POSIX
# path, NOT the basename, so a stray `update_fetch.py` elsewhere is not waved
# through. Every OTHER banned name stays banned here; `urllib` stays banned in
# every other file.
_URLLIB_ALLOWLISTED_REL_PATH = "services/update_fetch.py"


def _allowed(rel_path: str, banned_top: str) -> bool:
    """Whether importing *banned_top* is the single consented exception (INV-12):
    `urllib`, and only in `services/update_fetch.py`."""
    return banned_top == "urllib" and rel_path == _URLLIB_ALLOWLISTED_REL_PATH


def _network_offenders(rel_path: str, source: str) -> list[str]:
    """Banned network imports in one file's *source*, honouring the single
    `urllib`-in-update_fetch allowlist (FIBR-0054 INV-12). *rel_path* is the file's
    path relative to the package root, POSIX-separated. Covers static
    `import`/`from` and the dynamic `__import__`/`import_module(...)` forms."""
    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in _BANNED_NETWORK and not _allowed(rel_path, top):
                    offenders.append(f"{rel_path}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if top in _BANNED_NETWORK and not _allowed(rel_path, top):
                offenders.append(f"{rel_path}: from {node.module}")
        elif isinstance(node, ast.Call):
            banned = _banned_string_arg(node)
            if banned and not _allowed(rel_path, banned):
                offenders.append(f"{rel_path}: dynamic import {banned}")
    return offenders


def test_INV8_no_network_imports_under_src() -> None:
    package_root = Path(finbreak.__file__).parent
    offenders: list[str] = []
    for py in package_root.rglob("*.py"):
        rel_path = py.relative_to(package_root).as_posix()
        offenders += _network_offenders(rel_path, py.read_text(encoding="utf-8"))
    assert not offenders, f"network imports found under src/finbreak/: {offenders}"


def test_INV12_urllib_allowed_only_in_update_fetch() -> None:
    """The amended allowlist waves `urllib` through ONLY at the exact relative
    path `services/update_fetch.py` — not by basename, not elsewhere (INV-12)."""
    # the one allowed case: urllib, in update_fetch.py
    fetch = "services/update_fetch.py"
    assert _network_offenders(fetch, "import urllib.request") == []
    assert _network_offenders(fetch, 'import_module("urllib.request")') == []
    # still banned there: every other network module
    assert _network_offenders("services/update_fetch.py", "import socket")
    # still banned everywhere else: urllib itself (static, from, and dynamic)
    assert _network_offenders("services/other.py", "import urllib.request")
    assert _network_offenders("services/other.py", "from urllib import request")
    assert _network_offenders("services/other.py", 'import_module("socket")')
    # a same-basename file at a DIFFERENT path is NOT waved through
    assert _network_offenders("ui/update_fetch.py", "import urllib.request")


def test_INV8_no_network_package_in_runtime_deps():
    """The static scan can't see a banned package imported dynamically — so also
    assert none is declared as a runtime dependency (FIBR-0004 INV-8)."""
    import tomllib

    pyproject = Path(finbreak.__file__).parent.parent.parent / "pyproject.toml"
    deps = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    # The distribution name at the head of each requirement (before any version
    # specifier / extra / marker).
    names = {
        re.split(r"[<>=!~ \[;]", dep, maxsplit=1)[0].strip().lower() for dep in deps
    }
    intruders = names & _BANNED_NETWORK
    assert not intruders, f"network package in runtime deps: {intruders}"


def test_complete_first_run_over_existing_vault_wipes_key(paths):
    """A first-run attempted over an existing vault (two instances racing) must
    still wipe the derived-key copy, not leave it for GC. (indie-review M-auth2)"""
    import finbreak.services.auth as auth_mod

    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")  # the vault now exists
    svc.lock()

    wiped: list[bytes] = []
    real = auth_mod._wipe

    def spy(buf):
        if buf:
            wiped.append(bytes(buf))  # the contents, before the wipe zeroes them
        real(buf)

    auth_mod._wipe = spy
    try:
        other = AuthService(*paths)
        with pytest.raises(VaultStateError):
            other.complete_first_run(
                bytearray(b"\x01" * KEY_LEN), other.new_params(), "ZAR"
            )
    finally:
        auth_mod._wipe = real
    # Match the key's own bytes, not its length: the DEK wipe on the same path
    # is also KEY_LEN long, so a length match passed with the kek_master wipe
    # deleted (full audit 2026-09-27, row 8).
    assert b"\x01" * KEY_LEN in wiped, (
        "the derived key copy is wiped even when the guard fires"
    )


def test_INV6_unlock_distinct_message_for_malformed_sidecar(qtbot, service, paths):
    """A malformed / below-floor KDF sidecar (KdfPolicyError) gets its own
    message, not the generic 'check your password' — a user with the correct
    password must be able to tell the difference. (indie-review M-auth1)"""
    from finbreak.ui.unlock import UnlockDialog

    _, sidecar_path = paths
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    sidecar_path.write_text("{ not valid json")  # KdfPolicyError on load_params

    widget = UnlockDialog(service)
    qtbot.addWidget(widget)
    widget._password.setText(_PW.decode())
    with qtbot.waitSignal(widget.unlock_failed, timeout=5000):
        widget._unlock_button.click()
    message = widget._error.text()
    assert message != "", "a malformed sidecar shows a diagnostic message"
    assert "password" not in message.lower(), (
        "a malformed sidecar must not be reported as a wrong password"
    )


def _damage_sidecar(sidecar_path: Path, how: str) -> None:
    if how == "json":
        sidecar_path.write_text("{ not valid json")
        return
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    if how == "version":
        payload["sidecar_version"] = 9
    elif how == "memory":
        payload["kdf"]["memory_kib"] = 1
    elif how == "key-name":
        payload["kdff"] = payload.pop("kdf")
    elif how == "salt":
        salt = payload["slots"]["master"]["salt_hex"]
        payload["slots"]["master"]["salt_hex"] = "g" + salt[1:]
    elif how == "cipher-level":
        payload["cipher_compatibility"] = 99
    sidecar_path.write_text(json.dumps(payload))


@pytest.mark.parametrize(
    "how", ["json", "version", "memory", "key-name", "salt", "cipher-level"]
)
def test_FIBR0388_damaged_sidecar_through_the_unlock_screen(qtbot, service, paths, how):
    """The service-level tests never drove the screen, so nothing checked the
    lock-out: a damaged file reported correctly but still charged to the
    throttle would pass them. Each structural damage the audit ran, with the
    CORRECT password, must say so and leave the failure count at zero."""
    from finbreak.ui.unlock import (
        UnlockDialog,
        _pairing_broken,
        _settings_file_damaged,
    )

    _, sidecar_path = paths
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    _damage_sidecar(sidecar_path, how)

    widget = UnlockDialog(service)
    qtbot.addWidget(widget)
    widget._password.setText(_PW.decode())
    with qtbot.waitSignal(widget.unlock_failed, timeout=10000):
        widget._unlock_button.click()

    expected = _pairing_broken() if how == "cipher-level" else _settings_file_damaged()
    assert widget._error.text() == expected
    assert widget._throttle.load().fail_count == 0, "a correct password was charged"


def test_FIBR0388_a_wrong_password_is_charged_to_the_throttle(qtbot, service):
    """The control for the test above: the count it reads does move on a real
    failure, so its zero is not a counter that never changes."""
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()

    widget = UnlockDialog(service)
    qtbot.addWidget(widget)
    widget._password.setText("not the password")
    with qtbot.waitSignal(widget.unlock_failed, timeout=10000):
        widget._unlock_button.click()

    assert widget._throttle.load().fail_count == 1


def test_unlock_wipes_password_on_load_failure(paths):
    """AuthService.unlock zeroes the password bytearray when load_params fails (a
    corrupt sidecar), so a failed unlock leaves no plaintext password in memory
    (FIBR-0064 / security-model INV-3)."""
    vault_path, sidecar_path = paths
    svc = AuthService(vault_path, sidecar_path)
    svc.first_run(bytearray(_PW), "ZAR")
    svc.lock()
    sidecar_path.write_text("not valid json{", encoding="utf-8")  # corrupt the sidecar
    pw = bytearray(_PW)
    with pytest.raises(KdfPolicyError):
        svc.unlock(pw)
    assert pw == bytearray(len(pw)), "the password buffer is zeroed on failure"


def test_INV6_unlock_shows_schema_message_on_newer_vault(qtbot, service, monkeypatch):
    """A vault written by a NEWER build raises SchemaVersionError on unlock; the
    dialog shows its own 'newer version' message (distinct from the wrong-password
    one) and emits unlock_failed. Driven via _on_derived to skip the real Argon2
    worker (FIBR-0064)."""
    from finbreak.errors import SchemaVersionError
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    dialog = UnlockDialog(service)
    qtbot.addWidget(dialog)

    def _raise_newer(_raw):
        raise SchemaVersionError("vault schema version 99 is newer than this build")

    monkeypatch.setattr(service, "complete_unlock", _raise_newer)
    failed: list[int] = []
    dialog.unlock_failed.connect(lambda: failed.append(1))
    dialog._on_derived(bytearray(32))  # simulate the worker delivering a derived key

    assert "newer version" in dialog._error.text().lower()
    assert failed == [1], "unlock_failed emitted, not unlocked"


def test_INV5_first_run_shows_message_on_create_failure(qtbot, service, monkeypatch):
    """If vault creation fails, FirstRunDialog surfaces a 'Could not create the
    vault' message instead of crashing the slot (FIBR-0064). State is seeded
    directly so the real Argon2 worker never spins."""
    from finbreak.ui.first_run import FirstRunDialog

    dialog = FirstRunDialog(service)
    qtbot.addWidget(dialog)
    dialog._pending_params = _params(bytes(SALT_LEN))  # what _on_submit would set
    dialog._pending_currency = "ZAR"

    def _boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(service, "complete_first_run", _boom)
    completed: list[int] = []
    dialog.completed.connect(lambda: completed.append(1))
    dialog._on_derived(bytearray(32))  # worker delivers the key → complete_first_run

    assert "could not create the vault" in dialog._error.text().lower()
    assert completed == [], "completed is not emitted when creation fails"


# --------------------------------------------------------------------------- #
# FIBR-0327 — the embedded schema version is untrusted on the restore path.
# It arrives inside a `.fbk` and is read pre-login. A value below 1 walked
# straight into `_MIGRATIONS[...]`; a non-integer into the `>` comparison.
# --------------------------------------------------------------------------- #
# No TEXT case: the column is `version INTEGER`, so SQLite's affinity coerces
# `"13"` to `13` and a string never reaches the guard. `2.5` does — INTEGER
# affinity only converts when it is lossless — so the non-integer branch is
# still exercised.
@pytest.mark.parametrize("bad", [0, -5, 2.5], ids=["zero", "negative", "float"])
def test_FIBR0327_embedded_schema_version_must_be_a_real_version(paths, bad):
    from finbreak.errors import SchemaVersionError
    from finbreak.migrations import run_migrations

    service = AuthService(*paths)
    service.first_run(bytearray(_PW), "ZAR")
    conn = service.vault.connection
    conn.execute("UPDATE schema_version SET version = ?", (bad,))

    with pytest.raises(SchemaVersionError):
        run_migrations(conn)
    service.lock()


def test_row23_an_empty_schema_version_table_is_a_schema_error(paths):
    """Audit 2026-09-27 row 23: zero rows made `fetchone()` return None, so
    `None[0]` raised TypeError before the guard above could refuse it."""
    from finbreak.errors import SchemaVersionError
    from finbreak.migrations import run_migrations

    service = AuthService(*paths)
    service.first_run(bytearray(_PW), "ZAR")
    conn = service.vault.connection
    conn.execute("DELETE FROM schema_version")

    with pytest.raises(SchemaVersionError):
        run_migrations(conn)
    service.lock()


# --------------------------------------------------------------------------- #
# FIBR-0327 — `cipher_compatibility` comes from the PLAINTEXT sidecar, so it is
# attacker- or corruption-reachable without the vault key. `Vault.open`'s comment
# claimed the caller allowlist-validates it; true of services/backup.py, false of
# auth.py's two sites, which passed it straight through.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("bad", [99, -1, 0], ids=["too-high", "negative", "zero"])
def test_FIBR0327_damaged_cipher_level_is_reported_as_a_pairing_problem(paths, bad):
    """The vault is intact — only one byte of a plaintext JSON file changed. It
    must not be reported as a wrong password, which charges the unlock throttle
    for a correct one and puts the destructive reset in front of a user whose
    data is fine (§ 6 forbids that by name)."""
    import json

    from finbreak.errors import VaultStateError

    service = AuthService(*paths)
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()

    sidecar_path = paths[1]
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    payload["cipher_compatibility"] = bad
    sidecar_path.write_text(json.dumps(payload))

    with pytest.raises(VaultStateError):
        service.unlock(bytearray(_PW))


def test_complete_first_run_closes_the_vault_when_the_sidecar_write_fails(paths):
    """FIBR-0327 — ``create()`` leaves the connection open ("the caller is now
    unlocked") and the sidecar write is a separate later step. A failure there —
    a full disk is the realistic one — used to leave the service reporting
    locked, because ``self._key`` is never assigned, while ``Vault.connection``
    still handed out a live unlocked handle to anything holding the vault.

    Asserted through ``is_open``, which is the question the vault exposes, and
    with the failure injected at the sidecar write so the vault has genuinely
    been created and opened by the time it fires."""
    import finbreak.services.auth as auth_mod

    svc = AuthService(*paths)

    def boom(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch_target = auth_mod.write_sidecar_v2
    auth_mod.write_sidecar_v2 = boom
    try:
        with pytest.raises(OSError):
            svc.complete_first_run(
                bytearray(b"\x02" * KEY_LEN), svc.new_params(), "ZAR"
            )
    finally:
        auth_mod.write_sidecar_v2 = monkeypatch_target

    assert not svc.vault.is_open, (
        "FIBR-0327: a failed first-run must not leave the vault open. The "
        "service reports locked (self._key was never set), so an open "
        "connection here is a live unlocked handle nothing will ever close."
    )


def test_unlock_reports_a_disk_failure_from_the_resumed_migration(
    qtbot, service, monkeypatch
):
    """FIBR-0337 M7 — an OSError out of § 13.3's ladder escaped the Qt slot.

    ``complete_unlock`` runs the resumed migration, which writes: a full or
    read-only disk raises ``OSError``, and ``_on_derived`` had no arm for it.
    FIBR-0019 § 6's crash table requires that state be reported so the user can
    free space and retry, and ``_offer_rollback`` a few lines below catches
    ``OSError`` for the same cause.

    Not a failed attempt, so the throttle must not advance — the same reason the
    ``VaultStateError`` arm beside it does not call ``_show_failure``.
    """
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    dialog = UnlockDialog(service)
    qtbot.addWidget(dialog)

    def _disk_full(_raw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(service, "complete_unlock", _disk_full)
    failed: list[int] = []
    dialog.unlock_failed.connect(lambda: failed.append(1))
    before = dialog._throttle.load().fail_count

    dialog._on_derived(bytearray(32))

    assert "disk" in dialog._error.text().lower(), (
        "a disk failure inside the resumed migration escaped the slot, or was "
        "reported as something the user cannot act on.\n"
        f"  actual:   {dialog._error.text()!r}"
    )
    assert failed == [1], "unlock_failed emitted, not unlocked"
    assert dialog._throttle.load().fail_count == before, (
        "a full disk is not a wrong password, so it must not advance the "
        "shared throttle."
    )


def test_unlock_reports_a_security_settings_file_left_unreadable(
    qtbot, service, monkeypatch
):
    """FIBR-0367 audit row 31 — ``complete_unlock`` raises ``KdfPolicyError``
    when a failed key-envelope migration leaves the sidecar unreadable (the
    ``sidecar_version`` probe re-raises), or when the file changes between the
    params load and the slot read. The recovery route guards it; the password
    route had no arm, so it escaped the Qt slot with the dialog still up.

    Same answer as ``_on_unlock``'s load-time arm: the file is damaged, not the
    password, so the throttle is left alone.
    """
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    dialog = UnlockDialog(service)
    qtbot.addWidget(dialog)

    def _unreadable(_raw):
        raise KdfPolicyError("sidecar unreadable after a failed migration")

    monkeypatch.setattr(service, "complete_unlock", _unreadable)
    failed: list[int] = []
    dialog.unlock_failed.connect(lambda: failed.append(1))
    before = dialog._throttle.load().fail_count

    dialog._on_derived(bytearray(32))

    assert "security-settings file" in dialog._error.text(), (
        "a damaged security-settings file escaped the slot, or was reported as "
        "something else.\n"
        f"  actual:   {dialog._error.text()!r}"
    )
    assert failed == [1], "unlock_failed emitted, not unlocked"
    assert dialog._throttle.load().fail_count == before, (
        "a damaged file is not a wrong password, so it must not advance the "
        "shared throttle."
    )


@pytest.mark.parametrize("route", ["_on_failure", "_on_recovery_failure"])
def test_a_derivation_that_raises_is_not_a_wrong_credential(
    qtbot, service, caplog, route
):
    """FIBR-0367 audit row 32 — Argon2id never fails on a wrong credential: a
    wrong one derives a key that simply does not open the vault. So the worker's
    ``failed`` signal means the derivation itself could not run — out of memory
    for its 46 MiB, or cost parameters argon2 refuses. Both routes charged that
    to the throttle, told the user to check what they typed, and logged
    nothing: a correct password refused forever, with a growing lockout and no
    trace to diagnose it.
    """
    from finbreak.ui.unlock import UnlockDialog

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    dialog = UnlockDialog(service)
    qtbot.addWidget(dialog)
    failed: list[int] = []
    dialog.unlock_failed.connect(lambda: failed.append(1))
    before = dialog._throttle.load().fail_count

    with caplog.at_level("ERROR"):
        getattr(dialog, route)(MemoryError("argon2 could not allocate"))

    assert dialog._throttle.load().fail_count == before, (
        "a derivation that could not run is not a wrong credential, so it must "
        "not advance the shared throttle."
    )
    message = dialog._error.text()
    assert message.strip() and "check your" not in message.lower(), (
        "the user was told to re-check a credential that was never checked.\n"
        f"  actual:   {message!r}"
    )
    assert "password" not in message.lower(), (
        "INV-20: the message is shared by the recovery route, so it may not "
        f"send anyone to a password.\n  actual:   {message!r}"
    )
    assert failed == [1], "unlock_failed emitted, not unlocked"
    assert any(r.exc_info for r in caplog.records), (
        "the derivation error was discarded unlogged; nothing is left to "
        "diagnose it from."
    )


def test_the_latest_schema_version_is_pinned_here_and_a_new_vault_reaches_it(
    service,
) -> None:
    """The one test that names the moving latest (FIBR-0144): a schema bump edits
    this number, and each migration's own suite asserts only its own step."""
    service.first_run(bytearray(_PW), "ZAR")
    stored = service.vault.connection.execute(
        "SELECT version FROM schema_version"
    ).fetchone()[0]

    assert LATEST_SCHEMA_VERSION == 19
    assert sorted(_MIGRATIONS) == list(range(2, LATEST_SCHEMA_VERSION + 1))
    assert stored == LATEST_SCHEMA_VERSION


# --------------------------------------------------------------------------- #
# FIBR-0374 — a dialog deleted just after its derivation reports must not abort #
# --------------------------------------------------------------------------- #
_DELETE_AFTER_REPORT = r"""
import gc, os, sys, threading, time
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)  # never the user's real data directory
app = QApplication([])
from finbreak.services.auth import AuthService
from finbreak.ui import _worker
from finbreak.ui.unlock import UnlockDialog

# Hold the thread open after `done` until something waits for it: the signal is
# emitted from inside run(), so the thread outlives the slot that handles it.
# A slot that drops the worker without waiting leaves it running for sure.
release = threading.Event()
_run = _worker.DeriveWorker.run
def _held_run(self):
    _run(self)
    release.wait(30)
_worker.DeriveWorker.run = _held_run
_wait = _worker.DeriveWorker.wait
def _releasing_wait(self, *args):
    release.set()
    return _wait(self, *args)
_worker.DeriveWorker.wait = _releasing_wait

folder = sys.argv[1]
password = sys.argv[2]
from pathlib import Path
from finbreak import paths
# The suite's window.ini redirect does not reach a child process.
paths.window_settings_path = lambda: Path(folder) / "window.ini"
service = AuthService(Path(folder) / "v.db", Path(folder) / "v.kdf.json")
service.first_run(bytearray(password.encode()), "ZAR")
service.lock()

dialog = UnlockDialog(service)
reported = []
dialog.unlocked.connect(lambda: reported.append(True))
dialog._password.setText(password)
dialog._unlock_button.click()
deadline = time.monotonic() + 30
while not reported and time.monotonic() < deadline:
    app.processEvents()
    time.sleep(0.01)
assert reported, "the unlock never reported"
del dialog  # the last reference: the dialog, and its worker child, go now
gc.collect()
print("SURVIVED")
"""


def test_FIBR0374_deleting_the_dialog_after_unlock_does_not_abort(tmp_path) -> None:
    """DeriveWorker emits `done` from inside run(), so its thread is still alive
    when UnlockDialog._on_derived runs. That slot used to drop the worker at
    once, lifting the INV-2f guard, so a dialog deleted in the gap destroyed a
    running QThread and Qt aborted the process -- two GitHub CI runs on
    2026-09-28 lost a worker that way. Run in a child process: the failure is an
    abort, which would take this test runner down with it."""
    import subprocess
    import sys

    # A home of its own, so a child that writes outside `tmp_path` shows.
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", _DELETE_AFTER_REPORT, str(tmp_path), _PW.decode()],
        capture_output=True,
        text=True,
        timeout=120,
        env={
            **os.environ,
            "HOME": str(home),
            "PYTHONPATH": str(Path(finbreak.__file__).parents[1]),
        },
    )
    assert result.returncode == 0 and "SURVIVED" in result.stdout, (
        f"the process died (rc {result.returncode}) deleting an unlock dialog "
        f"whose worker had reported but not yet finished:\n{result.stderr[-2000:]}"
    )
    # Resolving the real window.ini creates the data folder it would live in.
    assert not list(home.rglob("finbreak")), "the child reached the real settings"


@pytest.mark.parametrize("location", ["", "relative/finbreak"])
def test_row26_no_usable_data_location_is_refused_not_the_working_dir(
    tmp_path, monkeypatch, location
) -> None:
    """Qt returns "" from writableLocation when it cannot determine the location,
    and Path("") is the working directory: data_dir() then chmod'ed whatever
    folder finbreak was started from to 0o700 and put the vault there (full audit
    2026-09-27, row 26). A relative answer resolves against the same folder."""
    from PySide6.QtCore import QStandardPaths

    from finbreak import paths as paths_mod
    from finbreak.errors import FinbreakError

    started_in = tmp_path / "started-here"
    started_in.mkdir(mode=0o755)
    before = started_in.stat().st_mode
    monkeypatch.chdir(started_in)
    monkeypatch.setattr(
        QStandardPaths, "writableLocation", staticmethod(lambda _loc: location)
    )

    with pytest.raises(FinbreakError, match="data folder"):
        paths_mod.vault_path()
    assert started_in.stat().st_mode == before, (
        "the folder finbreak was started from had its permissions changed"
    )
    assert list(started_in.iterdir()) == [], "something was created in it"


def test_FIBR0401_a_failed_connection_setup_closes_the_connection(paths, monkeypatch):
    """If a PRAGMA after ``dbapi2.connect`` raised, the connection was never
    closed. On Windows the stray handle can block a later rename or delete of
    the vault -- the restore's install and "start over" both do one."""
    import finbreak.vault as vault_mod
    from finbreak.vault import Vault

    closed: list[bool] = []
    real_connect = vault_mod.dbapi2.connect

    class _Failing:
        def __init__(self, conn: Any) -> None:
            self._conn = conn

        def execute(self, sql: str, *args: Any) -> Any:
            if "busy_timeout" in sql:
                raise DatabaseError("injected setup failure")
            return self._conn.execute(sql, *args)

        def close(self) -> None:
            closed.append(True)
            self._conn.close()

    monkeypatch.setattr(
        vault_mod.dbapi2, "connect", lambda *a, **k: _Failing(real_connect(*a, **k))
    )
    with pytest.raises(DatabaseError):
        Vault(*paths).open(bytearray(b"\x01" * 32))
    assert closed == [True]


# --------------------------------------------------------------------------- #
# FIBR-0019 INV-14 (FIBR-0401) — no vault depends on the library's default
# cipher level, which a sqlcipher3-wheels bump could move.
# --------------------------------------------------------------------------- #
_INV14_KEY = b"\x07" * 32


def _fresh_vault(paths) -> None:
    from finbreak.vault import Vault

    vault = Vault(*paths)
    vault.create(bytearray(_INV14_KEY), None, "ZAR", 2, write_sidecar=False)  # type: ignore[arg-type]
    vault.close()


def _opens_via_vault(paths) -> bool:
    from finbreak.vault import Vault

    vault = Vault(*paths)
    try:
        vault.open(bytearray(_INV14_KEY), migrate=False)
    except DatabaseError:
        return False
    vault.close()
    return True


def _opens_raw_at_level_4(db_path) -> bool:
    from sqlcipher3 import dbapi2

    conn = dbapi2.connect(str(db_path))
    try:
        conn.execute(f"PRAGMA key = \"x'{_INV14_KEY.hex()}'\"")
        conn.execute("PRAGMA cipher_compatibility = 4")
        conn.execute("PRAGMA cipher_use_hmac = ON")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return True
    except DatabaseError:
        return False
    finally:
        conn.close()


def test_default_cipher_level_puts_back_what_it_found():
    """A test that moves the process-wide default must not pin it to 4 on the way
    out, or a moved library default is hidden from every later test."""
    with default_cipher_level(3):
        with default_cipher_level(4):
            pass
        assert read_cipher_defaults()["kdf_iter"] == "64000", "left at another level"


def test_FIBR0401_no_vault_depends_on_the_library_cipher_default(tmp_path, monkeypatch):
    import finbreak.vault as vault_mod

    before = (tmp_path / "before.db", tmp_path / "before.kdf.json")
    during = (tmp_path / "during.db", tmp_path / "during.kdf.json")
    patched = (tmp_path / "patched.db", tmp_path / "patched.kdf.json")

    _fresh_vault(before)
    with default_cipher_level(3):
        # Leg 1: created at the default, opened after the default moved.
        assert _opens_via_vault(before), "a vault created before the move must open"
        # Leg 2: created while the default is moved.
        _fresh_vault(during)
    assert _opens_via_vault(during), "a vault created during the move must open"

    # Leg 3: the export constant does not decide the level a fresh vault gets.
    monkeypatch.setattr(vault_mod, "SQLCIPHER_COMPAT", 3)
    _fresh_vault(patched)
    assert _opens_raw_at_level_4(patched[0])

    # Leg 4: the live constant is its own literal, not an alias.
    tree = ast.parse(Path(vault_mod.__file__).read_text(encoding="utf-8"))
    literal = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(t, ast.Name) and t.id == "LIVE_VAULT_CIPHER_COMPAT"
            for t in node.targets
        )
        and isinstance(node.value, ast.Constant)
    ]
    assert literal == [4], "LIVE_VAULT_CIPHER_COMPAT must be defined by the literal 4"


def test_FIBR0402_a_failed_settings_read_still_arms_the_idle_lock(
    qapp, paths, monkeypatch
):
    """If reading the auto-lock setting raised while arming, the service held
    the key and the open vault with no idle timer at all. A bad or unreadable
    setting must never weaken the lock (FIBR-0055 INV-1), so it falls back to
    the default timeout."""
    from finbreak.services.auth import DEFAULT_AUTO_LOCK_MINUTES

    service = AuthService(*paths)
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()

    def unreadable(_self):
        raise DatabaseError("settings table unreadable")

    monkeypatch.setattr(AuthService, "auto_lock_minutes", unreadable)
    assert service.unlock(bytearray(_PW)) is True
    timer = service._timer
    assert timer is not None and timer.isActive(), "the key is held with no idle lock"
    assert timer.interval() == DEFAULT_AUTO_LOCK_MINUTES * 60 * 1000
    service.lock()


@pytest.mark.parametrize("method", ["lock", "on_about_to_quit"])
def test_FIBR0402_a_raising_close_still_wipes_the_key(paths, monkeypatch, method):
    """``vault.close()`` ran before the wipe, so a close that raised left the
    key neither wiped nor cleared (security-model INV-3)."""
    from finbreak.vault import Vault

    service = AuthService(*paths)
    service.first_run(bytearray(_PW), "ZAR")
    key = service._key
    assert key is not None

    real_close = Vault.close

    def failing_close(self):
        real_close(self)
        raise DatabaseError("close failed")

    monkeypatch.setattr(Vault, "close", failing_close)
    with pytest.raises(DatabaseError):
        getattr(service, method)()
    assert bytes(key) == bytes(len(key)), "the key survived a failing close"
    assert service._key is None


# --- FIBR-0496: key handling and parameter checks ------------------------------


def _zeroed(buf: bytearray) -> bool:
    return bytes(buf) == bytes(len(buf))


def _derive(service: AuthService) -> bytearray:
    """The master KEK, derived as the unlock dialog's worker derives it."""
    from finbreak.services.auth import derive_raw

    return derive_raw(bytearray(_PW), service.load_params())


def test_FIBR0496_derived_key_reaches_the_main_thread_as_the_buffer_it_wipes(
    qtbot, monkeypatch
):
    """INV-3: the derived key crosses from the worker thread as the buffer
    Argon2id was copied into, not as a ``bytes`` copy nothing can zero. The
    object the main thread receives is the one ``derive_key`` returned."""
    import finbreak.services.auth as auth_mod
    from finbreak.ui._worker import DeriveWorker

    made: list[bytearray] = []

    def capture(password, salt, params):
        made.append(derive_key(password, salt, params))
        return made[-1]

    monkeypatch.setattr(auth_mod, "derive_key", capture)
    worker = DeriveWorker(bytearray(_PW), _params(b"\x07" * SALT_LEN))
    with qtbot.waitSignal(worker.done, timeout=30000) as blocker:
        worker.start()
    worker.wait()
    assert blocker.args is not None
    (received,) = blocker.args
    assert received is made[0], "the key crossed the thread as a copy"


def test_FIBR0496_unlock_takes_and_wipes_the_buffer_it_is_handed(service, paths):
    """``complete_unlock`` owns the derived buffer it is given: once the slot
    has unwrapped, the KEK it was handed is zeroed, not left to the caller."""
    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    kek = _derive(service)
    assert service.complete_unlock(kek) is True
    assert _zeroed(kek), "the KEK handed to complete_unlock survived the unlock"


def test_FIBR0496_unlocking_again_wipes_the_key_and_closes_the_connection(service):
    """A second unlock while already unlocked must not leave the first
    session's data key unwiped (INV-3) or its connection open."""
    service.first_run(bytearray(_PW), "ZAR")
    first_key = service._key
    first_conn = service.vault.connection
    assert first_key is not None and not _zeroed(first_key)

    assert service.unlock(bytearray(_PW)) is True

    assert _zeroed(first_key), "the replaced data key was not wiped"
    with pytest.raises(Exception, match="closed"):
        first_conn.execute("SELECT 1")
    assert service.vault.connection.execute("SELECT 1").fetchone() == (1,)


def test_FIBR0496_verify_password_wipes_it_when_the_params_do_not_load(
    service, monkeypatch
):
    """``unlock`` wipes the password when the KDF record will not load;
    ``verify_password`` must too, or the password outlives the refusal."""
    service.first_run(bytearray(_PW), "ZAR")

    def unreadable():
        raise KdfPolicyError("damaged")

    monkeypatch.setattr(service, "load_params", unreadable)
    password = bytearray(_PW)
    with pytest.raises(KdfPolicyError):
        service.verify_password(password)
    assert _zeroed(password), "the password survived a refused params load"


def test_FIBR0496_unsupported_cipher_level_is_refused_before_the_resume_step(
    service, paths, monkeypatch
):
    """A migration-pending sidecar whose recorded cipher level is not one this
    build accepts is refused as a damaged record BEFORE the resume ladder runs,
    so an edited level cannot steer what the ladder decides or writes."""
    import dataclasses

    from finbreak.crypto import read_sidecar_v2, write_sidecar_v2
    from finbreak.services import vault_migration

    service.first_run(bytearray(_PW), "ZAR")
    service.lock()
    sidecar_path = paths[1]
    sidecar = read_sidecar_v2(sidecar_path)
    write_sidecar_v2(
        sidecar_path,
        dataclasses.replace(sidecar, migration_pending=True, cipher_compatibility=99),
    )
    resumed: list[object] = []
    monkeypatch.setattr(vault_migration, "resume", lambda *args: resumed.append(args))

    with pytest.raises(VaultStateError, match="cipher-compatibility"):
        service.unlock(bytearray(_PW))
    assert resumed == [], "the resume ladder ran on an unvalidated cipher level"


def test_FIBR0546_first_run_wipes_the_key_when_making_the_recovery_code_fails(
    paths, monkeypatch
):
    """``complete_first_run`` takes the derived key over and wipes it on every
    exit (INV-3), including a failure while it makes the data key or the
    recovery code, before any vault work starts."""
    import finbreak.services.auth as auth_mod

    def broken_code() -> str:
        raise RuntimeError("no randomness")

    monkeypatch.setattr(auth_mod, "generate_code", broken_code)
    svc = AuthService(*paths)
    params = svc.new_params()
    raw = bytearray(b"\x5a" * KEY_LEN)
    with pytest.raises(RuntimeError):
        svc.complete_first_run(raw, params, "ZAR")
    assert _zeroed(raw), "the key handed to complete_first_run survived the failure"


def test_FIBR0546_a_derived_key_nobody_received_is_wiped_with_its_worker(
    qtbot, monkeypatch
):
    """A finished derivation whose result is still queued when its dialog is
    destroyed never reaches a slot that could wipe it. The worker wipes it
    as it is destroyed instead (INV-3)."""
    import shiboken6
    from PySide6.QtCore import QObject, Slot

    import finbreak.ui._worker as worker_mod
    from finbreak.ui._worker import DeriveWorker

    class Receiver(QObject):  # stands in for the dialog whose slot takes the key
        @Slot(object)
        def take(self, raw: bytearray) -> None:
            raise AssertionError("the key reached a slot; the test needs it queued")

    made: list[bytearray] = []

    def fake_derive(password, params):
        made.append(bytearray(b"\xa5" * KEY_LEN))
        return made[-1]

    monkeypatch.setattr(worker_mod, "derive_raw", fake_derive)
    owner = QObject()
    receiver = Receiver(owner)
    worker = DeriveWorker(bytearray(_PW), _params(b"\x07" * SALT_LEN), owner)
    worker.done.connect(receiver.take)
    worker.start()
    assert worker.wait(30000), "precondition: the derivation finished"
    assert made and not _zeroed(made[0]), "precondition: a key was made"
    # No event loop has run, so `done` is still queued for the receiver;
    # deleting the owner deletes both, and the event with them.
    shiboken6.delete(owner)
    assert _zeroed(made[0]), "an undelivered derived key survived its worker"


def test_FIBR0546_a_received_key_is_not_wiped_when_its_worker_goes(qtbot, monkeypatch):
    """The slot that settles the worker owns the key from then on: a v1
    unlock keeps it as the session key, so the worker's own wipe must not
    reach a key that was delivered."""
    import shiboken6
    from PySide6.QtCore import QObject

    import finbreak.ui._worker as worker_mod
    from finbreak.ui._worker import DeriveWorker, settle

    monkeypatch.setattr(
        worker_mod, "derive_raw", lambda password, params: bytearray(b"\xa5" * KEY_LEN)
    )
    owner = QObject()
    worker = DeriveWorker(bytearray(_PW), _params(b"\x07" * SALT_LEN), owner)
    with qtbot.waitSignal(worker.done, timeout=30000) as blocker:
        worker.start()
    settle(worker)
    assert blocker.args is not None
    (received,) = blocker.args
    shiboken6.delete(owner)
    assert not _zeroed(received), "the worker wiped a key its receiver had taken"


def test_FIBR0552_manual_entry_shows_its_error_as_plain_text(qtbot, service):
    """An error can quote text the user or a statement supplied, so the dialog's
    error line must never render it as formatting."""
    from PySide6.QtCore import Qt

    from finbreak.ui.manual_entry import ManualEntryDialog

    service.first_run(bytearray(_PW), "ZAR")
    dialog = ManualEntryDialog(service)
    qtbot.addWidget(dialog)

    assert dialog._error.textFormat() == Qt.TextFormat.PlainText


def test_FIBR0591_the_activity_filter_takes_an_object_of_the_wrong_type(qtbot, service):
    """With Qt accessibility active, PySide can hand the filter a stale object that
    is not a QObject. Passing it on raised, and the main screen was not built."""
    from PySide6.QtCore import QEvent

    from finbreak.ui.main_window import MainWindow

    window = MainWindow(service)
    qtbot.addWidget(window)
    not_a_qobject: Any = QEvent(QEvent.Type.None_)
    assert window.eventFilter(not_a_qobject, QEvent(QEvent.Type.KeyPress)) is False


def test_FIBR0553_opening_over_an_open_vault_closes_the_old_connection(paths):
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    params = _params(salt)
    key = derive_key(bytearray(_PW), salt, params)
    vault = Vault(vault_path, sidecar_path)
    vault.create(bytearray(key), params, "ZAR", 2)
    first = vault.connection

    vault.open(bytearray(key))

    with pytest.raises(Exception, match="closed"):
        first.execute("SELECT 1")
    assert vault.connection.execute("SELECT 1").fetchone() == (1,)
    vault.close()


def test_FIBR0553_unlock_wipes_the_key_when_the_sidecar_will_not_read(
    service, monkeypatch
):
    import finbreak.services.auth as auth_mod

    def unreadable(_path):
        raise KdfPolicyError("damaged")

    monkeypatch.setattr(auth_mod, "sidecar_version", unreadable)
    kek = bytearray(b"\x01" * KEY_LEN)
    with pytest.raises(KdfPolicyError):
        service.complete_unlock(kek)
    assert _zeroed(kek), "the derived key survived a refused unlock"


def test_FIBR0553_first_run_wipes_the_very_buffer_it_is_handed(service):
    """A wiped copy would leave the caller's key in memory (INV-3)."""
    kek = bytearray(b"\x01" * KEY_LEN)
    service.complete_first_run(kek, service.new_params(), "ZAR")
    assert _zeroed(kek), "the caller's key buffer was copied, not taken over"


def test_FIBR0553_first_run_wipes_a_key_that_nothing_will_take(qtbot, service):
    from finbreak.ui.first_run import FirstRunDialog

    dialog = FirstRunDialog(service)
    qtbot.addWidget(dialog)
    assert dialog._pending_params is None, "precondition: no submit is pending"
    raw = bytearray(b"\x01" * KEY_LEN)

    dialog._on_derived(raw)

    assert _zeroed(raw), "the key was dropped unwiped"


@pytest.mark.parametrize("route", ["first_run", "unlock", "recovery"])
def test_FIBR0553_a_real_workers_key_is_wiped_by_the_dialog(
    qtbot, monkeypatch, service, route
):
    """INV-3 end to end: the buffer Argon2id filled on the worker thread is the
    one the dialog's slot passes on to be zeroed."""
    import finbreak.services.auth as auth_mod
    from finbreak.ui.first_run import FirstRunDialog
    from finbreak.ui.unlock import UnlockDialog

    if route != "first_run":
        code = service.first_run(bytearray(_PW), "ZAR")
        service.add_recovery_key(code)
        service.lock()
    made: list[bytearray] = []

    def capture(password, salt, params):
        key = derive_key(password, salt, params)
        made.append(key)
        return key

    monkeypatch.setattr(auth_mod, "derive_key", capture)

    dialog: Any
    if route == "first_run":
        dialog = FirstRunDialog(service)
        qtbot.addWidget(dialog)
        dialog._password.setText(_PW.decode())
        dialog._confirm.setText(_PW.decode())
        done = dialog.completed
        submit = dialog._on_submit
    else:
        dialog = UnlockDialog(service)
        qtbot.addWidget(dialog)
        if route == "unlock":
            done = dialog.unlocked
            dialog._password.setText(_PW.decode())
            submit = dialog._on_unlock
        else:
            done = dialog.recovery_unlocked
            dialog._recovery_code.setText(code)
            submit = dialog._on_recovery_unlock
    finished: list[object] = []
    done.connect(lambda *a: finished.append(a))

    submit()

    # The dialog's own signal first: its slot has then run, wipe and all.
    qtbot.waitUntil(lambda: bool(finished), timeout=120000)
    assert made, "precondition: the worker derived a key"
    assert _zeroed(made[0]), "the derived key survived the dialog's slot"
