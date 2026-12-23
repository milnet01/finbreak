"""FIBR-0019 INV-4/INV-12 — the version-2 sidecar. Enforces spec.md.

Headless. Why this exists: the sidecar stops being a flat seven-field object and
starts holding a WRAPPED DEK -- which falsifies FIBR-0004 INV-7's "only the salt
+ non-secret KDF parameters + format version". The honest replacement claim is
*no UNWRAPPED key material*, and INV-4 is what holds the app to it.
"""

from __future__ import annotations

import ast
import errno
import json
import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _recovery_helpers import (
    KDF_FIELDS,
    MASTER_PASSWORD,
    SIDECAR_TOP_LEVEL,
    SLOT_FIELDS,
    code_secret,
    create_vault,
    keep_recovery_key,
    kek_for,
    read_sidecar,
    read_v2_sidecar,
    unwrap_slot,
)

from conftest import posix_only
from finbreak import crypto
from finbreak.errors import KdfPolicyError
from finbreak.keywrap import NONCE_LEN, SLOT_MASTER, SLOT_RECOVERY, WRAPPED_DEK_LEN
from finbreak.models import SIDECAR_VERSION
from finbreak.services.auth import AuthService
from finbreak.services.recovery_code import normalise

pytestmark = pytest.mark.features

# The sidecar's slot map, named once rather than spelled at every subscript.
SLOTS = "slots"


@pytest.fixture
def service(paths: tuple[Path, Path]) -> Iterator[AuthService]:
    svc = AuthService(*paths)
    yield svc
    svc.lock()


def _every_string(node: Any) -> Iterator[str]:
    """Every string anywhere in the parsed sidecar -- keys and values alike."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _every_string(value)
    elif isinstance(node, list):
        for item in node:
            yield from _every_string(item)


# --------------------------------------------------------------------------- #
# INV-4 — the sidecar holds no unwrapped key material, password or code
# --------------------------------------------------------------------------- #
def test_sidecar_holds_no_unwrapped_secret(
    paths: tuple[Path, Path], service: AuthService
) -> None:
    _vault_path, sidecar_path = paths
    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    data = read_v2_sidecar(sidecar_path)

    # The shape, EXACTLY -- for a vault created FRESH. A mid-migration sidecar
    # legally also carries `migration_pending` (written at S3, removed at S6) and
    # any MIGRATED vault carries `cipher_compatibility` permanently (written at
    # S3 and kept). Neither belongs on a freshly created vault, which is why this
    # leg pins the fresh shape rather than asserting a set that would go red on
    # every vault in the field.
    assert set(data) == SIDECAR_TOP_LEVEL, (
        "INV-4: a freshly created v2 sidecar carries exactly three top-level "
        "keys. `migration_pending` / `cipher_compatibility` are migration-only "
        "(§ 4.4) and must not appear on a new vault.\n"
        f"  expected: {sorted(SIDECAR_TOP_LEVEL)}\n"
        f"  actual:   {sorted(data)}"
    )
    assert data["sidecar_version"] == SIDECAR_VERSION, (
        f"INV-4: expected sidecar_version == {SIDECAR_VERSION}\n"
        f"  actual:   {data['sidecar_version']!r}"
    )
    assert set(data["kdf"]) == KDF_FIELDS, (
        "INV-4: the `kdf` group holds the Argon2id cost parameters shared by "
        "every slot -- and nothing else.\n"
        f"  expected: {sorted(KDF_FIELDS)}\n  actual:   {sorted(data['kdf'])}"
    )
    assert set(data["slots"]) <= {SLOT_MASTER, SLOT_RECOVERY}, (
        "INV-4: the 1.0 envelope has two slot names.\n"
        f"  expected: a subset of {sorted({SLOT_MASTER, SLOT_RECOVERY})}\n"
        f"  actual:   {sorted(data['slots'])}"
    )
    for name, record in data["slots"].items():
        assert set(record) == SLOT_FIELDS, (
            f"INV-4: slot {name!r} carries its own salt, nonce and wrapped DEK "
            "-- and nothing else.\n"
            f"  expected: {sorted(SLOT_FIELDS)}\n  actual:   {sorted(record)}"
        )

    # No unwrapped secret anywhere in it, in ANY of the forms it could take.
    # `wrapped_dek_hex` is ciphertext and is meant to be there; what must not
    # appear is the DEK itself, either KEK, the password or the code.
    dek = bytes(unwrap_slot(MASTER_PASSWORD, data, SLOT_MASTER))
    kek_master = bytes(kek_for(MASTER_PASSWORD, data, SLOT_MASTER))
    kek_recovery = bytes(kek_for(code_secret(code), data, SLOT_RECOVERY))
    payload = code_secret(code)

    forbidden = {
        "the DEK (hex)": dek.hex(),
        "KEK-master (hex)": kek_master.hex(),
        "KEK-recovery (hex)": kek_recovery.hex(),
        "the master password": MASTER_PASSWORD.decode(),
        "the master password (hex)": MASTER_PASSWORD.hex(),
        "the recovery code (display form)": code,
        "the recovery code (normalised base32)": normalise(code),
        "the decoded recovery payload (hex)": payload.hex(),
    }
    haystack = sidecar_path.read_text(encoding="utf-8")
    strings = list(_every_string(data))

    for label, needle in forbidden.items():
        assert needle.lower() not in haystack.lower(), (
            f"INV-4: {label} appears in vault.kdf.json. The sidecar is "
            "plaintext (§ 4.4), so anything in it is readable by anyone holding "
            "the file.\n"
            f"  expected: {label} absent from the sidecar\n"
            f"  actual:   found {needle[:16]}... in the file bytes"
        )
        offenders = [s for s in strings if needle.lower() in s.lower()]
        assert not offenders, (
            f"INV-4: {label} appears inside a sidecar value.\n"
            f"  expected: no value contains it\n  actual:   {offenders}"
        )

    # The raw-bytes forms too -- a secret written as bytes rather than hex.
    raw_haystack = sidecar_path.read_bytes()
    for label, needle_bytes in (
        ("the DEK (raw bytes)", dek),
        ("the master password (raw bytes)", MASTER_PASSWORD),
        ("the decoded recovery payload (raw bytes)", payload),
    ):
        assert needle_bytes not in raw_haystack, (
            f"INV-4: {label} appears in the sidecar's bytes.\n"
            f"  expected: absent\n  actual:   present"
        )


# --------------------------------------------------------------------------- #
# INV-12 — declining a recovery key still builds the envelope
# --------------------------------------------------------------------------- #
def test_declining_still_writes_the_envelope(
    paths: tuple[Path, Path], service: AuthService
) -> None:
    _vault_path, sidecar_path = paths

    # Decline is simply never reaching § 4.5 step 9: the code is generated and
    # wrapped either way, but `slots.recovery` never touches disk.
    code = create_vault(service)

    data = read_v2_sidecar(sidecar_path)
    assert data["sidecar_version"] == SIDECAR_VERSION, (
        "INV-12: declining must NOT short-circuit to the v1 format -- that is "
        "the cheap-looking implementation and the one that reintroduces the two "
        "key schedules D2 exists to prevent.\n"
        f"  expected: sidecar_version == {SIDECAR_VERSION}\n"
        f"  actual:   {data['sidecar_version']!r}"
    )
    assert SLOT_MASTER in data["slots"], (
        "INV-12: the envelope is built whether or not a recovery key is kept.\n"
        f"  expected: slots.{SLOT_MASTER} present\n"
        f"  actual:   slots={sorted(data['slots'])}"
    )
    assert SLOT_RECOVERY not in data["slots"], (
        "INV-12: a DECLINED code's slot must never reach disk -- § 4.5 defers "
        "the recovery-slot write to step 9 precisely so Decline writes nothing "
        "rather than writing then deleting.\n"
        f"  expected: slots.{SLOT_RECOVERY} absent\n"
        f"  actual:   slots={sorted(data['slots'])}"
    )

    dek_before = bytes(unwrap_slot(MASTER_PASSWORD, data, SLOT_MASTER))

    # Adding one later is a re-wrap of 32 bytes, never a re-encrypt (D3) -- the
    # property that makes D3 cheap and D2 possible.
    keep_recovery_key(service, code)

    after = read_v2_sidecar(sidecar_path)
    assert SLOT_RECOVERY in after["slots"], (
        "INV-12: adding a recovery key afterwards must write slots.recovery.\n"
        f"  expected: slots.{SLOT_RECOVERY} present\n"
        f"  actual:   slots={sorted(after['slots'])}"
    )
    dek_after = bytes(unwrap_slot(MASTER_PASSWORD, after, SLOT_MASTER))

    # The witness is the unwrapped DEK, NOT a hash or mtime of vault.db: vaults
    # run journal_mode = WAL, so pages sit in vault.db-wal until a checkpoint and
    # the main file's bytes move on open and close with no logical write at all.
    # A file hash would be flaky in one direction and vacuous in the other.
    assert dek_before == dek_after, (
        "INV-12: adding a recovery key changed the DEK, so the database was "
        "re-encrypted rather than the key re-wrapped.\n"
        f"  expected: the DEK is byte-identical across the add\n"
        f"  actual:   before={dek_before.hex()} after={dek_after.hex()}"
    )


# --------------------------------------------------------------------------- #
# INV-24 — a read-modify-write must not drop a field it does not recognise
# --------------------------------------------------------------------------- #
def test_read_modify_write_preserves_unknown_v2_fields(
    paths: tuple[Path, Path], service: AuthService
) -> None:
    """§ 4.1 anticipates FIBR-0020 arriving as a new slot -- a build that has
    not yet learned about a field must not DESTROY it just by touching the
    sidecar for an unrelated reason.

    `VaultSidecar.to_dict()` (crypto.py) re-emits only the fields the frozen
    dataclass names, and every writer round-trips through it, so a field an
    older build has never heard of is silently deleted on the very next
    read-modify-write -- reachable by an ordinary user action, not only by a
    unit round trip. This plants a recognisable, unrelated field at all three
    places a v2 sidecar can carry one (top level, the shared `kdf` group, one
    slot's own record) and drives the write through a REAL service call
    (`AuthService.add_recovery_key`, § 4.7's Keep/Add route) rather than only
    `read_sidecar_v2`/`write_sidecar_v2` directly.
    """
    _vault_path, sidecar_path = paths
    code = create_vault(service)

    pristine = read_v2_sidecar(sidecar_path)
    pristine_kdf = dict(pristine["kdf"])
    pristine_master = dict(pristine[SLOTS][SLOT_MASTER])

    # A field this build does not define, at each of the three places one can
    # sit -- distinct sentinel values so a mix-up between them is visible.
    TOP_LEVEL_FIELD, TOP_LEVEL_VALUE = "future_field", "sentinel-top-2f9c1a"
    KDF_FIELD, KDF_VALUE = "future_kdf_field", "sentinel-kdf-7b3e05"
    SLOT_FIELD, SLOT_VALUE = "future_slot_field", "sentinel-slot-e14d92"

    planted = read_sidecar(sidecar_path)
    planted[TOP_LEVEL_FIELD] = TOP_LEVEL_VALUE
    planted["kdf"][KDF_FIELD] = KDF_VALUE
    planted[SLOTS][SLOT_MASTER][SLOT_FIELD] = SLOT_VALUE
    sidecar_path.write_text(json.dumps(planted), encoding="utf-8")

    # The real read-modify-write: reads the sidecar (tolerating the three
    # unrecognised fields on the way in, per read_sidecar_v2's subset checks),
    # adds the recovery slot, and rewrites the file via VaultSidecar.to_dict().
    keep_recovery_key(service, code)

    after = read_sidecar(sidecar_path)

    assert after.get(TOP_LEVEL_FIELD) == TOP_LEVEL_VALUE, (
        "INV-24: an unrecognised TOP-LEVEL field did not survive a "
        "read-modify-write through AuthService.add_recovery_key. "
        "VaultSidecar.to_dict() re-emits only the fields it names, so a "
        "field a newer build wrote is silently deleted by an older one.\n"
        f"  expected: {TOP_LEVEL_FIELD!r} == {TOP_LEVEL_VALUE!r}\n"
        f"  actual:   {TOP_LEVEL_FIELD!r} = {after.get(TOP_LEVEL_FIELD)!r} "
        f"(top-level keys now: {sorted(after)})"
    )
    assert after.get("kdf", {}).get(KDF_FIELD) == KDF_VALUE, (
        "INV-24: an unrecognised field inside the shared `kdf` group did not "
        "survive a read-modify-write through AuthService.add_recovery_key.\n"
        f"  expected: kdf.{KDF_FIELD!r} == {KDF_VALUE!r}\n"
        f"  actual:   kdf.{KDF_FIELD!r} = {after.get('kdf', {}).get(KDF_FIELD)!r} "
        f"(kdf keys now: {sorted(after.get('kdf', {}))})"
    )
    assert after.get(SLOTS, {}).get(SLOT_MASTER, {}).get(SLOT_FIELD) == SLOT_VALUE, (
        "INV-24: an unrecognised field inside a slot record did not survive a "
        "read-modify-write through AuthService.add_recovery_key.\n"
        f"  expected: slots.{SLOT_MASTER}.{SLOT_FIELD!r} == {SLOT_VALUE!r}\n"
        f"  actual:   slots.{SLOT_MASTER}.{SLOT_FIELD!r} = "
        f"{after.get(SLOTS, {}).get(SLOT_MASTER, {}).get(SLOT_FIELD)!r} "
        f"(slot {SLOT_MASTER!r} keys now: "
        f"{sorted(after.get(SLOTS, {}).get(SLOT_MASTER, {}))})"
    )

    # The master slot's own KNOWN fields must be untouched -- add_recovery_key
    # only ever writes slots.recovery, so any drift here is the round trip
    # rewriting a slot it had no reason to touch, not the defect under test.
    after_master_known = {
        k: v for k, v in after[SLOTS][SLOT_MASTER].items() if k in SLOT_FIELDS
    }
    assert after_master_known == pristine_master, (
        "precondition drift: add_recovery_key must not modify slots.master's "
        "own known fields; it only ever writes slots.recovery.\n"
        f"  expected: {pristine_master}\n  actual:   {after_master_known}"
    )
    after_kdf_known = {k: v for k, v in after["kdf"].items() if k in KDF_FIELDS}
    assert after_kdf_known == pristine_kdf, (
        "precondition drift: add_recovery_key must not change the shared "
        "`kdf` group's own known cost fields.\n"
        f"  expected: {pristine_kdf}\n  actual:   {after_kdf_known}"
    )
    assert SLOT_RECOVERY in after[SLOTS], (
        "precondition: add_recovery_key must actually have written "
        "slots.recovery, or this leg proves nothing about a real "
        "read-modify-write.\n"
        f"  expected: {SLOT_RECOVERY!r} present\n"
        f"  actual:   slots={sorted(after[SLOTS])}"
    )


# --------------------------------------------------------------------------- #
# FP02 finding 9 — a slot's field LENGTHS are part of the format
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("field", "value", "what"),
    [
        ("nonce_hex", "aabb", "a 2-byte nonce"),
        ("nonce_hex", "00" * 64, "a 64-byte nonce"),
        ("wrapped_dek_hex", "00" * 8, "an 8-byte wrapped DEK"),
        ("wrapped_dek_hex", "00" * 200, "a 200-byte wrapped DEK"),
    ],
    ids=["short-nonce", "long-nonce", "short-wrapped-dek", "long-wrapped-dek"],
)
def test_a_slot_of_the_wrong_length_is_not_a_wrong_password(
    paths: tuple[Path, Path],
    service: AuthService,
    field: str,
    value: str,
    what: str,
) -> None:
    """§ 4.4 fixes both lengths, and the loader has to be the one enforcing it.

    The nonce is 24 hex chars and ``wrapped_dek_hex`` is 48 bytes -- 32 of
    ciphertext plus GCM's 16-byte tag. Neither was checked, so a damaged key
    record reached ``unwrap_dek``, which fails closed as a ``KeyUnwrapError``
    and is reported as a failed attempt: the user is told to check a password
    that is correct, and the § 6 throttle is charged for it. That is finding
    2's confusion arriving by a second route (FIBR-0307 finding 9).

    A length is not an oracle. It sits in the plaintext sidecar and is
    readable without any credential, and this gate runs BEFORE a password is
    derived -- which is why ``unwrap_dek`` keeps one undifferentiated error for
    everything it sees, and this refusal is a format check rather than a
    distinction between two credentials.
    """
    vault_path, sidecar_path = paths
    create_vault(service)
    service.lock()

    pristine = read_v2_sidecar(sidecar_path)[SLOTS][SLOT_MASTER]
    assert len(bytes.fromhex(pristine["nonce_hex"])) == NONCE_LEN, (
        "precondition: a freshly written slot must carry the length § 4.4 "
        "states, or the values this leg calls malformed are not.\n"
        f"  expected: {NONCE_LEN}\n"
        f"  actual:   {len(bytes.fromhex(pristine['nonce_hex']))}"
    )
    assert len(bytes.fromhex(pristine["wrapped_dek_hex"])) == WRAPPED_DEK_LEN, (
        "precondition: § 4.4 fixes the wrapped DEK at 32 bytes of ciphertext "
        "plus GCM's 16-byte tag.\n"
        f"  expected: {WRAPPED_DEK_LEN}\n"
        f"  actual:   {len(bytes.fromhex(pristine['wrapped_dek_hex']))}"
    )

    damaged = read_v2_sidecar(sidecar_path)
    damaged[SLOTS][SLOT_MASTER][field] = value
    sidecar_path.write_text(json.dumps(damaged), encoding="utf-8")

    try:
        outcome: object = AuthService(vault_path, sidecar_path).unlock(
            bytearray(MASTER_PASSWORD)
        )
    except KdfPolicyError:
        return
    pytest.fail(
        f"the shipped loader accepted {what}, so the damaged key record was "
        "handed to unwrap_dek and came back as an ordinary failed unlock -- "
        "indistinguishable from a wrong password, and charging the throttle "
        "for a vault whose password was right.\n"
        "  expected: KdfPolicyError, which ui/unlock.py renders as the "
        "security-settings file being damaged\n"
        f"  actual:   unlock() returned {outcome!r}"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("wrapped_dek_hex", "00" * 8),
        ("nonce_hex", "00" * 4),
        ("salt_hex", "00" * 4),
    ],
    ids=["wrapped_dek", "nonce", "salt"],
)
def test_a_damaged_recovery_slot_does_not_bar_the_master_route(
    paths: tuple[Path, Path], service: AuthService, field: str, value: str
) -> None:
    """Damage in an OPTIONAL slot must not lock the user out of a working one.

    The gate is per slot, and so is the LOCKOUT it can cause. `master` is the
    one slot every vault has and every other route leans on, so a malformed one
    still refuses the whole record. `recovery` is a credential the user may
    never have used, and refusing the sidecar over it locks them out of their
    own correct password -- to protect them from a route they were not taking
    (FIBR-0310 R5).

    This leg previously asserted the opposite, on the grounds that refusing
    outright was "the existing behaviour rather than a new strictness" because
    `validate_params` already rejected a damaged recovery SALT. That was true
    of the salt and made the widening to the nonce and wrapped DEK look free.
    It was not: it added two more ways for an untouched credential to bar a
    working one. The salt leg here is the pre-existing case, fixed with them.
    """
    vault_path, sidecar_path = paths
    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    damaged = read_v2_sidecar(sidecar_path)
    damaged[SLOTS][SLOT_RECOVERY][field] = value
    sidecar_path.write_text(json.dumps(damaged), encoding="utf-8")

    opened = AuthService(vault_path, sidecar_path)
    assert opened.unlock(bytearray(MASTER_PASSWORD)) is True, (
        f"a damaged recovery {field} barred the master password route. The "
        "password is right, the master slot is intact, and the vault opens -- "
        "the user is locked out by the corruption of a credential they may "
        "never have used.\n"
        "  expected: unlock() is True\n"
        "  actual:   it refused"
    )
    opened.lock()


def test_the_damaged_recovery_slot_survives_a_master_unlock(
    paths: tuple[Path, Path], service: AuthService
) -> None:
    """The malformed record is KEPT on disk, not pruned as it is read.

    ``AuthService`` reads the sidecar, edits it and writes it back, so a loader
    that dropped the bad slot would delete it the next time anything touched
    the file -- turning a file a user might still recover by hand into one
    nobody can. Unlocking is such a touch: § 13.3's resume and the auto-lock
    both rewrite the sidecar off a loaded object (FIBR-0310 R5).
    """
    vault_path, sidecar_path = paths
    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    damaged = read_v2_sidecar(sidecar_path)
    damaged[SLOTS][SLOT_RECOVERY]["nonce_hex"] = "00" * 4
    sidecar_path.write_text(json.dumps(damaged), encoding="utf-8")

    opened = AuthService(vault_path, sidecar_path)
    assert opened.unlock(bytearray(MASTER_PASSWORD)) is True, (
        "precondition: the master route must open, or this leg is asserting "
        "about a file nothing wrote to."
    )
    opened.lock()

    after = read_v2_sidecar(sidecar_path)
    assert SLOT_RECOVERY in after[SLOTS], (
        "the damaged recovery slot was dropped from the sidecar. Pruning it "
        "makes the damage permanent on the first unlock after it happens, and "
        "the user is never told.\n"
        "  expected: the slot still on disk\n"
        f"  actual:   slots = {sorted(after[SLOTS])}"
    )
    assert after[SLOTS][SLOT_RECOVERY]["nonce_hex"] == "00" * 4, (
        "the damaged recovery slot was rewritten. Whatever replaced it, the "
        "bytes the user had are gone.\n"
        "  expected: the damaged record, byte for byte\n"
        f"  actual:   {after[SLOTS][SLOT_RECOVERY]['nonce_hex']!r}"
    )


def _odd_hex(record: dict) -> object:
    record["salt_hex"] = "abc"
    return record


def _not_a_string(record: dict) -> object:
    record["nonce_hex"] = 123
    return record


def _missing_field(record: dict) -> object:
    del record["wrapped_dek_hex"]
    return record


@pytest.mark.parametrize(
    "damage",
    [_odd_hex, _not_a_string, _missing_field, lambda record: "not a slot"],
    ids=["odd-length-hex", "non-string", "missing-field", "not-an-object"],
)
def test_a_structurally_damaged_recovery_slot_does_not_bar_the_master_route(
    paths: tuple[Path, Path], service: AuthService, damage
) -> None:
    """Audit 2026-09-27 row 25: the per-slot tolerance above ran only AFTER the
    whole sidecar parsed, so structural damage to the recovery slot raised
    inside the parse loop and refused the correct master password. It must
    open, and the damaged record must survive the write-back byte for byte."""
    vault_path, sidecar_path = paths
    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    damaged = read_v2_sidecar(sidecar_path)
    damaged[SLOTS][SLOT_RECOVERY] = damage(damaged[SLOTS][SLOT_RECOVERY])
    sidecar_path.write_text(json.dumps(damaged), encoding="utf-8")
    kept = damaged[SLOTS][SLOT_RECOVERY]

    opened = AuthService(vault_path, sidecar_path)
    assert opened.unlock(bytearray(MASTER_PASSWORD)) is True
    opened.lock()
    assert read_v2_sidecar(sidecar_path)[SLOTS][SLOT_RECOVERY] == kept, (
        "the damaged record is written back exactly as it was found"
    )


def test_the_recovery_route_still_refuses_its_own_damaged_slot(
    paths: tuple[Path, Path], service: AuthService
) -> None:
    """Loosening the LOADER must not lose FIBR-0307 finding 9 for this route.

    A user unlocking WITH the recovery code, against a damaged recovery slot,
    still needs the distinct answer: the record is damaged. Handing it to
    ``unwrap_dek`` gives the one undifferentiated failure, which the unlock
    path reports as a wrong code and charges the § 6 throttle for -- telling
    the user their correct code is wrong. The route that uses a slot is what
    validates it now (FIBR-0310 R5).
    """
    vault_path, sidecar_path = paths
    code = create_vault(service)
    keep_recovery_key(service, code)
    service.lock()

    intact = read_v2_sidecar(sidecar_path)
    kek = kek_for(code_secret(code), intact, SLOT_RECOVERY)

    # Control: the same KEK unlocks the intact slot, so the refusal below is
    # the damage and not a KEK that never worked.
    control = AuthService(vault_path, sidecar_path)
    assert control.complete_recovery_unlock(bytearray(kek)) is True, (
        "precondition: the recovery KEK must unlock the intact sidecar, or the "
        "refusal below proves nothing about the damaged slot."
    )
    control.lock()

    damaged = read_v2_sidecar(sidecar_path)
    damaged[SLOTS][SLOT_RECOVERY]["nonce_hex"] = "00" * 4
    sidecar_path.write_text(json.dumps(damaged), encoding="utf-8")

    with pytest.raises(KdfPolicyError):
        AuthService(vault_path, sidecar_path).complete_recovery_unlock(bytearray(kek))


# --------------------------------------------------------------------------- #
# FIBR-0310 P2 — "everything normalises to KdfPolicyError" means everything
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("non-UTF-8 bytes", b"\xff\xfe not utf-8 at all"),
        ("nested past the recursion limit", b"[" * 200_000 + b"]" * 200_000),
    ],
    ids=["not_utf8", "deeply_nested"],
)
@pytest.mark.parametrize(
    "reader",
    ["load_and_validate_params", "read_sidecar_v2"],
)
def test_a_malformed_sidecar_always_raises_kdf_policy_error(
    paths: tuple[Path, Path], label: str, payload: bytes, reader: str
) -> None:
    """Both readers promise one failure type, and three inputs escaped it.

    Measured 2026-08-25: non-UTF-8 bytes raise ``UnicodeDecodeError`` out of
    ``read_text`` -- BEFORE json sees them, so being a ValueError subclass does
    not help -- and 200k nested brackets raise ``RecursionError`` out of
    ``json.loads``, which is not a ValueError at all (FIBR-0310 P2).

    Not a tidiness point. This file is reachable from an IMPORTED ``.fbk``, so
    the bytes need not be the user's own, and the caller that asserts one type
    is what stops the other kind reaching a Qt slot.
    """
    from finbreak import crypto

    _vault_path, sidecar_path = paths
    sidecar_path.write_bytes(payload)

    with pytest.raises(KdfPolicyError):
        getattr(crypto, reader)(sidecar_path)


@posix_only
def test_write_sidecar_json_flushes_the_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0327 — the sidecar is written to a temp file and renamed into place.

    The temp file's CONTENTS are fsynced before the rename, but the rename's own
    directory entry is not durable until the parent is flushed as well. Skip that
    and a crash silently reverts the sidecar -- which is where a new master
    password and a freshly issued recovery key both live, so the user is left
    holding credentials the vault no longer knows about.

    Identifies the directory by (st_dev, st_ino) off the open descriptor, so the
    assertion holds wherever the flush is permitted at all.
    """
    import os
    import stat

    from finbreak.crypto import write_sidecar_json

    sidecar_path = tmp_path / "vault.kdf.json"
    parent_id = (os.stat(tmp_path).st_dev, os.stat(tmp_path).st_ino)

    flushed: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def recording_fsync(fd):  # type: ignore[no-untyped-def]
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            flushed.append((st.st_dev, st.st_ino))
        return real_fsync(fd)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", recording_fsync)
        write_sidecar_json(sidecar_path, {"sidecar_version": 2})

    assert parent_id in flushed, (
        "FIBR-0327: write_sidecar_json must fsync the sidecar's parent directory "
        "after the rename, not only the temp file it renamed.\n"
        f"  expected: {parent_id} among the flushed directories\n"
        f"  actual:   {flushed}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 L16 — the sidecar is read once per read_sidecar_v2
# --------------------------------------------------------------------------- #
def test_read_sidecar_v2_reads_the_file_once(
    paths: tuple[Path, Path], service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``read_sidecar_v2`` parsed the file, then asked ``sidecar_version`` for
    its version -- and that re-read and re-parsed the same path. So every v2
    sidecar was read twice, and three times through ``auth.read_sidecar``.

    Filed INFO because it fails closed: the cost is duplicated work, never a
    wrong answer. The version now comes from the dict already in hand.
    """
    from finbreak import crypto

    _vault_path, sidecar_path = paths
    create_vault(service)
    service.lock()

    reads: list[Path] = []
    real_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == sidecar_path:
            reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    crypto.read_sidecar_v2(sidecar_path)

    assert len(reads) == 1, (
        "the sidecar was read more than once for one parse. The version came "
        "from a second read of the same path rather than from the dict already "
        "parsed.\n"
        "  expected: 1 read\n"
        f"  actual:   {len(reads)}"
    )


def test_read_sidecar_v2_refuses_a_v1_sidecar_by_its_version(
    paths: tuple[Path, Path],
) -> None:
    """The version gate is what makes ``read_sidecar_v2`` refuse a v1 sidecar
    FOR THE RIGHT REASON. Dropping it still refuses -- the flat v1 shape has no
    ``kdf`` group, so the next check fails anyway -- which is why nothing caught
    its removal (measured with mutation_probe while splitting out
    ``_version_of``). Resting the contract on that accident is what this pins.
    """
    from finbreak import crypto

    _vault_path, sidecar_path = paths
    v1 = sidecar_path.parent / "v1.kdf.json"
    v1.write_text(
        json.dumps(
            {
                "format_version": 1,
                "memory_kib": 65536,
                "time_cost": 3,
                "parallelism": 1,
                "key_len": 32,
                "salt_len": 16,
                "salt_hex": "00" * 16,
            }
        )
    )

    with pytest.raises(KdfPolicyError) as excinfo:
        crypto.read_sidecar_v2(v1)

    assert "version-2" in str(excinfo.value), (
        "a v1 sidecar was refused, but not for being v1 -- the message came "
        "from whichever field check happened to fail next.\n"
        f"  actual:   {str(excinfo.value)!r}"
    )


@pytest.mark.parametrize(
    ("label", "reader", "build"),
    [
        (
            "the v1 params guard",
            "load_and_validate_params",
            lambda kdf, _slots: {
                "format_version": 1,
                "memory_kib": float("inf"),
                "time_cost": kdf["time_cost"],
                "parallelism": kdf["parallelism"],
                "key_len": kdf["key_len"],
                "salt_len": kdf["salt_len"],
                "salt_hex": "00" * 16,
            },
        ),
        (
            "the version guard",
            "sidecar_version",
            lambda kdf, slots: {
                "sidecar_version": float("inf"),
                "kdf": kdf,
                SLOTS: slots,
            },
        ),
        (
            "the v2 params guard",
            "read_sidecar_v2",
            lambda kdf, slots: {
                "sidecar_version": SIDECAR_VERSION,
                "kdf": {**kdf, "memory_kib": float("inf")},
                SLOTS: slots,
            },
        ),
    ],
    ids=["v1_params", "version_field", "v2_params"],
)
def test_an_infinite_sidecar_number_raises_kdf_policy_error(
    paths: tuple[Path, Path], label: str, reader: str, build: Any
) -> None:
    """FIBR-0337 M2 -- ``json`` parses ``1e400`` as a float, and ``int(inf)``
    raises ``OverflowError``, which is not a ``ValueError`` subclass.

    The three sidecar guards caught ``(TypeError, ValueError)``, so this one
    number escaped all of them. ``NaN`` does not, which is why this is one hole
    rather than the whole class -- and why a leg built on ``NaN`` would pass
    against the unfixed code.

    Reachable from an IMPORTED ``.fbk``, so the bytes need not be the user's
    own: the escape crashes the pre-login restore instead of reporting a
    damaged file.
    """
    from finbreak import crypto

    _vault_path, sidecar_path = paths
    service = AuthService(*paths)
    create_vault(service)
    service.lock()

    intact = read_v2_sidecar(sidecar_path)
    payload = build(intact["kdf"], intact[SLOTS])
    # allow_nan is json's own spelling for the non-finite literals. This app
    # never writes one; a file a third party hands us is not bound by that.
    sidecar_path.write_text(json.dumps(payload, allow_nan=True), encoding="utf-8")

    with pytest.raises(KdfPolicyError):
        getattr(crypto, reader)(sidecar_path)


@posix_only
def test_a_planted_temp_file_does_not_set_the_sidecars_mode(
    paths: tuple[Path, Path],
) -> None:
    """FIBR-0337 L3 — ``write_sidecar_json`` opened its ``.tmp`` without
    ``O_EXCL``, so a pre-existing one was reused with ITS mode, and
    ``os.replace`` carried that onto the sidecar. ``O_EXCL`` refuses a path
    that exists at all by the time we get there, a planted symlink included.

    The sidecar carries no unwrapped key material, so this is the salt and the
    cost parameters rather than a secret; the mode is still the one coding.md
    § 7 asks for, and a writer that a leftover file can widen is a writer that a
    plant can widen.
    """
    from finbreak.crypto import write_sidecar_json

    _vault_path, sidecar_path = paths
    service = AuthService(*paths)
    create_vault(service)
    service.lock()
    payload = read_v2_sidecar(sidecar_path)

    # The temp name is random (FIBR-0544); pinned here so the plant lands on
    # the very name the writer picks, the case O_EXCL exists for.
    planted = sidecar_path.with_name(sidecar_path.name + "." + "0" * 16 + ".tmp")
    planted.write_text("{}", encoding="utf-8")
    planted.chmod(0o644)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(crypto.secrets, "token_hex", lambda _n: "0" * 16)
        with pytest.raises(FileExistsError):
            write_sidecar_json(sidecar_path, payload)

    mode = stat.S_IMODE(sidecar_path.stat().st_mode)
    assert mode == 0o600, (
        "a planted temp file's mode reached the sidecar, so anything that can "
        "create that path decides the sidecar's permissions.\n"
        f"  expected: 0o600\n  actual:   {oct(mode)}"
    )
    assert read_v2_sidecar(sidecar_path) == payload, "the plant was renamed in"


def _v1_from(kdf: dict[str, Any], **override: object) -> dict[str, Any]:
    return {
        "format_version": 1,
        "memory_kib": kdf["memory_kib"],
        "time_cost": kdf["time_cost"],
        "parallelism": kdf["parallelism"],
        "key_len": kdf["key_len"],
        "salt_len": kdf["salt_len"],
        "salt_hex": "00" * kdf["salt_len"],
        **override,
    }


@pytest.mark.parametrize(
    ("reader", "build"),
    [
        ("load_and_validate_params", lambda kdf, _s: _v1_from(kdf, time_cost=True)),
        (
            "load_and_validate_params",
            lambda kdf, _s: _v1_from(kdf, memory_kib=str(kdf["memory_kib"])),
        ),
        (
            "load_and_validate_params",
            lambda kdf, _s: _v1_from(kdf, key_len=float(kdf["key_len"])),
        ),
        (
            "read_sidecar_v2",
            lambda kdf, s: {
                "sidecar_version": SIDECAR_VERSION,
                "kdf": {**kdf, "memory_kib": str(kdf["memory_kib"])},
                SLOTS: s,
            },
        ),
        (
            "read_sidecar_v2",
            lambda kdf, s: {
                "sidecar_version": SIDECAR_VERSION,
                "kdf": {**kdf, "parallelism": True},
                SLOTS: s,
            },
        ),
        (
            "read_sidecar_v2",
            lambda kdf, s: {
                "sidecar_version": SIDECAR_VERSION,
                "kdf": kdf,
                SLOTS: s,
                "migration_pending": "false",
            },
        ),
        (
            "read_sidecar_v2",
            lambda kdf, s: {
                "sidecar_version": SIDECAR_VERSION,
                "kdf": kdf,
                SLOTS: s,
                "cipher_compatibility": "4",
            },
        ),
    ],
    ids=[
        "v1-bool-int",
        "v1-string-int",
        "v1-float-int",
        "v2-string-int",
        "v2-bool-int",
        "v2-string-flag",
        "v2-string-cipher-level",
    ],
)
def test_FIBR0401_a_sidecar_number_or_flag_of_the_wrong_type_is_refused(
    paths: tuple[Path, Path], reader: str, build: Any
) -> None:
    """``int()`` accepted ``true``, ``"32"`` and ``32.9``, and ``bool()`` read
    the string ``"false"`` as True -- the migration flag then sends an intact
    vault down the resume ladder. The app writes JSON numbers and booleans, so
    anything else is a hand-edited or damaged file, and INV-2's exact-format
    match refuses it."""
    from finbreak import crypto

    _vault_path, sidecar_path = paths
    service = AuthService(*paths)
    create_vault(service)
    service.lock()

    intact = read_v2_sidecar(sidecar_path)
    sidecar_path.write_text(
        json.dumps(build(intact["kdf"], intact[SLOTS])), encoding="utf-8"
    )

    with pytest.raises(KdfPolicyError):
        getattr(crypto, reader)(sidecar_path)


@pytest.mark.parametrize("failing", ["fdopen", "fsync"])
def test_FIBR0499_a_failed_sidecar_write_closes_and_removes_its_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A failure between the open and the rename leaked the descriptor (when
    a call raised before the ``with``) and left a part-written ``.tmp``
    beside the sidecar. The sidecar itself must be untouched either way."""
    from finbreak.crypto import write_sidecar_json

    sidecar_path = tmp_path / "vault.kdf.json"
    sidecar_path.write_text('{"old": true}', encoding="utf-8")
    opened: list[tuple[int, int, int]] = []  # (fd, device, inode)
    real_open = os.open

    def recording_open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        opened.append((fd, os.fstat(fd).st_dev, os.fstat(fd).st_ino))
        return fd

    def fail(*_args: Any) -> None:
        raise OSError(errno.EIO, "injected")

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", recording_open)
        patch.setattr(os, failing, fail)
        with pytest.raises(OSError, match="injected"):
            write_sidecar_json(sidecar_path, {"new": True})

    assert opened, "precondition: the temp file was opened"
    # The number may already be reused, so ask which file it names now.
    fd, device, inode = opened[0]
    try:
        now = os.fstat(fd)
    except OSError as exc:
        assert exc.errno == errno.EBADF, exc
    else:
        assert (now.st_dev, now.st_ino) != (device, inode), (
            "the temp file's descriptor leaked"
        )
    leftovers = sorted(p.name for p in tmp_path.glob("*.tmp"))
    assert leftovers == [], f"a failed write left its temp file behind: {leftovers}"
    assert sidecar_path.read_text(encoding="utf-8") == '{"old": true}'


# --------------------------------------------------------------------------- #
# FIBR-0544 — each sidecar write gets its own temp file
# --------------------------------------------------------------------------- #
def test_FIBR0544_two_writers_at_once_leave_a_readable_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two copies of finbreak writing the sidecar at once (the single-instance
    guard fails open) shared one fixed temp file. The shorter write then landed
    over the longer one's bytes, and the sidecar became the short JSON plus the
    long one's tail: unreadable, and it is the only copy of the wrapped data
    key. Each writer here opens its temp file before either writes, and the
    short one writes after the long one has flushed."""
    from finbreak.crypto import write_sidecar_json

    sidecar_path = tmp_path / "vault.kdf.json"
    sidecar_path.write_text('{"old": true}', encoding="utf-8")
    payloads = {
        "long": {"writer": "long", "padding": "x" * 4096},
        "short": {"writer": "short"},
    }
    both_open = threading.Barrier(2, timeout=10)
    long_flushed = threading.Event()
    real_open, real_fsync = os.open, os.fsync

    def open_together(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        if Path(path).parent == tmp_path:  # a temp file, not fsync_dir's open
            both_open.wait()
            if threading.current_thread().name == "short":
                long_flushed.wait(timeout=10)
        return fd

    def fsync_then_signal(fd: int) -> None:
        real_fsync(fd)
        if threading.current_thread().name == "long":
            long_flushed.set()

    monkeypatch.setattr(os, "open", open_together)
    monkeypatch.setattr(os, "fsync", fsync_then_signal)
    errors: dict[str, BaseException] = {}

    def write(name: str) -> None:
        try:
            write_sidecar_json(sidecar_path, payloads[name])
        except BaseException as exc:  # one writer may lose; the file must not
            errors[name] = exc

    threads = [threading.Thread(target=write, args=(n,), name=n) for n in payloads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(t.is_alive() for t in threads), "a writer hung"
    assert len(errors) < 2, f"neither write landed: {errors}"

    text = sidecar_path.read_text(encoding="utf-8")
    try:
        landed = json.loads(text)
    except ValueError:
        landed = None
    assert landed in payloads.values(), (
        "two writers at once left a sidecar that is neither write.\n"
        f"  expected: one of the two payloads whole\n"
        f"  actual:   {text[:80]!r}... ({len(text)} chars)"
    )
    assert sorted(p.name for p in tmp_path.glob("*.tmp")) == []


def test_FIBR0544_a_write_removes_the_temp_files_a_crash_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a fresh temp name per write, nothing reuses a crash's leftover, so
    the next write must remove it: a leftover can hold a wrap under a password
    the user has since changed."""
    from finbreak.crypto import write_sidecar_json

    sidecar_path = tmp_path / "vault.kdf.json"
    sidecar_path.write_text('{"old": true}', encoding="utf-8")

    def crash(*_args: Any) -> None:
        raise OSError(errno.EIO, "power lost before the rename")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", crash)
        patch.setattr(Path, "unlink", lambda *_a, **_k: None)  # no cleanup ran
        with pytest.raises(OSError, match="power lost"):
            write_sidecar_json(sidecar_path, {"crashed": True})
    assert list(tmp_path.glob("*.tmp")), "precondition: the crash left a temp file"

    write_sidecar_json(sidecar_path, {"new": True})

    leftovers = sorted(p.name for p in tmp_path.glob("*.tmp"))
    assert leftovers == [], f"a crash's temp file outlived the next write: {leftovers}"
    assert json.loads(sidecar_path.read_text(encoding="utf-8")) == {"new": True}


def test_FIBR0544_a_write_removes_an_older_builds_fixed_temp_file(
    tmp_path: Path,
) -> None:
    """Builds up to 1.1.0 wrote through one fixed ``<sidecar>.tmp``, and a crash
    left it there. The random-name sweep must take that name too, or a wrap
    under an old password outlives every later write."""
    from finbreak.crypto import write_sidecar_json

    sidecar_path = tmp_path / "vault.kdf.json"
    sidecar_path.write_text('{"old": true}', encoding="utf-8")
    legacy = sidecar_path.with_name(sidecar_path.name + ".tmp")
    legacy.write_text('{"wrapped under": "an old password"}', encoding="utf-8")

    write_sidecar_json(sidecar_path, {"new": True})

    assert not legacy.exists(), "an older build's temp file outlived the write"


@pytest.mark.parametrize("refusals", [2, 99])
def test_FIBR0595_a_refused_rename_is_tried_again_then_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusals: int
) -> None:
    """On Windows a scanner holding a vault file for a moment made a save fail.
    A short hold is ridden out; one that lasts still raises, changing nothing."""
    new, live = tmp_path / "new", tmp_path / "live"
    new.write_text("new")
    live.write_text("old")
    real_replace, calls = os.replace, []

    def held(src: Path, dst: Path) -> None:
        calls.append(dst)
        if len(calls) <= refusals:
            raise PermissionError(errno.EACCES, "held by another program")
        real_replace(src, dst)

    monkeypatch.setattr(crypto, "_REPLACE_WAITS", (0, 0, 0))
    monkeypatch.setattr(crypto.os, "replace", held)
    if refusals == 2:
        crypto.replace_file(new, live)
        assert (len(calls), live.read_text(), new.exists()) == (3, "new", False)
    else:
        with pytest.raises(PermissionError):
            crypto.replace_file(new, live)
        assert (len(calls), live.read_text(), new.exists()) == (4, "old", True)


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to replace it")
def test_FIBR0595_windows_replaces_a_file_another_handle_lets_go_of(
    tmp_path: Path,
) -> None:
    """The real thing: an open handle makes Windows refuse the rename."""
    new, live = tmp_path / "new", tmp_path / "live"
    new.write_text("new")
    live.write_text("old")
    with live.open() as holder:
        with pytest.raises(PermissionError):
            os.replace(new, live)  # the premise
        release = threading.Timer(0.3, holder.close)
        release.start()
        crypto.replace_file(new, live)
        release.join()
    assert live.read_text() == "new"


def test_FIBR0595_every_replace_goes_through_the_one_that_retries() -> None:
    """A bare ``os.replace`` is the defect coming back at a new call site. The
    AppImage swap is Linux's alone, so it has nothing to retry."""
    root = Path(crypto.__file__).parent
    bare = {
        (path.relative_to(root).as_posix(), function.name)
        for path in root.rglob("*.py")
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "os.replace"
    }
    files = {path for path, _function in bare}
    assert files == {"crypto.py", "services/update_installer.py"}
    assert {name for path, name in bare if path == "crypto.py"} == {"replace_file"}
