"""FIBR-0019 INV-7/INV-8/INV-13 — the v1 → v2 migration. Enforces spec.md.

Headless -- vault-level, no UI (§ 7). Every vault lives under ``tmp_path``.

Why this exists: § 13 rewrites the key schedule of a vault holding a
household's financial history, on the user's machine, at the next unlock. There
is exactly one acceptable failure mode -- the vault still opens.
"""

from __future__ import annotations

import errno
import hashlib
import inspect
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from _recovery_helpers import (
    MASTER_PASSWORD,
    FaultyConnection,
    code_secret,
    create_v1_vault,
    faulty_vault,
    kek_for,
    open_after_restart,
    opens_with,
    read_sidecar,
    read_v2_sidecar,
    row_digests,
    unwrap_slot,
)
from sqlcipher3 import dbapi2
from sqlcipher3.dbapi2 import DatabaseError

from conftest import posix_only
from finbreak import crypto
from finbreak.crypto import read_sidecar_v2, write_sidecar_v2
from finbreak.errors import (
    KdfPolicyError,
    RollbackAvailableError,
    SchemaVersionError,
    VaultStateError,
)
from finbreak.keywrap import SLOT_MASTER, SLOT_RECOVERY
from finbreak.migrations import LATEST_SCHEMA_VERSION
from finbreak.services import auth as auth_module
from finbreak.services import vault_migration
from finbreak.services.auth import AuthService
from finbreak.services.recovery_code import generate_code
from finbreak.services.vault_migration import (
    MIGRATING_SUFFIX,
    STEPS,
    _suffixed,
    migrate_to_v2,
    rollback_copy_paths,
    verify_rollback_copy,
    write_rollback_copy,
)
from finbreak.vault import DamagedDatabaseError, Vault

pytestmark = pytest.mark.features

# SQLCipher's page size for this project's vaults, measured rather than assumed
# (``PRAGMA page_size`` on a freshly created v1 vault, 2026-08-24). Only the
# damaged-copy leg below depends on it, and only to land its byte flip in a
# page that holds rows rather than schema.
_PAGE_SIZE = 4096


class _Abort(RuntimeError):
    """The injected crash. A distinct type so a genuine migration failure is
    never mistaken for the abort this test asked for."""


def _counts_in(text: str, *counts: int) -> list[int]:
    """The row counts that appear in ``text`` as numbers of their own.

    Only the counts are banned: a message may still cite a step or a section
    (``S2``, ``§ 13.3``), so a digit there is not a leak.
    """
    return [n for n in set(counts) if re.search(rf"(?<![\w.]){n}(?![\w.])", text)]


def _seed(conn: Any) -> None:
    """Put rows in the application tables a personal-finance vault carries.

    Synthetic throughout -- no real statement data and no real account number
    (``testing.md`` § 6, security-model INV-6). The row DIGESTS below are taken
    over EVERY table enumerated from ``sqlite_master``, not just these, so a
    migration that drops a table this helper never seeded is still caught.
    """
    conn.execute(
        "INSERT INTO accounts(name, type, created_at) VALUES (?, ?, ?)",
        ("Everyday", "current", "2026-01-01T00:00:00+00:00"),
    )
    account_id = conn.execute("SELECT id FROM accounts ORDER BY id").fetchall()[0][0]
    for day, minor, description in (
        ("2026-01-04", -12_34, "grocery run"),
        ("2026-01-09", 250_00, "salary"),
        ("2026-02-02", -99_99, "annual thing"),
    ):
        conn.execute(
            "INSERT INTO transactions(occurred_on, amount_minor, description, "
            "created_at, account_id) VALUES (?, ?, ?, ?, ?)",
            (day, minor, description, "2026-01-01T00:00:00+00:00", account_id),
        )
    conn.commit()


def _fresh_v1_vault(root: Path, name: str) -> tuple[Path, Path, bytearray, dict]:
    """A seeded v1 vault of its own, plus its key and its pre-migration digests."""
    directory = root / name
    directory.mkdir()
    vault_path = directory / "vault.db"
    sidecar_path = directory / "vault.kdf.json"
    vault, _params, key = create_v1_vault(vault_path, sidecar_path)
    _seed(vault.connection)
    digests = row_digests(vault.connection)
    vault.close()
    return vault_path, sidecar_path, key, digests


# --------------------------------------------------------------------------- #
# INV-7 — migration is atomic: at every instant, one of the two pairs opens
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("completed", STEPS)
def test_every_crash_point_still_opens(tmp_path: Path, completed: str) -> None:
    # Abort after this step. `on_step` fires immediately BEFORE the
    # named step, so raising at STEPS[i + 1] leaves STEPS[i] complete.
    index = STEPS.index(completed)
    next_step = STEPS[index + 1] if index + 1 < len(STEPS) else None
    vault_path, sidecar_path, key, digests = _fresh_v1_vault(
        tmp_path, f"crash-after-{completed}"
    )

    def abort_before(step: str, target: str | None = next_step) -> None:
        if target is not None and step == target:
            raise _Abort(f"injected crash before {step}")

    # A leg whose abort never fires would run the whole migration and pass
    # on a vault that was never interrupted, so a set target must raise.
    if next_step is None:
        migrate_to_v2(vault_path, sidecar_path, bytearray(key))
    else:
        with pytest.raises(_Abort):
            migrate_to_v2(
                vault_path, sidecar_path, bytearray(key), on_step=abort_before
            )

    # A fresh app start: read the sidecar, dispatch on its shape, open.
    try:
        reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    except Exception as exc:
        pytest.fail(
            "INV-7: after a crash immediately following "
            f"{completed}, a fresh app start could not open the vault with "
            "the original password. There must be no instant at which "
            "neither the pre-migration nor the post-migration pair opens.\n"
            "  expected: the vault opens with the original master password\n"
            f"  actual:   {type(exc).__name__}: {exc}\n"
            f"  sidecar on disk: {read_sidecar(sidecar_path)}"
        )

    after = row_digests(reopened.connection)
    reopened.close()
    assert after == digests, (
        f"INV-7: the vault opened after a crash following {completed}, but "
        "its contents moved.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )


# --------------------------------------------------------------------------- #
# INV-8 — migration preserves every row of every table
# --------------------------------------------------------------------------- #
def test_migration_preserves_every_row(tmp_path: Path) -> None:
    vault_path, sidecar_path, key, before = _fresh_v1_vault(tmp_path, "full-run")

    migrate_to_v2(vault_path, sidecar_path, bytearray(key))

    reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(reopened.connection)
    reopened.close()

    assert set(after) == set(before), (
        "INV-8: the migrated vault does not carry the same TABLES.\n"
        f"  expected: {sorted(before)}\n  actual:   {sorted(after)}"
    )
    for table, expected in before.items():
        assert after[table] == expected, (
            f"INV-8: table {table!r} did not survive the migration intact. "
            "A table filter on export_to, or a migration run against a "
            "connection with an uncommitted write transaction, loses rows here.\n"
            f"  expected: (rows, digest) = {expected}\n"
            f"  actual:   {after[table]}"
        )


# --------------------------------------------------------------------------- #
# INV-13 — no byte of the live pair moves until a VERIFIED rollback copy exists
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("broken_step", ["write_rollback_copy", "verify_rollback_copy"])
def test_no_swap_without_a_verified_rollback_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken_step: str
) -> None:
    vault_path, sidecar_path, key, before = _fresh_v1_vault(tmp_path, broken_step)

    def explode(*_args: object, **_kwargs: object) -> None:
        raise _Abort(f"injected failure in {broken_step}")

    monkeypatch.setattr(vault_migration, broken_step, explode)

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key))

    # The copy is verified by OPENING it, and that is the whole of the
    # difference: a truncated or short-written copy that merely EXISTS reads as
    # a rollback route, which is worse than none -- it is the thing the user
    # would be told to fall back on.
    sidecar = read_sidecar(sidecar_path)
    assert "sidecar_version" not in sidecar, (
        f"INV-13: {broken_step} failed, so nothing may have been swapped -- yet "
        "the live sidecar has already been replaced with the v2 shape.\n"
        "  expected: the original v1 sidecar, untouched\n"
        f"  actual:   {sidecar}"
    )

    try:
        reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    except DatabaseError as exc:
        pytest.fail(
            f"INV-13: after {broken_step} failed, the vault no longer opens with "
            "the original password -- so the live pair was touched before a "
            "verified rollback copy existed.\n"
            "  expected: the original password still opens the vault\n"
            f"  actual:   {type(exc).__name__}: {exc}"
        )

    # The witness is per-table row digests, NOT a hash of vault.db: under WAL the
    # main file's bytes move on open and close with no logical write, so a byte
    # comparison is flaky in one direction and vacuous in the other (the reason
    # INV-12 gives, applied here).
    after = row_digests(reopened.connection)
    reopened.close()
    assert after == before, (
        f"INV-13: {broken_step} failed and the vault's contents still moved.\n"
        f"  expected: {before}\n  actual:   {after}"
    )


# --------------------------------------------------------------------------- #
# FP02 finding 3 — S6 is bookkeeping, and it may not lock the user out
# --------------------------------------------------------------------------- #
def test_a_failing_s6_does_not_lock_the_user_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INV-7 past the swap: S5 is done, so the post-migration pair opens.

    § 13.2's S6 clears ``migration_pending`` and removes the ``.pre-v2`` pair —
    bookkeeping over a vault that already opens. § 6 names disk-full at S1–S6
    and hands it to § 13's resume rules, whose contract is INV-7: there is no
    instant at which neither pair opens. So an ENOSPC at S6 leaves the vault
    resumable rather than unopenable, and the unlock it interrupts must still
    succeed — a failure here is raised out of a Qt slot, where the user meets
    it as a crash on a vault that was never damaged.
    """
    vault_path, sidecar_path, key, digests = _fresh_v1_vault(tmp_path, "enospc-at-s6")

    def abort_before_s6(step: str) -> None:
        if step == "S6":
            raise _Abort("injected crash before S6")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s6)

    # Precondition: the migration really is PAST the swap with only its
    # bookkeeping outstanding. Without this the leg could pass against a vault
    # that never migrated at all, where S6 is not the thing being tested.
    stalled = read_sidecar(sidecar_path)
    assert stalled.get("migration_pending") is True, (
        "precondition: S5 must have completed, leaving a migration-pending v2 "
        "sidecar over the swapped database.\n"
        "  expected: migration_pending == True\n"
        f"  actual:   {stalled}"
    )

    def no_space(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(vault_migration, "write_sidecar_v2", no_space)

    try:
        reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    except Exception as exc:
        pytest.fail(
            "INV-7: S6 could not write its sidecar, and the user was locked out "
            "of a vault that had already migrated and opens on demand. S6 is "
            "bookkeeping; a failure in it leaves the state resumable and must "
            "not reach the caller.\n"
            "  expected: the vault opens with the original master password\n"
            f"  actual:   {type(exc).__name__}: {exc}"
        )

    after = row_digests(reopened.connection)
    reopened.close()
    assert after == digests, (
        "INV-7: the vault opened after a failed S6, but its contents moved.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )

    # And nothing pretended S6 ran: the vault stays resumable, so the next
    # unlock finishes the bookkeeping once there is room for it.
    still = read_sidecar(sidecar_path)
    assert still.get("migration_pending") is True, (
        "a failed S6 must leave the sidecar untouched, so the next unlock "
        "re-enters § 13.3 branch 1 and finishes the job.\n"
        "  expected: migration_pending still True\n"
        f"  actual:   {still}"
    )


# --------------------------------------------------------------------------- #
# FP02 finding 4 — security-model INV-3: the minted DEK is wiped
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("convert_fails", [False, True])
def test_the_minted_dek_is_wiped_whatever_happens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, convert_fails: bool
) -> None:
    """``migrate_to_v2`` mints the DEK, so it owns wiping it.

    Nothing downstream can wipe a buffer it was only lent. The failure leg is
    the one that bites: only a ``try``/``finally`` survives S1–S6 raising, and
    a migration that aborts is exactly when key material is left behind.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(
        tmp_path, f"dek-wipe-{convert_fails}"
    )

    real_convert = vault_migration._convert
    handed: list[bytearray] = []
    at_handover: list[bytes] = []

    def spy(
        vault_path_: Path,
        sidecar_path_: Path,
        kek_master: bytearray,
        dek: bytearray,
        params: Any,
        step: Any,
    ) -> None:
        handed.append(dek)
        at_handover.append(bytes(dek))
        if convert_fails:
            raise _Abort("injected failure inside S1..S6")
        real_convert(vault_path_, sidecar_path_, kek_master, dek, params, step)

    monkeypatch.setattr(vault_migration, "_convert", spy)

    if convert_fails:
        with pytest.raises(_Abort):
            migrate_to_v2(vault_path, sidecar_path, bytearray(key))
    else:
        migrate_to_v2(vault_path, sidecar_path, bytearray(key))

    # Preconditions: a DEK really was minted and handed over, and it was real
    # key material at that moment. Without both, the all-zero assertion below
    # would be satisfied by a buffer that never held anything.
    assert len(handed) == 1, (
        "precondition: migrate_to_v2 must mint exactly one DEK and hand it to "
        "_convert.\n"
        f"  expected: 1 handover\n  actual:   {len(handed)}"
    )
    assert at_handover[0] != bytes(len(at_handover[0])), (
        "precondition: the DEK must be real key material when it is handed "
        "over, or wiping it proves nothing.\n"
        "  expected: a non-zero buffer\n"
        f"  actual:   {len(at_handover[0])} zero bytes"
    )

    assert handed[0] == bytearray(len(handed[0])), (
        "security-model INV-3: migrate_to_v2 minted the DEK and left it in the "
        "heap. It owns that buffer and must wipe it in a finally, so an "
        "aborted migration leaves no database key behind.\n"
        f"  expected: {len(handed[0])} zero bytes\n"
        f"  actual:   a buffer still holding key material"
    )


# --------------------------------------------------------------------------- #
# FP02 finding 5 — the unlock path wipes the DEK when the ladder raises
# --------------------------------------------------------------------------- #
def test_a_failed_resume_does_not_leak_the_dek(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_unlock_through_slot`` wipes ``kek`` in its ``finally`` and must wipe
    the DEK it unwrapped on the same terms.

    § 13.3's terminal branch is a ROUTINE outcome, not a crash — it is what the
    ladder does when every route is exhausted — so the leak it causes is on the
    ordinary path, not an exotic one (security-model INV-3).
    """
    vault_path, sidecar_path, key, _digests = _stalled_before_s5(tmp_path, "dek-leak")

    data = read_sidecar(sidecar_path)
    kek = kek_for(MASTER_PASSWORD, data, "master")

    real_unwrap = auth_module.unwrap_dek
    unwrapped: list[bytearray] = []
    at_unwrap: list[bytes] = []

    def spy(*args: Any, **kwargs: Any) -> bytearray:
        dek = real_unwrap(*args, **kwargs)
        unwrapped.append(dek)
        at_unwrap.append(bytes(dek))
        return dek

    def terminal(*_args: object, **_kwargs: object) -> None:
        raise VaultStateError(
            "the vault and its key record disagree: no database this sidecar "
            "names can be opened with the key it holds"
        )

    monkeypatch.setattr(auth_module, "unwrap_dek", spy)
    monkeypatch.setattr(vault_migration, "resume", terminal)

    service = AuthService(vault_path, sidecar_path)
    with pytest.raises(VaultStateError):
        service.complete_unlock(bytearray(kek))

    # Preconditions: the slot really unwrapped, and to real key material — the
    # ladder is entered only after that (§ 13.3 step 0), so a leg where the
    # unwrap never happened would be testing nothing.
    assert len(unwrapped) == 1, (
        "precondition: the master slot must unwrap exactly once before the "
        "ladder is entered.\n"
        f"  expected: 1 unwrap\n  actual:   {len(unwrapped)}"
    )
    assert at_unwrap[0] != bytes(len(at_unwrap[0])), (
        "precondition: the unwrapped DEK must be real key material.\n"
        "  expected: a non-zero buffer\n"
        f"  actual:   {len(at_unwrap[0])} zero bytes"
    )

    assert unwrapped[0] == bytearray(len(unwrapped[0])), (
        "security-model INV-3: resume() raised and the DEK it was handed was "
        "left in the heap. kek is wiped in the same method's finally; the DEK "
        "unwrapped from it must be too, on every route out that does not hand "
        "it to _open_with.\n"
        f"  expected: {len(unwrapped[0])} zero bytes\n"
        f"  actual:   a buffer still holding the database key"
    )


# --------------------------------------------------------------------------- #
# FP02 finding 6 — INV-13 is unconditional, and § 13.3 branch 3 swaps the pair
# --------------------------------------------------------------------------- #
def _stalled_before_s5(root: Path, name: str) -> tuple[Path, Path, bytearray, dict]:
    """A vault stalled between S4 and S5 with the replacement removed.

    That is § 13.3's branch 3: the sidecar is the pending v2 one, the database
    is still the v1 one, no ``vault.db.migrating`` exists for branch 2 to find,
    and KEK-master opens the live database — so the ladder restarts from S1,
    re-entering ``_convert``, which replaces the live sidecar at S4.
    """
    vault_path, sidecar_path, key, digests = _fresh_v1_vault(root, name)

    def abort_before_s5(step: str) -> None:
        if step == "S5":
            raise _Abort("injected crash before S5")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s5)

    migrating = vault_path.with_name(vault_path.name + MIGRATING_SUFFIX)
    migrating.unlink()
    return vault_path, sidecar_path, key, digests


@pytest.mark.parametrize("copy_state", ["absent", "unreadable", "stale_v2", "intact"])
def test_the_ladder_never_restarts_without_a_verified_rollback_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_state: str
) -> None:
    """INV-13 does not carve out the resume path.

    § 13.3 branch 3 says only "restart from S1", and ``_convert``'s S4 replaces
    the live sidecar — a byte of the live pair. So the same gate S0 applies has
    to hold here: a rollback copy that exists, is complete, and opens with the
    key in hand. The ``intact`` leg is the other half of it — the ``.pre-v2``
    pair left by the original S0 is the GENUINE pre-upgrade vault, a v1 database
    beside a v1 sidecar, and re-copying the live pair over it would leave a
    "rollback" that is the same stalled state the user is trying to escape.
    """
    vault_path, sidecar_path, key, digests = _stalled_before_s5(
        tmp_path, f"restart-{copy_state}"
    )
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)

    assert copy_vault.exists() and copy_sidecar.exists(), (
        "precondition: S0 took a rollback copy and S6 never ran, so the pair "
        "is on disk — which is the state § 13.3 says is the only one it "
        "exists in.\n"
        f"  expected: both of {copy_vault.name}, {copy_sidecar.name}\n"
        f"  actual:   {copy_vault.exists()}, {copy_sidecar.exists()}"
    )
    if copy_state == "absent":
        copy_vault.unlink()
        copy_sidecar.unlink()
    elif copy_state == "unreadable":
        copy_sidecar.write_text("not a sidecar", encoding="utf-8")
    elif copy_state == "stale_v2":
        # What an earlier buggy retake left behind: a v1 database beside the
        # MIGRATION-PENDING v2 sidecar. Every check short of reading the shape
        # passes it -- the pair exists, `load_and_validate_params` accepts both
        # shapes, and KEK-master opens the database, because the database half
        # is genuinely the v1 one. So it must be rejected on the sidecar's
        # version and retaken, or the fix repairs new machines only and leaves
        # every machine already carrying one still restoring the stalled state
        # (FIBR-0310 R4).
        shutil.copyfile(sidecar_path, copy_sidecar)

    real_convert = vault_migration._convert
    entered: list[str] = []

    def guard(
        vault_path_: Path,
        sidecar_path_: Path,
        kek_master: bytearray,
        dek: bytearray,
        params: Any,
        step: Any,
    ) -> None:
        entered.append("yes")
        guard_vault, guard_sidecar = rollback_copy_paths(vault_path_, sidecar_path_)
        assert guard_vault.exists() and guard_sidecar.exists(), (
            "INV-13: the ladder re-entered S1 with no rollback copy on disk. "
            "S4 replaces the live sidecar, so this is the live pair being "
            "modified with no safety net — the exact thing INV-13 forbids, and "
            "§ 6 says never to proceed without.\n"
            f"  expected: both of {guard_vault.name}, {guard_sidecar.name}\n"
            f"  actual:   {guard_vault.exists()}, {guard_sidecar.exists()}"
        )
        assert opens_with(guard_vault, guard_sidecar, bytearray(kek_master)), (
            "INV-13: a rollback copy is on disk but does not open with the key "
            "in hand, so it is not a rollback route — which is worse than "
            "none, being the thing the user would be told to fall back on.\n"
            "  expected: the copy opens with KEK-master\n"
            "  actual:   it does not"
        )
        try:
            preserved = read_sidecar(guard_sidecar)
        except Exception as exc:
            pytest.fail(
                "INV-13: the rollback pair's sidecar does not parse, so the "
                "pair is not a vault and cannot be restored. A copy that "
                "exists but cannot be read is exactly the 'worse than none' "
                "case INV-13 is about.\n"
                "  expected: a readable sidecar beside the copy\n"
                f"  actual:   {type(exc).__name__}: {exc}"
            )
        assert "sidecar_version" not in preserved, (
            "D8: a PRE-upgrade pair is v1 on both halves. Where S0's copy "
            "survived, that means not overwriting its v1 sidecar; where the "
            "copy had to be RETAKEN, it means rebuilding one rather than "
            "byte-copying the live pair, whose sidecar S4 has already replaced "
            "with the migration-pending v2 one. Either way a v2 sidecar here "
            "makes the 'rollback' a copy of the stalled state: restoring it "
            "puts KEK-master over a v2 sidecar, the next unlock re-enters "
            "branch 3, and the migration the user asked to undo restarts "
            "(FIBR-0310 R4).\n"
            "  expected: a v1 sidecar beside the copy\n"
            f"  actual:   {preserved}"
        )
        real_convert(vault_path_, sidecar_path_, kek_master, dek, params, step)

    monkeypatch.setattr(vault_migration, "_convert", guard)

    reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(reopened.connection)
    reopened.close()

    assert entered == ["yes"], (
        "precondition: § 13.3 branch 3 must have restarted from S1 — that is "
        "the branch this leg is about.\n"
        f"  expected: ['yes']\n  actual:   {entered}"
    )
    assert after == digests, (
        "the ladder finished, but the vault's contents moved.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )


# --------------------------------------------------------------------------- #
# FP02 finding 8 — verifying the copy means reading it, not reading its schema
# --------------------------------------------------------------------------- #
def test_a_damaged_rollback_copy_does_not_verify(tmp_path: Path) -> None:
    """INV-13's Breaks-when clause, on the artefact rather than on the timing.

    S2 gives the REPLACEMENT ``PRAGMA integrity_check``. The copy the user
    would actually fall back on got a ``sqlite_master`` read — and SQLCipher
    checks each page's HMAC only as that page is read, so damage anywhere past
    the schema is invisible to it.

    **A truncated copy is NOT the shape**, though the finding this test closes
    said it was: measured 2026-08-24, SQLite refuses a file shorter than its
    own header claims, at ``open``, at every truncation from 2% to 50%. The
    shape that gets through is a copy of the RIGHT length whose pages did not
    all survive — a torn write, a bad sector, a half-flushed page cache.
    """
    directory = tmp_path / "damaged-copy"
    directory.mkdir()
    vault_path = directory / "vault.db"
    sidecar_path = directory / "vault.kdf.json"
    vault, _params, key = create_v1_vault(vault_path, sidecar_path)
    _seed(vault.connection)

    # Enough rows that the data lives well past the schema pages — the whole
    # point is a truncation that removes ROWS and leaves the schema readable.
    account_id = vault.connection.execute(
        "SELECT id FROM accounts ORDER BY id"
    ).fetchall()[0][0]
    vault.connection.executemany(
        "INSERT INTO transactions(occurred_on, amount_minor, description, "
        "created_at, account_id) VALUES (?, ?, ?, ?, ?)",
        [
            (
                "2026-03-01",
                -100 - n,
                f"filler row {n}",
                "2026-01-01T00:00:00+00:00",
                account_id,
            )
            for n in range(2000)
        ],
    )
    vault.connection.commit()
    vault.close()

    copy_vault, copy_sidecar = write_rollback_copy(vault_path, sidecar_path)

    pages = copy_vault.stat().st_size // _PAGE_SIZE
    assert pages > 12, (
        "precondition: the seeded vault must span enough pages that page 11 "
        "holds rows rather than schema.\n"
        f"  expected: > 12 pages\n  actual:   {pages}"
    )

    # Flip one byte in a page well past the schema. The copy keeps its length,
    # so SQLite's own short-file refusal never fires, and page 1 still decrypts
    # perfectly -- which is the whole reason a schema read cannot see this.
    damaged = 10 * _PAGE_SIZE + 100
    with copy_vault.open("r+b") as handle:
        handle.seek(damaged)
        byte = handle.read(1)
        handle.seek(damaged)
        handle.write(bytes([byte[0] ^ 0xFF]))

    # Precondition: the damaged copy still passes the check this replaces --
    # it opens, and its schema reads. A leg that is green because SQLCipher
    # refused the file outright would prove nothing about the finding.
    probe = Vault(copy_vault, copy_sidecar)
    probe.open(bytearray(key), in_memory_temp=True)
    try:
        schema_rows = probe.connection.execute(
            "SELECT count(*) FROM sqlite_master"
        ).fetchone()[0]
    finally:
        probe.close()
    assert schema_rows > 0, (
        "precondition: the damaged copy must still open and read its schema, "
        "which is exactly what the old verification did -- and is why that "
        "verification could not see the damage.\n"
        "  expected: sqlite_master readable, > 0 rows\n"
        f"  actual:   {schema_rows}"
    )

    with pytest.raises(VaultStateError):
        verify_rollback_copy(copy_vault, copy_sidecar, bytearray(key))


# --------------------------------------------------------------------------- #
# FP02 finding 7 — D8's rollback offer, which nothing ever made
# --------------------------------------------------------------------------- #
def _every_route_exhausted(root: Path, name: str) -> tuple[Path, Path, bytearray, dict]:
    """§ 13.3's LAST bullet: the password is right and no database will open.

    Built from the stalled-before-S5 state — a v2 migration-pending sidecar
    beside the v1 database, with S0's ``.pre-v2`` pair intact — by making the
    LIVE database unopenable. Neither the DEK (branch 1) nor KEK-master
    (branch 3) answers to it, and there is no ``.migrating`` (branch 2), so the
    ladder runs out of routes with the credential already proven.

    Bytes are written over the live database only. The ``.pre-v2`` pair is
    untouched, which is the whole point: the user's pre-upgrade vault is sitting
    right there, and until finding 7 nothing offered it to them.
    """
    vault_path, sidecar_path, key, digests = _stalled_before_s5(root, name)
    vault_path.write_bytes(b"not a database, not any more" * 512)
    _drop = vault_path.with_name(vault_path.name + "-wal")
    _drop.unlink(missing_ok=True)
    return vault_path, sidecar_path, key, digests


def _credential_for(sidecar_path: Path) -> tuple[bytearray, bytearray]:
    """KEK-master and the DEK it unwraps — § 13.3 step 0, already done."""
    data = read_v2_sidecar(sidecar_path)
    return (
        kek_for(MASTER_PASSWORD, data, SLOT_MASTER),
        unwrap_slot(MASTER_PASSWORD, data, SLOT_MASTER),
    )


@pytest.mark.parametrize("copy_state", ["intact", "absent", "unusable"])
def test_the_terminal_branch_offers_the_pre_upgrade_copy(
    tmp_path: Path, copy_state: str
) -> None:
    """§ 13.3: "the app says a pre-upgrade copy exists and offers to restore it".

    The distinction has to be MADE by the ladder, because the ladder is the only
    frame holding both the key and the paths. A caller cannot tell § 6's broken
    pairing — where nothing is recoverable and the message is all there is —
    from this state, where the user's pre-upgrade vault is on disk and opens.

    ``absent`` and ``unusable`` are what stop the offer being made on a copy
    that is not there or would not open: INV-13 says a copy that merely exists
    is worse than none, and offering one is exactly how that goes wrong.
    """
    vault_path, sidecar_path, _key, _digests = _every_route_exhausted(
        tmp_path, f"terminal-{copy_state}"
    )
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    assert copy_vault.exists() and copy_sidecar.exists(), (
        "precondition: S0 took the copy and S6 never ran, so the pair is on "
        "disk — the only state § 13.3 says it exists in.\n"
        f"  expected: both of {copy_vault.name}, {copy_sidecar.name}\n"
        f"  actual:   {copy_vault.exists()}, {copy_sidecar.exists()}"
    )
    if copy_state == "absent":
        copy_vault.unlink()
        copy_sidecar.unlink()
    elif copy_state == "unusable":
        copy_sidecar.write_text("not a sidecar", encoding="utf-8")

    kek, dek = _credential_for(sidecar_path)
    with pytest.raises(VaultStateError) as raised:
        vault_migration.resume(vault_path, sidecar_path, kek, dek)

    offered = isinstance(raised.value, RollbackAvailableError)
    assert offered == (copy_state == "intact"), (
        "§ 13.3's terminal branch: the offer is made when — and only when — a "
        "pre-upgrade pair is beside the vault AND opens with the key the user "
        "just proved. Not making it leaves the user the bare 'vault and key "
        "record disagree' refusal with their own vault sitting next to it; "
        "making it on a copy that will not open points them at a rollback "
        "route that is not one (INV-13).\n"
        f"  expected: offered == {copy_state == 'intact'} for a {copy_state} copy\n"
        f"  actual:   {type(raised.value).__name__}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0019 INV-15 -- the offer says when the copy was taken (FIBR-0423)
# --------------------------------------------------------------------------- #
_COPY_DB_TIME = 1_700_000_000  # 2023-11-14
_COPY_SIDECAR_TIME = 1_600_000_000  # 2020-09-13 -- deliberately different


def _rollback_offered(
    tmp_path: Path, branch: str, monkeypatch: pytest.MonkeyPatch
) -> RollbackAvailableError:
    """Drive § 13.3's ladder to one of the three branches that make the offer.

    The copy's two halves get different past file times BEFORE the ladder runs,
    so a date read from the database half, the live vault or the clock cannot
    pass for the sidecar half's.
    """
    if branch == "branch 1":
        vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "b1")

        def abort_before_s6(step: str) -> None:
            if step == "S6":
                raise _Abort("injected crash before S6")

        with pytest.raises(_Abort):
            migrate_to_v2(
                vault_path, sidecar_path, bytearray(_key), on_step=abort_before_s6
            )
        monkeypatch.setattr(vault_migration, "reads_end_to_end", lambda *a, **k: False)
    elif branch == "branch 2":
        vault_path, sidecar_path, _key, _digests = _stalled_before_s5_with_filler(
            tmp_path, "b2"
        )
        real_counts = vault_migration._row_counts_or_none

        def live_will_not_answer(
            db_path: Path, key: bytearray, cipher_compat: int | None
        ) -> dict[str, int] | None:
            if db_path == vault_path:
                return None
            return real_counts(db_path, key, cipher_compat)

        monkeypatch.setattr(
            vault_migration, "_row_counts_or_none", live_will_not_answer
        )
    else:
        vault_path, sidecar_path, _key, _digests = _every_route_exhausted(
            tmp_path, "terminal"
        )

    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    os.utime(copy_vault, (_COPY_DB_TIME, _COPY_DB_TIME))
    os.utime(copy_sidecar, (_COPY_SIDECAR_TIME, _COPY_SIDECAR_TIME))

    kek, dek = _credential_for(sidecar_path)
    with pytest.raises(RollbackAvailableError) as raised:
        vault_migration.resume(vault_path, sidecar_path, kek, dek)
    return raised.value


@pytest.mark.parametrize("branch", ["branch 1", "branch 2", "terminal"])
def test_FIBR0423_rollback_offer_carries_when_the_copy_was_taken(
    tmp_path: Path, branch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0019 INV-15: every offer says how old the copy is.

    The copy can sit beside a working vault for weeks (§ 13.3), and restoring
    it drops everything recorded since. The date is the SIDECAR half's file
    time: both writers create that file fresh, and only a JSON read opens it.
    """
    offer = _rollback_offered(tmp_path, branch, monkeypatch)

    expected = datetime.fromtimestamp(_COPY_SIDECAR_TIME, UTC).isoformat()
    taken_at = getattr(offer, "taken_at", "<no taken_at attribute>")
    assert taken_at == expected, (
        f"FIBR-0019 INV-15: the {branch} offer must carry the copy's sidecar "
        "half's file time, or the user is offered a copy of unknown age.\n"
        f"  expected: {expected}\n"
        f"  actual:   {taken_at!r}"
    )


def test_restoring_the_pre_upgrade_copy_gives_back_the_v1_vault(
    tmp_path: Path,
) -> None:
    """The offer has to lead somewhere — restoring is what makes it an offer.

    After it, the pair on disk is the v1 one the user had before the update:
    the sidecar is v1 again, the database opens with their password's Argon2id
    output directly (§ 13.1), and every row is back. The ``.pre-v2`` pair is
    consumed, because it IS the live pair now.
    """
    vault_path, sidecar_path, key, digests = _every_route_exhausted(tmp_path, "restore")
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)

    vault_migration.restore_rollback_copy(vault_path, sidecar_path)

    restored = read_sidecar(sidecar_path)
    assert "sidecar_version" not in restored, (
        "D8: the copy is a PRE-UPGRADE pair, so restoring it must leave a v1 "
        "sidecar. A v2 one here means the migration-pending sidecar survived "
        "and the vault is still in the state the user is escaping.\n"
        "  expected: the flat v1 sidecar\n"
        f"  actual:   {sorted(restored)}"
    )
    assert opens_with(vault_path, sidecar_path, bytearray(key)), (
        "§ 13.1: the v1 database key IS the Argon2id output, so the restored "
        "pair must open with the key the user already had.\n"
        "  expected: it opens\n  actual:   it does not"
    )
    assert not copy_vault.exists() and not copy_sidecar.exists(), (
        "the copy was moved onto the live pair, not duplicated onto it — "
        "leaving a second plaintext-adjacent copy of the vault behind is what "
        "S6 exists to prevent (D8).\n"
        f"  expected: neither of {copy_vault.name}, {copy_sidecar.name}\n"
        f"  actual:   {copy_vault.exists()}, {copy_sidecar.exists()}"
    )

    reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(reopened.connection)
    reopened.close()
    assert after == digests, (
        "the restored vault must hold what it held before the update — that is "
        "the only thing a rollback is for.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )


@posix_only
def test_restore_rollback_copy_fsyncs_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0313 M3 — ``restore_rollback_copy``'s three ``os.replace`` calls (the
    database, an optional WAL sibling, the sidecar) never fsync the directory
    holding the result. ``write_rollback_copy`` already fsyncs each COPY as a
    file when S0 takes it (INV-13's ``fsync_file``), so the source halves are
    already durable by the time this function runs — what is missing is the
    directory ENTRY a rename creates, which POSIX does not guarantee survives a
    crash. This is § 13.3's last-resort route: the user has just been told
    their pre-upgrade vault is restored, and a power loss immediately after can
    still leave the directory listing pointing nowhere durable, on the one path
    that exists to get their data back."""
    vault_path, sidecar_path, _key, _digests = _every_route_exhausted(
        tmp_path, "restore-durability"
    )

    synced_dirs: list[Path] = []
    real_fsync = os.fsync

    def recording_fsync(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            synced_dirs.append(Path(os.readlink(f"/proc/self/fd/{fd}")).resolve())
        return real_fsync(fd)

    monkeypatch.setattr(vault_migration.os, "fsync", recording_fsync)

    vault_migration.restore_rollback_copy(vault_path, sidecar_path)

    assert vault_path.parent.resolve() in synced_dirs, (
        "restore_rollback_copy must fsync the directory holding the restored "
        "pair, so the os.replace calls' directory entries are durable across "
        "a crash right after the restore completes.\n"
        f"  expected: {vault_path.parent.resolve()} among the fsync'd "
        "directories\n"
        f"  actual:   {synced_dirs}"
    )


def test_an_interrupted_restore_leaves_a_resumable_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INV-7's shape, applied to the way back out.

    ``restore_rollback_copy`` replaces two files, and a crash between them is
    the state that decides whether the order was right. Database first leaves
    the v1 database under the still-migration-pending v2 sidecar — § 13.3
    branch 3, where KEK-master opens it and the ladder simply restarts. The
    other order leaves a v1 sidecar over a database no v1 key opens, which
    reads to the user as a wrong password (§ 6).
    """
    vault_path, sidecar_path, key, digests = _every_route_exhausted(
        tmp_path, "interrupted-restore"
    )

    real_replace = os.replace
    calls: list[int] = []

    def fail_on_the_second(src: Any, dst: Any) -> None:
        calls.append(1)
        if len(calls) > 1:
            raise OSError(errno.ENOSPC, "no space left on device")
        real_replace(src, dst)

    with monkeypatch.context() as scoped:
        scoped.setattr(vault_migration.os, "replace", fail_on_the_second)
        with pytest.raises(OSError):
            vault_migration.restore_rollback_copy(vault_path, sidecar_path)

    assert read_sidecar(sidecar_path).get("sidecar_version") is not None, (
        "precondition: the crash landed BEFORE the sidecar was replaced — "
        "otherwise this leg proves nothing about the order.\n"
        "  expected: the migration-pending v2 sidecar still in place\n"
        f"  actual:   {sorted(read_sidecar(sidecar_path))}"
    )

    reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(reopened.connection)
    reopened.close()
    assert after == digests, (
        "a half-finished restore must still leave a pair that opens and holds "
        "what it held — § 13.3 branch 3 is what picks it up.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0310 R8 — an interrupted S6 must not strand the pre-upgrade copy
# --------------------------------------------------------------------------- #
def test_a_failed_s6_unlink_does_not_strand_the_pre_upgrade_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S6's two halves are ordered, and the removal is the one that goes first.

    ``migration_pending`` is the only thing that brings anything back to S6.
    Clearing it and THEN failing to unlink -- the disk-full and held-file class
    § 6 names, which ``_finish_quietly`` absorbs -- leaves the ``.pre-v2`` pair
    on disk with no bookkeeping left to remove it. Nothing ever tries again.

    That artefact is an encrypted copy of the whole vault that still opens
    under the master password of the day it was taken, sitting beside the live
    one and surviving every later password change. So the leg that matters is
    not "does the vault open" but "is the copy gone once there is room".
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "s6-unlink")

    def abort_before_s6(step: str) -> None:
        if step == "S6":
            raise _Abort("injected crash before S6")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s6)

    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    assert copy_vault.exists() and copy_sidecar.exists(), (
        "precondition: S0's copy is on disk and S6 has not removed it -- that "
        "is the state this leg is about.\n"
        f"  expected: both of {copy_vault.name}, {copy_sidecar.name}\n"
        f"  actual:   {copy_vault.exists()}, {copy_sidecar.exists()}"
    )

    real_unlink = Path.unlink
    refuse = {"on": True}

    def no_space(self: Path, *args: Any, **kwargs: Any) -> None:
        if refuse["on"] and self.name.endswith(vault_migration.ROLLBACK_SUFFIX):
            raise OSError(errno.ENOSPC, "No space left on device")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", no_space)

    open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD).close()

    stalled = read_sidecar(sidecar_path)
    assert stalled.get("migration_pending") is True, (
        "S6 could not remove the copy, and cleared the flag anyway. Nothing "
        "re-enters the ladder now, so the pre-upgrade copy stays beside the "
        "vault forever -- openable with the master password of the day it was "
        "taken, whatever the user changes it to later (FIBR-0310 R8).\n"
        "  expected: migration_pending still True\n"
        f"  actual:   {stalled}"
    )

    # And it really does finish once the disk has room, rather than merely
    # deferring: the flag being set is only worth anything if something acts
    # on it.
    refuse["on"] = False
    open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD).close()

    assert not copy_vault.exists() and not copy_sidecar.exists(), (
        "the next unlock re-entered S6 and still left the copy behind.\n"
        "  expected: neither file\n"
        f"  actual:   {copy_vault.exists()}, {copy_sidecar.exists()}"
    )
    finished = read_sidecar(sidecar_path)
    assert finished.get("migration_pending") is not True, (
        "S6 removed the copy but never cleared the flag, so every later unlock "
        "re-enters the resume ladder for nothing.\n"
        "  expected: migration_pending absent or False\n"
        f"  actual:   {finished}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0310 R9 — the copy is ONE file by the time it is restored
# --------------------------------------------------------------------------- #
def test_verifying_the_copy_leaves_it_with_no_wal(tmp_path: Path) -> None:
    """``restore_rollback_copy`` moves the database and its ``-wal`` separately,
    so a crash between them drops the tail -- a rollback quietly missing the
    user's most recent rows. Verification checkpoints the copy so there is only
    one file to move, and this leg is what makes that a guarantee rather than
    a side effect of closing the probe (FIBR-0310 R9).

    The rows in that tail are the assertion that matters. A copy checkpointed
    by DISCARDING its WAL would also leave no ``-wal``, and would be the very
    data loss this is about -- so the leg reads the tail back out of the copy
    afterwards.

    "Absent or empty" rather than absent, because the guarantee is about what
    the WAL still CARRIES. Measured 2026-08-25: the explicit
    ``wal_checkpoint(TRUNCATE)`` leaves a 0-byte ``-wal`` while the probe is
    open, and closing the probe removes the file. The first of those is the one
    that makes the tail safe; the second is SQLite tidying up, and a leg pinned
    to it would go red on a harmless change of that behaviour.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "wal-free")

    # Reopen and write with the connection LEFT OPEN, so the copy is taken with
    # an outstanding WAL -- the case write_rollback_copy carries the WAL for.
    live = Vault(vault_path, sidecar_path)
    live.open(bytearray(key))
    live.connection.execute(
        "INSERT INTO accounts(name, type, created_at) VALUES (?, ?, ?)",
        ("in the tail", "current", "2026-02-01T00:00:00+00:00"),
    )
    live.connection.commit()
    assert _suffixed(vault_path, "-wal").exists(), (
        "precondition: the live vault must have an outstanding WAL, or the "
        "copy this leg is about has no tail to lose."
    )

    copy_vault, copy_sidecar = write_rollback_copy(vault_path, sidecar_path)
    live.close()
    assert _suffixed(copy_vault, "-wal").exists(), (
        "precondition: write_rollback_copy carries the live WAL to the copy, "
        "which is the file the restore would then have to move separately.\n"
        f"  expected: {_suffixed(copy_vault, '-wal').name}\n"
        "  actual:   absent"
    )

    verify_rollback_copy(copy_vault, copy_sidecar, bytearray(key))

    for suffix in ("-wal", "-shm"):
        sibling = _suffixed(copy_vault, suffix)
        size = sibling.stat().st_size if sibling.exists() else 0
        assert size == 0, (
            f"the verified copy's {suffix} still carries data, so restoring it "
            "is two os.replace calls with a tail riding on the second, and a "
            "crash between them drops it.\n"
            f"  expected: {suffix} absent or empty\n"
            f"  actual:   {size} bytes"
        )

    probe = Vault(copy_vault, copy_sidecar)
    probe.open(bytearray(key))
    names = [
        row[0]
        for row in probe.connection.execute("SELECT name FROM accounts").fetchall()
    ]
    probe.close()
    assert "in the tail" in names, (
        "the WAL is gone but its rows went with it -- the copy was truncated "
        "rather than checkpointed, which is the data loss this leg exists to "
        "prevent, arrived at from the other side.\n"
        "  expected: the row committed to the WAL, folded into the copy\n"
        f"  actual:   accounts = {names}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0310 P3 — the rollback copy is owner-only, and cannot be redirected
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(os.name != "posix", reason="file modes are a POSIX question")
def test_the_rollback_copy_is_never_world_readable(tmp_path: Path) -> None:
    """A byte-for-byte copy of the whole vault, at the process umask.

    ``shutil.copyfile`` creates at the umask and the ``chmod`` came AFTER, so
    the copy sat world-readable for as long as the copy took -- which on a real
    vault is the whole exposure, not an instant. ``vault.py`` pre-creates
    ``0o600`` in two places for exactly this reason (FIBR-0310 P3).

    The WAL sibling is checked too, and it is the leg that actually bites.
    P3 described a window -- world-readable for the length of the copy, closed
    by the chmod afterwards -- and that is true of the database and the sidecar.
    The WAL copy had no chmod at ALL, so it was world-readable permanently,
    holding the same rows as the database beside it. Measured 2026-08-25 by
    running this leg against the pre-P3 code.

    The umask is set to the common ``022`` for the test: under a ``077`` umask
    the old code also created ``0o600`` files, and the leg passed on it.
    """
    previous_umask = os.umask(0o022)
    try:
        _check_rollback_copy_modes(tmp_path)
    finally:
        os.umask(previous_umask)


def _check_rollback_copy_modes(tmp_path: Path) -> None:
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "copy-mode")

    live = Vault(vault_path, sidecar_path)
    live.open(bytearray(key))
    live.connection.execute(
        "INSERT INTO accounts(name, type, created_at) VALUES (?, ?, ?)",
        ("wal row", "current", "2026-02-01T00:00:00+00:00"),
    )
    live.connection.commit()
    copy_vault, copy_sidecar = write_rollback_copy(vault_path, sidecar_path)
    live.close()

    copied_wal = _suffixed(copy_vault, "-wal")
    assert copied_wal.exists(), (
        "precondition: the live WAL must have been carried to the copy, or "
        "this leg checks the mode of a file that is not there."
    )
    for path in (copy_vault, copy_sidecar, copied_wal):
        mode = path.stat().st_mode & 0o777
        assert mode == 0o600, (
            f"{path.name} is readable by other accounts on this machine. It is "
            "a copy of the user's whole vault, sitting beside the original.\n"
            "  expected: 0o600\n"
            f"  actual:   {mode:#o}"
        )


@pytest.mark.skipif(os.name != "posix", reason="symlinks are a POSIX question here")
def test_a_symlink_at_the_copy_path_does_not_redirect_the_vault(
    tmp_path: Path,
) -> None:
    """The copy path is unlinked and then written, and a symlink planted in
    between was FOLLOWED -- writing a copy of the vault wherever it pointed.

    ``O_EXCL`` refuses a path that exists at all by the time the open happens,
    which includes a symlink, and ``O_NOFOLLOW`` says so outright. The old
    ``shutil.copyfile`` had neither (FIBR-0310 P3).
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "symlink")
    elsewhere = tmp_path / "elsewhere.bin"
    elsewhere.write_bytes(b"not the vault")

    # The bytes go through a temp file under a random name before one rename
    # puts them in place (FIBR-0499, FIBR-0544). The name is pinned here so
    # the symlink can be planted at it, which an attacker could only guess.
    copy_vault, _copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    copy_tmp = copy_vault.with_name(copy_vault.name + "." + "0" * 16 + ".tmp")
    copy_tmp.symlink_to(elsewhere)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(crypto.secrets, "token_hex", lambda _n: "0" * 16)
        with pytest.raises(OSError) as excinfo:
            write_rollback_copy(vault_path, sidecar_path)

    assert copy_tmp.is_symlink(), (
        "precondition: the symlink must have been planted at the copy path, or "
        "the refusal below is to some other failure."
    )
    assert excinfo.value.errno in (errno.EEXIST, errno.ELOOP), (
        "the copy must refuse BECAUSE the path exists (O_EXCL) or is a link "
        "(O_NOFOLLOW), not fail for an unrelated reason.\n"
        "  expected: EEXIST or ELOOP\n"
        f"  actual:   {excinfo.value!r}"
    )
    assert elsewhere.read_bytes() == b"not the vault", (
        "the vault was copied THROUGH a symlink planted at the rollback path, "
        "so a copy of the user's whole vault was written to a location an "
        "attacker chose.\n"
        "  expected: the target untouched\n"
        f"  actual:   {len(elsewhere.read_bytes())} bytes"
    )


# --------------------------------------------------------------------------- #
# FIBR-0310 P1 — the migration survives its own durability call
# --------------------------------------------------------------------------- #
def test_the_migration_completes_with_a_real_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fsync_file`` must open O_RDWR: Windows refuses fsync on a read-only
    descriptor, which leaves every vault at v1 (FIBR-0310 P1). Linux allows
    either, so the flag itself is what this checks; ``windows-build.yml`` runs
    the platform half.
    """
    vault_path, sidecar_path, key, digests = _fresh_v1_vault(tmp_path, "real-fsync")

    opened: list[int] = []
    real_open = os.open

    def recording_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opened.append(flags)
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", recording_open)
        vault_migration.fsync_file(vault_path)
    access = os.O_RDONLY | os.O_WRONLY | os.O_RDWR  # Windows has no O_ACCMODE
    assert [flags & access for flags in opened] == [os.O_RDWR]

    migrate_to_v2(vault_path, sidecar_path, bytearray(key))

    migrated = read_v2_sidecar(sidecar_path)
    assert migrated.get("sidecar_version") == 2, (
        "the migration did not reach the v2 envelope, so no recovery key can "
        "be offered on this platform.\n"
        "  expected: sidecar_version == 2\n"
        f"  actual:   {migrated.get('sidecar_version')!r}"
    )
    reopened = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(reopened.connection)
    reopened.close()
    assert after == digests, (
        "the vault migrated but its contents moved.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )


def test_FIBR0594_flushing_a_file_changes_no_byte_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows drops a last byte of 0x1A from a file opened as text to read and write,
    and an encrypted database ends in one 1 time in 256. Linux has no such mode,
    so there a stand-in flag says whether binary was asked for."""
    path = tmp_path / "vault.db"
    content = b"x" * 4095 + b"\x1a"
    path.write_bytes(content)
    asked: list[bool] = []
    real_open = os.open
    if not hasattr(os, "O_BINARY"):
        stand_in = 1 << 30

        def open_without_it(p: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            asked.append(bool(flags & stand_in))
            return real_open(p, flags & ~stand_in, *args, **kwargs)

        monkeypatch.setattr(os, "O_BINARY", stand_in, raising=False)
        monkeypatch.setattr(os, "open", open_without_it)

    vault_migration.fsync_file(path)

    assert path.read_bytes() == content
    assert asked in ([], [True]), "the file was opened as text"


def test_a_failing_fsync_abandons_the_migration_and_opens_the_v1_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError out of ``fsync_file`` at S0 does not stop the unlock: nothing was
    swapped, so the v1 vault opens and the failure is left to be reported.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "fsync-eio")

    def refuse(_path: Path) -> None:
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(vault_migration, "fsync_file", refuse)

    service = AuthService(vault_path, sidecar_path)
    assert service.unlock(bytearray(MASTER_PASSWORD)) is True, (
        "precondition: the vault must still OPEN. If it did not, the defect "
        "would have been a visible lockout and someone would have reported it."
    )
    assert service.consume_migration_failure() == "machine"
    service.lock()

    assert "sidecar_version" not in read_sidecar(sidecar_path), (
        "the migration is supposed to have been abandoned here -- that is the "
        "state P1 describes. If it migrated anyway, fsync_file is no longer on the "
        "path this leg is about and the leg is asserting nothing.\n"
        f"  actual:   {read_sidecar(sidecar_path)}"
    )


def test_FIBR0402_an_abandoned_migration_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0019 § 6: a migration that could not secure its rollback copy is
    reported, so the user can free space and retry. It was only logged, so
    every unlock repeated the whole-vault copy with nothing said (FIBR-0402).
    The vault still opens -- nothing was swapped."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "report")

    def refuse(_path: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(vault_migration, "fsync_file", refuse)

    service = AuthService(vault_path, sidecar_path)
    assert service.unlock(bytearray(MASTER_PASSWORD)) is True
    assert service.consume_migration_failure() == "machine"
    assert service.consume_migration_failure() is None, "reported once, not twice"
    assert service.consume_migration_notice() is False
    service.lock()


def test_FIBR0402_a_sidecar_read_failure_after_migrating_still_wipes_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``read_sidecar_v2`` ran before the ``try`` whose ``finally`` wipes the
    v1 key, so a raise there left KEK-master in memory (security-model
    INV-3)."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "wipe")
    handed: list[bytearray] = []
    real_migrate = vault_migration.migrate_to_v2

    def migrate_and_capture(vault: Path, sidecar: Path, key_buf: bytearray, **kw: Any):
        handed.append(key_buf)
        real_migrate(vault, sidecar, key_buf, **kw)

        def unreadable(_path: Path) -> Any:
            raise KdfPolicyError("sidecar unreadable")

        monkeypatch.setattr(auth_module, "read_sidecar_v2", unreadable)

    monkeypatch.setattr(vault_migration, "migrate_to_v2", migrate_and_capture)

    service = AuthService(vault_path, sidecar_path)
    with pytest.raises(KdfPolicyError):
        service.unlock(bytearray(MASTER_PASSWORD))

    assert handed, "precondition: the migration must have been reached"
    assert bytes(handed[0]) == bytes(len(handed[0])), (
        "the v1 key was left in memory after the post-migration sidecar read raised"
    )


# --------------------------------------------------------------------------- #
# FIBR-0310 P6/P7 — the resume ladder's two checks
# --------------------------------------------------------------------------- #
def test_branch_3_does_not_write_to_the_live_vault_before_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_opens`` said "a question, not a use" and ran schema migrations.

    ``Vault.open`` calls ``run_migrations``, which COMMITS. So § 13.3 branch 3
    asked "does KEK-master open this?" by WRITING to the live v1 database --
    before ``_ensure_rollback_copy`` had secured anything. INV-13 says no byte
    of the live pair moves until a verified copy exists (FIBR-0310 P7).
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "no-write")

    def abort_before_s5(step: str) -> None:
        if step == "S5":
            raise _Abort("injected crash before S5")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s5)
    _suffixed(vault_path, MIGRATING_SUFFIX).unlink()

    # The copy S0 took is removed, so branch 3 must retake one -- which is the
    # window P7 is about: the ladder has not secured anything yet.
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    copy_vault.unlink()
    copy_sidecar.unlink()

    ran: list[str] = []
    real_run = vault_migration.Vault

    class Watched(real_run):  # type: ignore[misc, valid-type]
        def open(self, *args: Any, **kwargs: Any) -> None:
            if kwargs.get("migrate", True):
                ran.append(str(self.vault_path))
            super().open(*args, **kwargs)

    monkeypatch.setattr(vault_migration, "Vault", Watched)

    real_ensure = vault_migration._ensure_rollback_copy
    seen_before_copy: list[str] = []
    ensure_calls: list[int] = []

    def watch_ensure(*args: Any, **kwargs: Any) -> None:
        ensure_calls.append(1)
        seen_before_copy.extend(ran)
        real_ensure(*args, **kwargs)

    monkeypatch.setattr(vault_migration, "_ensure_rollback_copy", watch_ensure)

    open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD).close()

    # An empty list also holds when the copy is never taken at all.
    assert len(ensure_calls) == 1, (
        "precondition: the ladder must secure the rollback copy exactly once, "
        "or the ordering check below has nothing to order against.\n"
        f"  expected: 1 call to _ensure_rollback_copy\n"
        f"  actual:   {len(ensure_calls)}"
    )
    assert seen_before_copy == [], (
        "the ladder opened a database WITH migrations before the rollback copy "
        "was secured, so schema writes were committed to the live v1 vault "
        "with no route back. That is a byte of the live pair moving, which "
        "INV-13 forbids until a verified copy exists.\n"
        "  expected: no migrating open before _ensure_rollback_copy\n"
        f"  actual:   {seen_before_copy}"
    )


def test_s6_keeps_the_copy_when_the_vault_does_not_read_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S6 deletes the user's only route back, on the weaker of two checks.

    Branches 1 and 2 proved the DEK OPENS the post-migration database, and
    this module measured on 2026-08-24 how little that proves: SQLCipher HMACs
    every page independently, so damage in the middle leaves page 1 perfectly
    decryptable -- it opens, its schema reads, and every row is unreachable
    (FIBR-0310 P6).

    A vault that opens but does not read keeps BOTH the copy and the pending
    flag. Keeping them is what makes the offer worth making; MAKING it is
    FIBR-0313 C1's half, and this leg asserts both together — the ladder
    refuses, and the two things the refusal points at are still on disk.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "s6-unreadable")

    def abort_before_s6(step: str) -> None:
        if step == "S6":
            raise _Abort("injected crash before S6")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s6)

    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    assert copy_vault.exists(), "precondition: S0's copy is on disk, S6 has not run."

    # The vault opens and does not read. Interposed rather than byte-flipped so
    # the leg is about the DECISION -- open-is-enough versus reads-end-to-end --
    # rather than about how a particular page happens to fail.
    monkeypatch.setattr(vault_migration, "reads_end_to_end", lambda *a, **k: False)

    # The unlock no longer succeeds: keeping the copy is not the same as
    # OFFERING it, and branch 1 matches at every later unlock, so returning
    # quietly left the offer permanently unreachable (FIBR-0313 C1). What this
    # leg asserts below is unchanged -- both survive the refusal.
    with pytest.raises(RollbackAvailableError):
        open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)

    assert copy_vault.exists() and copy_sidecar.exists(), (
        "S6 deleted the pre-upgrade copy for a vault that opens but does not "
        "read. That copy is the user's only route back, and it was burned on "
        "the strength of page 1 decrypting.\n"
        f"  expected: both of {copy_vault.name}, {copy_sidecar.name}\n"
        f"  actual:   {copy_vault.exists()}, {copy_sidecar.exists()}"
    )
    assert read_sidecar(sidecar_path).get("migration_pending") is True, (
        "the copy was kept but the flag was cleared, so nothing re-enters the "
        "ladder and the rollback is never offered again.\n"
        "  expected: migration_pending still True\n"
        f"  actual:   {read_sidecar(sidecar_path)}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 C1 / INV-14 -- branch 1 never offers the rollback it is sitting on
# --------------------------------------------------------------------------- #
def _stalled_before_s6_with_filler(
    root: Path, name: str, filler_rows: int = 2000
) -> tuple[Path, Path, bytearray, dict]:
    """A vault migrated through S5 and stalled before S6, with enough filler
    rows that a byte flip well past the schema lands in row data.

    The state § 13.3 branch 1 resumes from: the live database IS the
    post-migration one (S5 already swapped it), the sidecar is the
    migration-pending v2 one, and S0's ``.pre-v2`` pair has not yet been
    removed because S6 never ran. The extra rows are what
    ``test_a_damaged_rollback_copy_does_not_verify`` measured is needed for a
    byte flip at page 11 to hit data rather than schema.
    """
    directory = root / name
    directory.mkdir()
    vault_path = directory / "vault.db"
    sidecar_path = directory / "vault.kdf.json"
    vault, _params, key = create_v1_vault(vault_path, sidecar_path)
    _seed(vault.connection)
    account_id = vault.connection.execute(
        "SELECT id FROM accounts ORDER BY id"
    ).fetchall()[0][0]
    vault.connection.executemany(
        "INSERT INTO transactions(occurred_on, amount_minor, description, "
        "created_at, account_id) VALUES (?, ?, ?, ?, ?)",
        [
            (
                "2026-03-01",
                -100 - n,
                f"filler row {n}",
                "2026-01-01T00:00:00+00:00",
                account_id,
            )
            for n in range(filler_rows)
        ],
    )
    vault.connection.commit()
    digests = row_digests(vault.connection)
    vault.close()

    def abort_before_s6(step: str) -> None:
        if step == "S6":
            raise _Abort("injected crash before S6")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s6)

    return vault_path, sidecar_path, key, digests


def test_branch_1_offers_the_pre_upgrade_copy_when_unreadable(tmp_path: Path) -> None:
    """FIBR-0313 C1 / INV-14: ``_finish_if_readable`` returns on the
    not-readable path, so ``resume()``'s branch 1 -- the DEK opens the live
    database -- never checks for a usable rollback copy the way the terminal
    branch does. A vault damaged past page 1 (SQLCipher HMACs each page
    independently, so mid-file damage leaves page 1 and the schema intact and
    every later row unreachable) then leaves ``migration_pending`` set
    forever: every later unlock re-enters branch 1, matches again, and the
    verified ``.pre-v2`` pair sitting right there is never offered.
    """
    vault_path, sidecar_path, key, _digests = _stalled_before_s6_with_filler(
        tmp_path, "branch1-unreadable"
    )

    # Precondition: S0's rollback copy is still on disk -- S6 has not run, so
    # the offer this invariant is about has something to be made of.
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    assert copy_vault.exists() and copy_sidecar.exists(), (
        "precondition: S0's copy must still be on disk -- S6 has not run, so "
        "the state branch 1 needs is not there.\n"
        f"  expected: both of {copy_vault.name}, {copy_sidecar.name}\n"
        f"  actual:   {copy_vault.exists()}, {copy_sidecar.exists()}"
    )

    # Damage the LIVE database in the middle -- past the schema pages -- so it
    # opens (page 1's HMAC still checks out) but does not read end to end.
    pages = vault_path.stat().st_size // _PAGE_SIZE
    assert pages > 12, (
        "precondition: the seeded vault must span enough pages that page 11 "
        "holds rows rather than schema.\n"
        f"  expected: > 12 pages\n  actual:   {pages}"
    )
    damaged = 10 * _PAGE_SIZE + 100
    with vault_path.open("r+b") as handle:
        handle.seek(damaged)
        byte = handle.read(1)
        handle.seek(damaged)
        handle.write(bytes([byte[0] ^ 0xFF]))

    sidecar = read_v2_sidecar(sidecar_path)
    kek = kek_for(MASTER_PASSWORD, sidecar, SLOT_MASTER)
    dek = unwrap_slot(MASTER_PASSWORD, sidecar, SLOT_MASTER)
    compat = vault_migration.read_sidecar_v2(sidecar_path).cipher_compatibility

    # Preconditions: the damage really produced the not-readable-but-opens
    # state branch 1 needs. Without these the leg could pass or fail
    # vacuously against a fixture that never reached the case at all.
    opens = vault_migration._opens(vault_path, dek, compat)
    assert opens is True, (
        "precondition: the DEK must still OPEN the damaged database -- page 1 "
        "and the schema are meant to survive the byte flip, which is the "
        "whole reason this class of damage is invisible to _opens.\n"
        "  expected: True\n"
        f"  actual:   {opens}"
    )
    reads_end_to_end = vault_migration.reads_end_to_end(vault_path, dek, compat)
    assert reads_end_to_end is False, (
        "precondition: the damaged database must NOT read end to end, or this "
        "leg is exercising branch 1's ordinary path rather than the "
        "not-readable one C1 is about.\n"
        "  expected: False\n"
        f"  actual:   {reads_end_to_end}"
    )
    copy_usable = vault_migration.rollback_copy_is_usable(vault_path, sidecar_path, kek)
    assert copy_usable is True, (
        "precondition: S0's .pre-v2 pair must open with KEK-master -- the "
        "offer INV-14 is about is conditional on a usable copy existing.\n"
        "  expected: True\n"
        f"  actual:   {copy_usable}"
    )

    try:
        vault_migration.resume(vault_path, sidecar_path, kek, dek)
    except RollbackAvailableError:
        return
    except Exception as exc:
        pytest.fail(
            "FIBR-0313 C1 / INV-14: resume()'s branch 1 must raise "
            "RollbackAvailableError when the live database opens but does not "
            "read end to end and a verified .pre-v2 pair is beside it, so the "
            "user is offered the pre-upgrade copy instead of a wrong error.\n"
            "  expected: RollbackAvailableError\n"
            f"  actual:   {type(exc).__name__}: {exc}"
        )
    pytest.fail(
        "FIBR-0313 C1 / INV-14: resume()'s branch 1 returned normally on a "
        "database that opens but does not read end to end, with a verified "
        ".pre-v2 pair sitting beside it. _finish_if_readable returns silently "
        "on the not-readable path instead of offering the rollback, so "
        "migration_pending stays set and every later unlock re-enters this "
        "same branch, forever, with the rollback never mentioned.\n"
        "  expected: RollbackAvailableError raised\n"
        "  actual:   resume() returned normally, leaving migration_pending="
        f"{read_sidecar(sidecar_path).get('migration_pending')!r}"
    )


def test_branch_1_still_opens_when_there_is_no_copy_to_offer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other side of INV-14: no usable copy means nothing to offer.

    FIBR-0313 C1 makes branch 1 raise so the pre-upgrade pair is offered rather
    than kept in silence. That is conditional on the pair being there and
    opening -- INV-13's rule that a copy which merely exists is worse than none
    binds this offer exactly as it binds the terminal branch's. With no copy a
    refusal would strand the user with no route back and nothing to show for
    it, so the ladder goes on opening the vault as it did before, leaving
    ``migration_pending`` set for a later run.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "s6-nocopy")

    def abort_before_s6(step: str) -> None:
        if step == "S6":
            raise _Abort("injected crash before S6")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s6)

    # unlink() without missing_ok is the precondition: S0's pair must have been
    # there to remove, or this leg is testing a state it never reached.
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    copy_vault.unlink()
    copy_sidecar.unlink()

    monkeypatch.setattr(vault_migration, "reads_end_to_end", lambda *a, **k: False)

    # No raise: there is nothing to offer, so this stays the pre-C1 behaviour,
    # and the leg exists to keep it that way -- raising unconditionally would
    # lock the user out of the only vault they have.
    open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD).close()

    assert read_sidecar(sidecar_path).get("migration_pending") is True, (
        "the flag was cleared for a vault that does not read end to end, so S6 "
        "ran and nothing re-enters the ladder at the next unlock.\n"
        "  expected: migration_pending still True\n"
        f"  actual:   {read_sidecar(sidecar_path)}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 H1 / INV-15 -- branch 2 swaps the live vault on `_opens` alone
# --------------------------------------------------------------------------- #
def _stalled_before_s5_with_filler(
    root: Path, name: str, filler_rows: int = 2000
) -> tuple[Path, Path, bytearray, dict]:
    """A vault migrated through S4 and stalled before S5, with enough filler
    rows that a byte flip well past the schema lands in row data.

    The state § 13.3 branch 2 resumes from: the live database is STILL the
    v1 one (S5 has not swapped it), the sidecar is the migration-pending v2
    one (S4 already replaced it), and ``vault.db.migrating`` is the fully
    written, S2-verified replacement waiting for S5. Unlike
    ``_stalled_before_s5``, the ``.migrating`` file is left in place here --
    that is exactly what branch 2 needs to find.
    """
    directory = root / name
    directory.mkdir()
    vault_path = directory / "vault.db"
    sidecar_path = directory / "vault.kdf.json"
    vault, _params, key = create_v1_vault(vault_path, sidecar_path)
    _seed(vault.connection)
    account_id = vault.connection.execute(
        "SELECT id FROM accounts ORDER BY id"
    ).fetchall()[0][0]
    vault.connection.executemany(
        "INSERT INTO transactions(occurred_on, amount_minor, description, "
        "created_at, account_id) VALUES (?, ?, ?, ?, ?)",
        [
            (
                "2026-03-01",
                -100 - n,
                f"filler row {n}",
                "2026-01-01T00:00:00+00:00",
                account_id,
            )
            for n in range(filler_rows)
        ],
    )
    vault.connection.commit()
    digests = row_digests(vault.connection)
    vault.close()

    def abort_before_s5(step: str) -> None:
        if step == "S5":
            raise _Abort("injected crash before S5")

    with pytest.raises(_Abort):
        migrate_to_v2(vault_path, sidecar_path, bytearray(key), on_step=abort_before_s5)

    return vault_path, sidecar_path, key, digests


def test_branch_2_does_not_swap_the_live_vault_for_a_damaged_replacement(
    tmp_path: Path,
) -> None:
    """FIBR-0313 H1 / INV-15: branch 2 replaces the live v1 database with
    ``vault.db.migrating`` on ``_opens`` alone -- neither S2's
    ``integrity_check`` + row compare nor ``_ensure_rollback_copy`` gates
    this swap the way the rest of the ladder is gated. ``_opens`` is this
    module's own weak check for exactly the class of damage that matters
    here: SQLCipher HMACs each page independently, so a ``.migrating`` file
    damaged past page 1 opens with its schema intact while its rows are
    unreachable, and today that is enough for ``_swap_database`` to destroy
    the user's still-intact v1 database in favour of it.
    """
    vault_path, sidecar_path, _key, digests = _stalled_before_s5_with_filler(
        tmp_path, "branch2-swap"
    )
    migrating_db = _suffixed(vault_path, MIGRATING_SUFFIX)

    # Precondition: S4 has run (the sidecar is the pending v2 one and
    # vault.db.migrating is the S2-verified replacement) and S5 has not (the
    # live database is still the intact v1 one).
    assert migrating_db.exists(), (
        "precondition: S4 must have run and left vault.db.migrating on disk "
        "for branch 2 to find.\n"
        f"  expected: {migrating_db} exists\n  actual:   {migrating_db.exists()}"
    )

    # Damage the REPLACEMENT well past its schema pages -- SQLCipher HMACs
    # each page independently, so page 1 and the schema survive the flip
    # while this page's rows do not.
    pages = migrating_db.stat().st_size // _PAGE_SIZE
    assert pages > 12, (
        "precondition: the seeded vault must span enough pages that page 11 "
        "holds rows rather than schema.\n"
        f"  expected: > 12 pages\n  actual:   {pages}"
    )
    damaged = 10 * _PAGE_SIZE + 100
    with migrating_db.open("r+b") as handle:
        handle.seek(damaged)
        byte = handle.read(1)
        handle.seek(damaged)
        handle.write(bytes([byte[0] ^ 0xFF]))

    sidecar = read_v2_sidecar(sidecar_path)
    kek = kek_for(MASTER_PASSWORD, sidecar, SLOT_MASTER)
    dek = unwrap_slot(MASTER_PASSWORD, sidecar, SLOT_MASTER)
    compat = vault_migration.read_sidecar_v2(sidecar_path).cipher_compatibility

    # Preconditions: the damage really produced the opens-but-does-not-read
    # state branch 2 is blind to, and the live v1 database is still the
    # thing that must survive. Without these the leg could pass or fail
    # vacuously against a fixture that never reached the case at all.
    opens = vault_migration._opens(migrating_db, dek, compat)
    assert opens is True, (
        "precondition: the DEK must still OPEN the damaged replacement -- "
        "page 1 and the schema are meant to survive the byte flip, which is "
        "the whole reason this class of damage is invisible to _opens.\n"
        "  expected: True\n"
        f"  actual:   {opens}"
    )
    reads_end_to_end = vault_migration.reads_end_to_end(migrating_db, dek, compat)
    assert reads_end_to_end is False, (
        "precondition: the damaged replacement must NOT read end to end, or "
        "this leg is exercising the ordinary branch-2 path rather than the "
        "damaged one H1 is about.\n"
        "  expected: False\n"
        f"  actual:   {reads_end_to_end}"
    )
    live_reads = vault_migration.reads_end_to_end(vault_path, kek, None)
    assert live_reads is True, (
        "precondition: the live vault.db must still be the user's intact "
        "v1 database before resume() runs.\n"
        "  expected: True\n"
        f"  actual:   {live_reads}"
    )

    # The damaged replacement is debris, so the ladder discards it and branch 3
    # restarts from the intact live vault. Nothing here should refuse: being
    # pushed onto the rollback route IS H1's harm, with the user's own vault
    # sitting right there and nothing wrong with it.
    try:
        vault_migration.resume(vault_path, sidecar_path, kek, dek)
    except Exception as exc:
        pytest.fail(
            "FIBR-0313 H1 / INV-15: resume() refused instead of discarding the "
            "damaged vault.db.migrating and restarting from the live v1 "
            "database, which was intact. Branch 2 swapped it in on `_opens` "
            "alone -- the weak check a file damaged past page 1 passes -- and "
            "only then found the result unreadable, by which point the vault "
            "it was compared against was gone.\n"
            "  expected: resume() completes, the replacement discarded\n"
            f"  actual:   {type(exc).__name__}: {exc}"
        )

    # Asserted through the user's own route rather than by probing with a
    # particular key: a sound recovery here is branch 3 COMPLETING the
    # migration, so the vault is legitimately v2 by now and a KEK-master probe
    # would be asserting which schedule recovered it rather than whether
    # anything survived.
    restored = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(restored.connection)
    restored.close()
    assert after == digests, (
        "FIBR-0313 H1 / INV-15: resume()'s branch 2 replaced the live v1 "
        "database with the damaged vault.db.migrating on `_opens` alone, "
        "destroying the user's intact vault in favour of one that opens "
        "but does not read end to end.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )


def test_branch_2_does_not_swap_in_a_sound_but_short_replacement(
    tmp_path: Path,
) -> None:
    """FIBR-0313 H1 / INV-15, the half integrity_check cannot see.

    S2 runs a row compare BESIDE its ``integrity_check`` because the two catch
    different things: a page damaged after the fact fails integrity, while an
    export that simply did not carry every row is internally perfect and fails
    nothing. Branch 2 swapping on the strong read alone would still hand the
    user a vault short of their transactions, and the intact one it replaced
    is gone.

    Built by DELETING rows from a sound replacement rather than by damaging it,
    so the leg cannot pass on the damage check doing the work.
    """
    vault_path, sidecar_path, key, digests = _stalled_before_s5_with_filler(
        tmp_path, "branch2-short"
    )
    migrating_db = _suffixed(vault_path, MIGRATING_SUFFIX)
    kek, dek = _credential_for(sidecar_path)
    compat = vault_migration.read_sidecar_v2(sidecar_path).cipher_compatibility

    short = Vault(migrating_db, migrating_db)
    short.open(bytearray(dek), cipher_compat=compat, migrate=False)
    short.connection.execute(
        "DELETE FROM transactions WHERE id IN "
        "(SELECT id FROM transactions ORDER BY id LIMIT 5)"
    )
    short.connection.commit()
    short.close()

    # Precondition: it is SOUND. Without this the leg passes on the integrity
    # half and proves nothing about the row compare it exists for.
    sound = vault_migration.reads_end_to_end(migrating_db, dek, compat)
    assert sound is True, (
        "precondition: deleting rows must leave the replacement internally "
        "sound, or this leg is re-testing the damage check.\n"
        "  expected: True\n"
        f"  actual:   {sound}"
    )

    vault_migration.resume(vault_path, sidecar_path, kek, dek)

    restored = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(restored.connection)
    restored.close()
    assert after == digests, (
        "FIBR-0313 H1 / INV-15: branch 2 swapped in a replacement that reads "
        "end to end but is missing rows the live vault still had. "
        "integrity_check cannot see a short export -- the row compare is what "
        "does, which is why S2 runs both.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )


def test_branch_2_keeps_the_replacement_when_the_live_vault_cannot_be_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0337 H1 -- "cannot compare" is not evidence about the replacement.

    ``_replacement_is_sound`` proved the ``.migrating`` copy reads end to end,
    then asked the LIVE vault for row counts and returned False because that
    file would not answer. Branch 2 read the False as "debris" and unlinked the
    proven-good copy -- under a comment asserting the live v1 database is
    untouched, which is exactly what the check had just failed to establish.

    Reachable when the power loss that interrupted the migration also damaged
    the live database. Falling through then trades the one complete copy for a
    restart that cannot succeed: ``_convert``'s ``export_to`` reads the same
    damaged pages.

    The live side is interposed rather than damaged so the leg is about the
    DECISION -- what a refusal to answer licenses -- rather than about which
    page happens to fail. The assertion is on the whole ``resume`` call, not on
    branch 2: ``_convert`` opens S1 with ``migrating_db.unlink(missing_ok=True)``,
    so a fix that only skips branch 2's unlink still loses the file.
    """
    vault_path, sidecar_path, _key, _digests = _stalled_before_s5_with_filler(
        tmp_path, "branch2-nocompare"
    )
    migrating_db = _suffixed(vault_path, MIGRATING_SUFFIX)
    assert migrating_db.exists(), (
        "precondition: S4 has run and the complete replacement is on disk -- "
        "that is the state branch 2 resumes from."
    )

    sidecar = read_v2_sidecar(sidecar_path)
    kek = kek_for(MASTER_PASSWORD, sidecar, SLOT_MASTER)
    dek = unwrap_slot(MASTER_PASSWORD, sidecar, SLOT_MASTER)
    compat = vault_migration.read_sidecar_v2(sidecar_path).cipher_compatibility

    reads = vault_migration.reads_end_to_end(migrating_db, dek, compat)
    assert reads is True, (
        "precondition: the replacement must be SOUND, or the leg is exercising "
        "the debris path rather than the cannot-compare one.\n"
        f"  expected: True\n  actual:   {reads}"
    )

    real_counts = vault_migration._row_counts_or_none

    def live_will_not_answer(
        db_path: Path, key: bytearray, cipher_compat: int | None
    ) -> dict[str, int] | None:
        if db_path == vault_path:
            return None
        return real_counts(db_path, key, cipher_compat)

    monkeypatch.setattr(vault_migration, "_row_counts_or_none", live_will_not_answer)

    with pytest.raises(RollbackAvailableError):
        vault_migration.resume(vault_path, sidecar_path, kek, dek)

    assert migrating_db.exists(), (
        "FIBR-0337 H1: resume() destroyed the one complete copy of the vault "
        "because the LIVE database would not give up its row counts -- an "
        "answer about a different file. The copy had already been proven to "
        "read end to end.\n"
        "  expected: vault.db.migrating still on disk after resume()\n"
        f"  actual:   {migrating_db.exists()}"
    )


def test_branch_2_secures_the_rollback_copy_before_it_swaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0313 H1 / INV-15: INV-13's gate binds branch 2 as it binds branch 3.

    ``_swap_database`` replaces ``vault.db`` -- a byte of the live pair -- so a
    verified copy has to exist first. Branch 3 gates ``_convert`` that way
    already; branch 2 swapped with no gate at all, and a resume arriving with
    an unusable ``.pre-v2`` pair beside it had no route back for the duration.

    Observed by ORDERING rather than by what is on disk afterwards, because S6
    removes the copy on the way out either way -- so a disk check at the end
    cannot tell a gate that ran from one that did not.
    """
    vault_path, sidecar_path, key, _digests = _stalled_before_s5_with_filler(
        tmp_path, "branch2-gate"
    )

    # An unusable copy is the case that bites: `_ensure_rollback_copy` has to
    # RETAKE one, so skipping the gate leaves the user with no route back.
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    copy_sidecar.write_text("not a sidecar", encoding="utf-8")

    ensured: list[str] = []
    at_swap: list[list[str]] = []
    real_ensure = vault_migration._ensure_rollback_copy
    real_swap = vault_migration._swap_database

    def watch_ensure(*args: Any, **kwargs: Any) -> None:
        ensured.append("ensure")
        real_ensure(*args, **kwargs)

    def watch_swap(*args: Any, **kwargs: Any) -> None:
        at_swap.append(list(ensured))
        real_swap(*args, **kwargs)

    def refuse_convert(*args: Any, **kwargs: Any) -> None:
        pytest.fail(
            "precondition: this leg must go through branch 2, and _convert "
            "running means it fell through to branch 3 instead -- so the "
            "ordering below would be branch 3's gate, not branch 2's."
        )

    monkeypatch.setattr(vault_migration, "_ensure_rollback_copy", watch_ensure)
    monkeypatch.setattr(vault_migration, "_swap_database", watch_swap)
    monkeypatch.setattr(vault_migration, "_convert", refuse_convert)

    open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD).close()

    assert at_swap == [["ensure"]], (
        "branch 2 replaced the live database without securing a rollback copy "
        "first. INV-13: no byte of the live pair moves until a verified copy "
        "exists, and the pair beside this vault did not verify.\n"
        "  expected: [['ensure']] -- one swap, gated\n"
        f"  actual:   {at_swap}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 H2 -- verify_rollback_copy commits schema writes into the copy it
# exists to certify, and SchemaVersionError escapes a `-> bool` predicate
# --------------------------------------------------------------------------- #
def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _schema_version_via_migrate_false_probe(
    db_path: Path, sidecar_path: Path, key: bytearray
) -> int:
    """Read ``schema_version`` off ``db_path`` without running migrations --
    the ``_opens``/``_row_counts_or_none`` idiom, used here only to make a
    failure diagnosable. Never the pass/fail witness itself: two different
    databases can share a schema_version, which is why the tests below assert
    on file bytes / on ``SchemaVersionError`` and use this only for the
    message.
    """
    probe = Vault(db_path, sidecar_path)
    probe.open(bytearray(key), in_memory_temp=True, migrate=False)
    try:
        return int(
            probe.connection.execute("SELECT version FROM schema_version").fetchone()[0]
        )
    finally:
        probe.close()


def test_verify_rollback_copy_does_not_modify_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0313 H2, first half: ``verify_rollback_copy``'s own
    ``probe.open(bytearray(key), in_memory_temp=True)`` omits ``migrate=False``
    -- unlike ``_opens``/``reads_end_to_end`` in this same module, which both
    pass it for exactly this reason ("this is a question, not a use", per
    their own docstrings). ``Vault.open``'s default is ``migrate=True``, so
    opening the copy to CERTIFY it runs ``run_migrations`` and COMMITS
    whatever schema writes are outstanding into the very artefact S0 exists to
    leave untouched -- the same class of defect ``Vault.open``'s own
    docstring already records once for ``_opens`` ("that last one was the
    sentence's claim and not its behaviour").

    ``Vault.create()`` runs ``run_migrations`` unconditionally, and
    ``_unlock_v1`` always opens the live vault with ``migrate=True`` before
    ``migrate_to_v2`` ever calls S0 -- so every fixture built through the
    public path, and every S0 copy taken on the ordinary unlock route, is
    already at ``LATEST_SCHEMA_VERSION`` by the time this function ever sees
    it, and the bug is a silent no-op there (confirmed by reading both call
    sites). The contract under test is the FUNCTION's own, not only today's
    callers' shielding of it, so this fixture constructs a copy genuinely
    behind ``LATEST_SCHEMA_VERSION`` directly: ``run_migrations`` is
    suppressed for exactly one ``Vault.create()`` call, producing a real
    unmigrated v1-schema database no different in shape from the one
    ``run_migrations`` is written to bring forward on every ordinary unlock.
    """
    directory = tmp_path / "verify-no-mutate"
    directory.mkdir()
    vault_path = directory / "vault.db"
    sidecar_path = directory / "vault.kdf.json"

    with pytest.MonkeyPatch.context() as create_mp:
        create_mp.setattr("finbreak.vault.run_migrations", lambda _conn: None)
        vault, _params, key = create_v1_vault(vault_path, sidecar_path)
    vault.close()

    # No WAL sibling may survive the create, or the checkpoint
    # verify_rollback_copy performs ON SUCCESS -- deliberate, unconditional,
    # and unrelated to the migrate=False omission -- would legitimately move
    # the copy's bytes even under a fix, and a hash comparison could not tell
    # the two apart.
    vault_migration._drop_wal_siblings(vault_path)

    copy_vault, copy_sidecar = write_rollback_copy(vault_path, sidecar_path)
    vault_migration._drop_wal_siblings(copy_vault)

    # Preconditions: the copy is genuinely behind LATEST_SCHEMA_VERSION and
    # carries no WAL sibling of its own. Without both, a later hash mismatch
    # could be the intentional checkpoint, or this leg could pass on a copy
    # run_migrations has nothing to do to.
    before_schema = _schema_version_via_migrate_false_probe(
        copy_vault, copy_sidecar, key
    )
    assert before_schema < LATEST_SCHEMA_VERSION, (
        "precondition: the .pre-v2 copy must be genuinely behind "
        "LATEST_SCHEMA_VERSION, or run_migrations has nothing to commit and "
        "this leg cannot tell a real migration run from a no-op.\n"
        f"  expected: schema_version < {LATEST_SCHEMA_VERSION}\n"
        f"  actual:   {before_schema}"
    )
    copy_wal = copy_vault.with_name(copy_vault.name + "-wal")
    assert not copy_wal.exists(), (
        "precondition: the copy must carry no -wal sibling of its own before "
        "verification, or the checkpoint verify_rollback_copy performs ON "
        "SUCCESS -- deliberate, and unrelated to this defect -- would move "
        "the copy's bytes even under a correct implementation.\n"
        f"  expected: {copy_wal} absent\n  actual:   present"
    )
    before_hash = _sha256_file(copy_vault)

    try:
        verify_rollback_copy(copy_vault, copy_sidecar, key)
    except Exception as exc:
        pytest.fail(
            "precondition: verify_rollback_copy must SUCCEED on a copy that "
            "genuinely opens and reads end to end, or this leg proves nothing "
            "about whether it mutated the file on its way to failing.\n"
            "  expected: no exception\n"
            f"  actual:   {type(exc).__name__}: {exc}"
        )

    after_hash = _sha256_file(copy_vault)
    after_schema = _schema_version_via_migrate_false_probe(
        copy_vault, copy_sidecar, key
    )
    assert after_hash == before_hash, (
        "FIBR-0313 H2: verify_rollback_copy modified the .pre-v2 copy it "
        "exists to CERTIFY. Its probe.open(..., in_memory_temp=True) omits "
        "migrate=False, so Vault.open's default migrate=True ran "
        "run_migrations and COMMITTED schema writes into the artefact this "
        "function is meant only to read.\n"
        f"  expected: sha256 unchanged ({before_hash}), "
        f"schema_version unchanged ({before_schema})\n"
        f"  actual:   sha256 {after_hash}, "
        f"schema_version {after_schema} (read back via a migrate=False probe)"
    )


def test_rollback_copy_is_usable_does_not_raise_on_a_too_new_copy(
    tmp_path: Path,
) -> None:
    """FIBR-0313 H2, second half: ``rollback_copy_is_usable`` is typed
    ``-> bool`` and is asked on ``resume()``'s LAST-RESORT terminal branch --
    the frame where every route is exhausted and the user is offered their
    pre-upgrade copy. ``SchemaVersionError``'s MRO is
    ``SchemaVersionError -> FinbreakError``, so it is not among the caught
    ``(VaultStateError, KdfPolicyError, DatabaseError, OSError)`` and
    propagates straight out of the predicate instead of yielding ``False``
    ("not a usable rollback route").

    Reachable in production as a genuine DOWNGRADE, not invented: the
    ``.pre-v2`` pair persists on disk only while ``migration_pending`` is set,
    and ``_ensure_rollback_copy``'s retake copies ``vault_path``
    byte-for-byte via ``write_rollback_copy`` with no migration run first
    (its own check of the live database, ``_opens``, passes
    ``migrate=False``). If a build with a HIGHER ``LATEST_SCHEMA_VERSION``
    takes or retakes the copy, and a build with a LOWER one later resumes
    against the same data directory -- an app downgrade mid-migration, e.g. a
    broken auto-update falling back to a cached older AppImage -- the copy's
    recorded schema_version is newer than the resuming build supports, and
    that is exactly the shape ``SchemaVersionError`` exists for
    (``migrations.py::run_migrations``: "a vault newer than this build
    supports is refused, not silently downgraded").
    """
    directory = tmp_path / "too-new-copy"
    directory.mkdir()
    vault_path = directory / "vault.db"
    sidecar_path = directory / "vault.kdf.json"
    vault, _params, key = create_v1_vault(vault_path, sidecar_path)

    too_new = LATEST_SCHEMA_VERSION + 1
    vault.connection.execute("UPDATE schema_version SET version = ?", (too_new,))
    vault.connection.commit()
    vault.close()
    vault_migration._drop_wal_siblings(vault_path)

    write_rollback_copy(vault_path, sidecar_path)

    # Precondition: the copy really carries a schema_version newer than this
    # build supports -- without this the leg could pass without ever reaching
    # the branch run_migrations raises SchemaVersionError from.
    copy_vault, copy_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    copy_schema = _schema_version_via_migrate_false_probe(copy_vault, copy_sidecar, key)
    assert copy_schema == too_new and copy_schema > LATEST_SCHEMA_VERSION, (
        "precondition: the .pre-v2 copy must carry a schema_version strictly "
        "newer than LATEST_SCHEMA_VERSION, or this leg does not reach the "
        "branch run_migrations raises SchemaVersionError from.\n"
        f"  expected: {too_new} (> {LATEST_SCHEMA_VERSION})\n"
        f"  actual:   {copy_schema}"
    )

    try:
        usable = vault_migration.rollback_copy_is_usable(
            vault_path, sidecar_path, bytearray(key)
        )
    except SchemaVersionError as exc:
        pytest.fail(
            "FIBR-0313 H2: rollback_copy_is_usable is typed -> bool and is "
            "asked on resume()'s last-resort terminal branch, where the user "
            "is offered their pre-upgrade copy -- a predicate must never "
            "raise there. SchemaVersionError's MRO is "
            "SchemaVersionError -> FinbreakError, so it is not among "
            "(VaultStateError, KdfPolicyError, DatabaseError, OSError) and "
            "propagated out of the predicate. run_migrations is the only "
            "place it is raised, so the probe passing migrate=False is what "
            "closes it.\n"
            "  expected: a verdict, not an exception\n"
            f"  actual:   raised {type(exc).__name__}: {exc}"
        )

    assert usable is True, (
        "FIBR-0313 H2: the copy READS -- integrity_check passes and every row "
        "is there -- so it is a usable rollback route and the offer is made. "
        "schema_version is a number in a table, not damage, and "
        "verify_rollback_copy exists to refuse a copy that cannot be read. "
        "Refusing this one would leave the user the bare 'vault and key record "
        "disagree' with their intact vault beside them and nothing saying so, "
        "where offering it restores the pair and the next unlock says 'update "
        "finbreak' -- which is the answer that gets their data back.\n"
        f"  expected: True\n  actual:   {usable}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 M4 -- vault_migration mints a defensive `bytearray(key)` copy at
# six call sites, breaking the project's settled rule that a Vault.open
# caller passes the buffer it OWNS straight through and mints no copy
# (backup.py:465-467, FIBR-0019 spec.md "an INV-3 breach at eight sites",
# security-model INV-3). `Vault.open` only reads `key.hex()` and never
# mutates its argument, so a copy is a second, un-wiped reference to live
# key material sitting outside the owning frame's `finally`-wipe -- the
# owning frame wipes the object it kept, and the copy answers to nobody
# (spec.md INV-19, re-aimed from an earlier "wipe every copy" framing once
# Phase 0 of the fix turned up the governing no-copy contract).
# --------------------------------------------------------------------------- #
class _OwnedKey:
    """A buffer THIS TEST owns (``kek_master``, ``kek`` or ``dek``), wrapped
    so its bytes are never reachable through a ``repr()``.

    pytest 9's traceback prints every function ARGUMENT at each frame in the
    chain leading to a failing assert -- not just the values the assert
    expression itself names. A bare tuple of raw bytearrays passed as a
    parameter is exactly as much a leak as :class:`_WatchedBuffer` not
    existing would be, so every buffer this suite hands to a helper function
    is wrapped, on both sides of the identity check, not only the recorded
    side.
    """

    __slots__ = ("_buf",)

    def __init__(self, buf: bytearray) -> None:
        self._buf = buf

    def is_(self, other: bytearray) -> bool:
        return self._buf is other

    def __repr__(self) -> str:  # never the bytes -- see class docstring
        return f"_OwnedKey(len={len(self._buf)})"


class _WatchedBuffer:
    """One ``Vault.open()`` call's buffer, wrapped so its bytes are never
    reachable through a ``repr()`` -- and therefore never through pytest's
    own failure output, whatever a failing assertion's frame happens to hold.
    Deliberately not a plain tuple: a tuple's default repr is exactly the
    leak-shaped thing this test exists to avoid producing.
    """

    __slots__ = ("label", "_buf", "was_live_at_call")

    def __init__(self, label: str, buf: bytearray) -> None:
        self.label = label
        self._buf = buf
        self.was_live_at_call = buf != bytearray(len(buf))

    def is_wiped_now(self) -> bool:
        return self._buf == bytearray(len(self._buf))

    def is_identical_to_any(self, owned: tuple[_OwnedKey, ...]) -> bool:
        """``True`` iff this is literally one of the caller's OWN buffers --
        the pass-through the settled rule requires -- rather than a copy
        `bytearray(key)` minted at the call site."""
        return any(candidate.is_(self._buf) for candidate in owned)

    def __repr__(self) -> str:  # never the bytes -- see class docstring
        return f"_WatchedBuffer(label={self.label!r}, len={len(self._buf)})"


def _watch_vault_open_buffers(
    monkeypatch: pytest.MonkeyPatch,
) -> list[_WatchedBuffer]:
    """Monkeypatch ``vault_migration.Vault`` to record every buffer handed to
    ``.open()`` -- the buffer OBJECT itself, never a copy, labelled by call
    site (caller function and the database opened, so the two ``_convert``
    opens are distinguishable), wrapped in :class:`_WatchedBuffer` so its bytes can
    never surface in a failure message.

    The object has to be the real one, not a copy: a copy could not answer
    the identity check below, which is the whole point -- it is exactly the
    mechanism a `bytearray(key)` call-site copy fails and a pass-through
    passes.
    """
    watched: list[_WatchedBuffer] = []
    real_run = vault_migration.Vault

    class Watched(real_run):  # type: ignore[misc, valid-type]
        def open(self, key: bytearray, *args: Any, **kwargs: Any) -> None:
            frame = inspect.currentframe()
            back = frame.f_back if frame is not None else None
            if back is not None and back.f_code.co_name == "_open_probe":
                back = back.f_back  # the shared opener; its caller is the site
            caller = back.f_code.co_name if back is not None else "<unknown>"
            # Labelled by caller function and by the database being opened --
            # never by line number, which any edit above the call site shifts.
            # The database name is also what tells _convert's two opens apart:
            # the live vault, and the `.migrating` replacement given the DEK.
            label = f"{caller}:{Path(self.vault_path).name}"
            watched.append(_WatchedBuffer(label, key))
            super().open(key, *args, **kwargs)

    monkeypatch.setattr(vault_migration, "Vault", Watched)
    return watched


def _assert_no_copy_was_minted(
    watched: list[_WatchedBuffer],
    expected_callers: set[str],
    owned_buffers: tuple[_OwnedKey, ...],
    zero_check_suffixes: set[str],
) -> None:
    """The shared check for both M4 legs below.

    The settled rule: a Vault.open caller passes the buffer it OWNS straight
    through and mints no copy. Every site here is handed a buffer this test
    itself owns and can hold by identity (``owned_buffers``) -- so a
    conforming site records the EXACT object, and this checks identity
    rather than value. ``zero_check_suffixes`` is the one exception:
    ``migrate_to_v2`` mints its own DEK internally and wipes it in its own
    ``finally``, so the test cannot hold THAT object by identity ahead of
    time -- what it can assert is that the buffer actually handed to
    ``Vault.open`` at that site is zeroed once ``migrate_to_v2`` has
    returned, which it would be if that site passed the real DEK through
    instead of copying it.

    Two preconditions first -- without them the checks below could pass or
    fail vacuously: the call sites this leg claims to reach must actually
    have been reached, and each buffer must have held real key material at
    the moment of the call. Neither check, nor the pass-through check
    itself, ever touches a buffer's bytes directly -- only identity,
    booleans and labels, via :class:`_WatchedBuffer`, so nothing here can
    print key material even by accident of a failing assert.
    """
    reached = {w.label.split(":")[0] for w in watched}
    assert reached == expected_callers, (
        "precondition: this leg must reach exactly the Vault.open call sites "
        "it claims to, or the checks below are not measuring what this leg "
        "says they measure.\n"
        f"  expected callers: {sorted(expected_callers)}\n"
        f"  actual callers:   {sorted(reached)}"
    )
    for w in watched:
        assert w.was_live_at_call, (
            f"precondition: the buffer handed to Vault.open at {w.label} must "
            "hold real key material at the moment of the call, or the checks "
            "below prove nothing.\n"
            "  expected: a non-zero buffer\n"
            "  actual:   a zero buffer at call time"
        )

    copied = [
        w.label
        for w in watched
        if (
            not w.is_wiped_now()
            if any(w.label.endswith(s) for s in zero_check_suffixes)
            else not w.is_identical_to_any(owned_buffers)
        )
    ]
    assert copied == [], (
        "FIBR-0313 M4: the project's settled rule is that a Vault.open "
        "caller passes the buffer it owns straight through and mints no "
        "copy (backup.py:465-467, FIBR-0019 spec.md 'an INV-3 breach at "
        "eight sites', security-model INV-3). vault_migration is the one "
        "module that does not follow it -- each site named below did "
        "`bytearray(key)` instead of passing `key` itself, so the buffer "
        "handed to Vault.open is a second, un-wiped reference to live key "
        "material sitting outside the owning frame's finally-wipe.\n"
        "  expected: every site below passes its caller's own buffer "
        "through (or, for the one internally-minted DEK, that copy is "
        "zeroed once migrate_to_v2 has returned)\n"
        f"  actual:   a copy was minted at {copied} ({len(copied)} of "
        f"{len(watched)} sites)"
    )


def test_migrate_to_v2_passes_its_callers_key_through_without_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh, uninterrupted ``migrate_to_v2`` reaches three of the six M4
    sites: S0's ``verify_rollback_copy`` and S1/S2's two ``_convert`` opens --
    ``live.open`` on the live vault and ``replacement.open`` on the
    ``.migrating`` replacement, the same caller function distinguished here by
    the database each opens. The other three
    (``_opens``, ``reads_end_to_end``, ``_row_counts_or_none``) are
    resume-only and are covered by the sibling leg below.

    KEK-master is THIS TEST's own buffer, handed to ``migrate_to_v2`` and
    never wiped by it (the caller wipes it, same as ``_unlock_v1`` does) --
    so ``verify_rollback_copy`` and the S1 ``live.open`` are checked by
    identity against it. The DEK is minted INSIDE ``migrate_to_v2`` and wiped
    in its own ``finally``, so the S2 ``replacement.open`` site is checked
    for being zeroed once ``migrate_to_v2`` returns instead.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "m4-migrate")
    kek_master = bytearray(key)
    watched = _watch_vault_open_buffers(monkeypatch)

    migrate_to_v2(vault_path, sidecar_path, kek_master)

    _assert_no_copy_was_minted(
        watched,
        expected_callers={"verify_rollback_copy", "_convert"},
        owned_buffers=(_OwnedKey(kek_master),),
        zero_check_suffixes={".migrating"},
    )


def test_resume_branch_2_passes_its_callers_keys_through_without_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``resume()`` through branch 2 (crash between S4 and S5, sound
    replacement) reaches the four M4 sites the migrate leg above does not:
    ``_opens`` (branch 1's own failed check against the still-v1 live
    database, handed the DEK), ``reads_end_to_end`` (called twice --
    ``vault.db.migrating``'s soundness and the swapped-in live vault's, both
    handed the DEK) and ``_row_counts_or_none`` (called twice -- the live v1
    database with the KEK, the replacement with the DEK).
    ``verify_rollback_copy`` is reached again too, via
    ``_ensure_rollback_copy`` finding S0's copy still usable, handed the KEK.

    Unlike ``migrate_to_v2``'s internally-minted DEK, ``resume()`` mints
    nothing itself: both the KEK and the DEK here are THIS TEST's own
    buffers, passed in and wiped by resume()'s OWN caller afterwards
    (``test_a_failed_resume_does_not_leak_the_dek`` covers that half). So
    every site below is checked by identity against one of the two --
    whichever the module handed it a copy of instead of the real thing.
    """
    vault_path, sidecar_path, _key, digests = _stalled_before_s5_with_filler(
        tmp_path, "m4-resume-branch2"
    )
    sidecar = read_v2_sidecar(sidecar_path)
    kek = kek_for(MASTER_PASSWORD, sidecar, SLOT_MASTER)
    dek = unwrap_slot(MASTER_PASSWORD, sidecar, SLOT_MASTER)

    watched = _watch_vault_open_buffers(monkeypatch)

    vault_migration.resume(vault_path, sidecar_path, kek, dek)

    # Precondition: this must genuinely have gone through branch 2's sound
    # path -- the live vault ends up holding every original row -- or the
    # call-site set below proves nothing about branch 2 specifically.
    restored = open_after_restart(vault_path, sidecar_path, MASTER_PASSWORD)
    after = row_digests(restored.connection)
    restored.close()
    assert after == digests, (
        "precondition: resume() must complete branch 2 with every row intact, "
        "or this leg is not exercising the sound-replacement path this "
        "check is measured against.\n"
        f"  expected: {digests}\n  actual:   {after}"
    )

    _assert_no_copy_was_minted(
        watched,
        expected_callers={
            "_opens",
            "reads_end_to_end",
            "_row_counts_or_none",
            "verify_rollback_copy",
        },
        owned_buffers=(_OwnedKey(kek), _OwnedKey(dek)),
        zero_check_suffixes=set(),
    )


# --------------------------------------------------------------------------- #
# FIBR-0327 — the commit points are durable, and S4 lands before S5
# --------------------------------------------------------------------------- #
@posix_only
def test_commit_points_fsync_each_directory_with_s4_before_s5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0327 — S4 and S5 are two separate ``os.replace`` calls, and each
    directory entry must reach stable storage as its own step.

    ``os.replace`` commits a rename atomically, but POSIX does not promise the
    directory ENTRY is durable. If S5's survives a power loss and S4's does not,
    the vault is left with a v1 sidecar over a DEK-keyed database -- and every
    later unlock reports that as a wrong password over a vault that is intact.

    So the assertion is about ORDER: the sidecar's directory has to be flushed
    BETWEEN the two renames, and the database's after the second. Presence alone
    would pass with both flushes bunched at the end, which is the interleaving
    the failure needs.

    ``vault_path`` and ``sidecar_path`` are injected independently on ``Vault``,
    so this vault deliberately splits them across two directories -- in one
    directory S6's own sidecar rewrite flushes it again, and that later flush
    would satisfy an assertion about S5 that the S5 code never earned.

    Directories are identified by (st_dev, st_ino) off the open descriptor rather
    than through ``/proc``, so the test says what it means wherever the flush is
    permitted at all.
    """
    db_dir = tmp_path / "db"
    sidecar_dir = tmp_path / "sidecar"
    db_dir.mkdir()
    sidecar_dir.mkdir()
    vault_path = db_dir / "vault.db"
    sidecar_path = sidecar_dir / "vault.kdf.json"
    vault, _params, key = create_v1_vault(vault_path, sidecar_path)
    _seed(vault.connection)
    vault.close()

    def dir_id(directory: Path) -> tuple[int, int]:
        st = os.stat(directory)
        return (st.st_dev, st.st_ino)

    ids = {dir_id(db_dir): "db dir", dir_id(sidecar_dir): "sidecar dir"}
    events: list[tuple[str, str]] = []
    real_replace = os.replace
    real_fsync = os.fsync

    def recording_replace(src, dst, **kwargs):  # type: ignore[no-untyped-def]
        events.append(("replace", Path(dst).name))
        return real_replace(src, dst, **kwargs)

    def recording_fsync(fd):  # type: ignore[no-untyped-def]
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) in ids:
            events.append(("fsync_dir", ids[(st.st_dev, st.st_ino)]))
        return real_fsync(fd)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "replace", recording_replace)
        scoped.setattr(os, "fsync", recording_fsync)
        migrate_to_v2(vault_path, sidecar_path, bytearray(key))

    s4 = events.index(("replace", sidecar_path.name))
    s5 = events.index(("replace", vault_path.name))

    assert s4 < s5, (
        "the migration is expected to replace the sidecar (S4) before the "
        f"database (S5).\n  actual event order: {events}"
    )
    assert any(
        s4 < i < s5
        for i, event in enumerate(events)
        if event == ("fsync_dir", "sidecar dir")
    ), (
        "FIBR-0327: S4's rename must be flushed to its directory BEFORE S5 "
        "renames the database over it. Without that a crash can leave a v1 "
        "sidecar over a DEK-keyed database, which reads as a wrong password.\n"
        f"  expected: a sidecar-directory fsync at an index between {s4} and {s5}\n"
        f"  actual event order: {events}"
    )
    assert any(
        i > s5 for i, event in enumerate(events) if event == ("fsync_dir", "db dir")
    ), (
        "FIBR-0327: S5's rename must be flushed to ITS directory too, or a crash "
        "reverts the migrated database while the v2 sidecar stands. Nothing later "
        "in the migration touches this directory, so only S5 can satisfy it.\n"
        f"  expected: a db-directory fsync after index {s5}\n"
        f"  actual event order: {events}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 L2 — the failure handler's own probe can raise
# --------------------------------------------------------------------------- #
def test_the_derived_key_is_wiped_when_the_post_failure_probe_itself_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_unlock_v1``'s handler asks ``sidecar_version`` which side of § 13.2's
    S4 the failure landed on. That call reads and parses the sidecar, so it
    raises on one that has become unreadable -- one of the states a failed
    migration can leave, and the same read the handler is there to make sense
    of. Every other exit from ``_unlock_v1`` wipes the derived key first; this
    one propagated with the key still set.
    """
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "probe-raises")

    at_handover: list[bytearray] = []

    def unreadable(_path: Path) -> int:
        raise KdfPolicyError("sidecar unreadable or not JSON")

    def capture_then_fail(
        _vault: Path, _sidecar: Path, key_buf: bytearray, **_kw: Any
    ) -> None:
        at_handover.append(key_buf)
        # The sidecar goes unreadable at the instant the migration fails, so the
        # handler's probe raises rather than answering. Installed here rather
        # than up front because ``complete_unlock`` reads the version first, and
        # a probe that fails THERE never reaches the branch under test.
        monkeypatch.setattr(auth_module, "sidecar_version", unreadable)
        raise OSError(errno.EIO, "the migration failed")

    monkeypatch.setattr(vault_migration, "migrate_to_v2", capture_then_fail)

    service = AuthService(vault_path, sidecar_path)
    with pytest.raises(KdfPolicyError):
        service.unlock(bytearray(MASTER_PASSWORD))

    assert at_handover, (
        "precondition: the migration must have been reached and handed the "
        "derived key, or this leg asserts nothing."
    )
    held = at_handover[0]
    assert bytes(held) == bytes(len(held)), (
        "security-model INV-3: _unlock_v1 propagated out of its own failure "
        "handler with the derived key still in memory.\n"
        "  expected: the key buffer zeroed before the exception escapes\n"
        f"  actual:   {len(held)} bytes still set"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 L3 — the rollback copy's WAL half reaches disk too
# --------------------------------------------------------------------------- #
def test_the_wal_of_the_rollback_copy_is_fsynced_like_its_database_half(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S0 fsyncs the database and sidecar halves of the ``.pre-v2`` copy and
    left the ``-wal`` it copies beside them unflushed. A ``-wal`` holds the
    frames no checkpoint has folded in yet -- which is exactly why the copy
    takes one -- so a crash between S0 and S4 could leave a rollback copy that
    opens and is missing the user's most recent rows. The same loss H4
    describes, on the last-resort route.
    """
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "wal-fsync")

    # A checkpoint-outstanding vault: the state the copy's WAL handling is for.
    for suffix in ("-wal", "-shm"):
        _suffixed(vault_path, suffix).write_bytes(b"frames the copy must not lose")

    real_fsync, real_replace = os.fsync, os.replace
    events: list[tuple[str, int, str]] = []

    def recording_fsync(fd: int) -> None:
        events.append(("fsync", os.fstat(fd).st_ino, ""))
        real_fsync(fd)

    def recording_replace(src: Any, dst: Any) -> None:
        events.append(("replace", os.stat(src).st_ino, Path(dst).name))
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    monkeypatch.setattr(os, "replace", recording_replace)

    copy_db, _copy_sidecar = write_rollback_copy(vault_path, sidecar_path)

    copied_wal = _suffixed(copy_db, "-wal")
    assert copied_wal.exists(), (
        "precondition: the -wal must have been copied at all, or this leg "
        "asserts nothing about flushing it."
    )
    # -shm is deliberately not asserted: SQLite rebuilds it, so it carries no
    # rows and its durability buys nothing. The bytes are flushed under the
    # temp name the copy is written through, before it is renamed into place
    # (FIBR-0499), so the flush is matched to the rename by inode.
    renamed = [e for e in events if e[0] == "replace" and e[2] == copied_wal.name]
    assert renamed, f"precondition: the -wal copy was renamed into place: {events}"
    inode = renamed[0][1]
    flushed = events[: events.index(renamed[0])]
    assert ("fsync", inode, "") in flushed, (
        "INV-13: the rollback copy's -wal reached disk unflushed while its "
        "database half was fsynced, so a copy that opens can still be missing "
        "recent rows.\n"
        f"  expected: {copied_wal.name}'s temp file fsynced before its rename\n"
        f"  actual:   {events}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0313 L12 — a row-count mismatch names tables, never counts
# --------------------------------------------------------------------------- #
def test_a_row_count_mismatch_keeps_the_counts_out_of_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """S2's refusal message reaches ``_unlock_v1``'s ``log.exception``, so the
    per-table counts it carried were written to the plaintext log beside the
    encrypted vault -- how many accounts and transactions this household has.
    security-model INV-9 says the log records no decrypted data.

    The message must still say WHICH check failed, so the table names stay.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "counts-quiet")

    real_counts = vault_migration.row_counts
    reads: list[dict[str, int]] = []

    def drifting(conn: Any) -> dict[str, int]:
        counts = dict(real_counts(conn))
        if reads:  # the replacement's read, after export_to
            counts["transactions"] = counts.get("transactions", 0) + 4242
        reads.append(counts)
        return counts

    monkeypatch.setattr(vault_migration, "row_counts", drifting)

    with caplog.at_level("ERROR"), pytest.raises(VaultStateError) as excinfo:
        migrate_to_v2(vault_path, sidecar_path, bytearray(key))

    message = str(excinfo.value)
    assert "transactions" in message, (
        "the refusal must still name the table that disagreed, or it says "
        "nothing anyone can act on.\n"
        f"  actual:   {message!r}"
    )
    leaked = _counts_in(message, *(n for counts in reads for n in counts.values()))
    assert not leaked, (
        "security-model INV-9: the row counts are in the refusal message, and "
        "that message is logged by _unlock_v1's log.exception -- so they reach "
        "the plaintext log beside the encrypted vault.\n"
        "  expected: table names only, no counts\n"
        f"  actual:   {message!r}"
    )


def test_the_resume_row_compare_logs_table_names_not_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """FIBR-0313 L12, the second site — § 13.3 branch 2's row compare wrote the
    same per-table counts straight into the log, where S2's reached it through
    an exception. Found by mutation_probe: reverting this one alone survived,
    so the S2 leg above was not covering it.

    The two collaborators are stubbed deliberately: what is under test is the
    message this branch builds when the counts disagree, not the checks that
    decide they do.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "resume-counts")
    migrating = _suffixed(vault_path, MIGRATING_SUFFIX)

    monkeypatch.setattr(vault_migration, "reads_end_to_end", lambda *a, **k: True)
    # accounts agrees, transactions does not -- so a message naming every table
    # would pass an "is the table named" check while still saying too much.
    answers = [
        {"transactions": 1234, "accounts": 7},
        {"transactions": 11, "accounts": 7},
    ]
    monkeypatch.setattr(
        vault_migration, "_row_counts_or_none", lambda *a, **k: answers.pop(0)
    )

    with caplog.at_level("WARNING", logger="finbreak.services.vault_migration"):
        verdict = vault_migration._replacement_verdict(
            vault_path, migrating, bytearray(key), bytearray(key), None
        )

    assert verdict is vault_migration._Replacement.UNSOUND, (
        "precondition: the compare must have found positive evidence of lost "
        "rows, or the branch that logs never ran."
    )
    ours = [r for r in caplog.records if r.name == "finbreak.services.vault_migration"]
    assert ours, "precondition: the refusal must have logged something."
    line = ours[-1].getMessage()
    assert "transactions" in line and "accounts" not in line, (
        "the warning must name the table that disagreed, and only that one.\n"
        f"  actual:   {line!r}"
    )
    assert not _counts_in(line, 1234, 11, 7), (
        "security-model INV-9: the row counts went into the plaintext log.\n"
        "  expected: table names only\n"
        f"  actual:   {line!r}"
    )


def test_only_the_master_slot_enters_the_resume_ladder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0337 M1 -- ``resume``'s ``kek_master`` took whichever slot's KEK.

    ``_unlock_through_slot`` runs the ladder whenever the sidecar says
    ``migration_pending``, and hands it the KEK of the slot it just unwrapped.
    Every branch below the first needs KEK-MASTER: branch 3 opens the live v1
    database with it, and both routes to the rollback offer gate on
    ``rollback_copy_is_usable``, which does the same. Given KEK-recovery all of
    those answer no, so the offer § 13.3 calls "the whole return on D8" is
    withheld with nothing said -- the FIBR-0313 C1 shape again.

    ``ui/unlock._offer_rollback`` already documents the guarantee that keeps
    this safe: "a migration-pending sidecar carries ``slots.master`` alone, so
    the recovery route never enters the ladder". Nothing enforced it --
    ``_write_slot`` preserves ``migration_pending`` -- so the guarantee is the
    subject here, and asserting the ladder is not entered is asserting it
    directly rather than through a proxy.

    The master leg is the control: without it a fixture that never reached the
    ladder at all would pass the recovery leg vacuously.
    """
    vault_path, sidecar_path, key, _digests = _fresh_v1_vault(tmp_path, "m1-slots")
    service = AuthService(vault_path, sidecar_path)
    service.complete_unlock(bytearray(key))
    code = generate_code()
    service.add_recovery_key(code)
    service.lock()

    # migration_pending back on, with BOTH slots present -- the state the
    # guarantee says cannot exist and no code refuses.
    pending = replace(read_sidecar_v2(sidecar_path), migration_pending=True)
    write_sidecar_v2(sidecar_path, pending)

    entered: list[str] = []
    real_resume = vault_migration.resume

    def watched(vault: Path, sidecar: Path, kek: bytearray, dek: bytearray) -> None:
        entered.append("called")
        real_resume(vault, sidecar, kek, dek)

    monkeypatch.setattr(vault_migration, "resume", watched)

    recovery_kek = kek_for(
        code_secret(code), read_v2_sidecar(sidecar_path), SLOT_RECOVERY
    )
    service.complete_recovery_unlock(bytearray(recovery_kek))
    service.lock()
    assert entered == [], (
        "the recovery route entered § 13.3's ladder, whose every branch below "
        "the first needs KEK-master -- so the pre-upgrade copy is never found "
        "and the D8 offer is withheld with nothing said.\n"
        "  expected: the ladder is entered from the master slot only\n"
        f"  actual:   entered {len(entered)} time(s)"
    )

    service.unlock(bytearray(MASTER_PASSWORD))
    assert entered == ["called"], (
        "precondition: the master route MUST reach the ladder on this "
        "fixture, or the leg above passed because nothing was pending.\n"
        f"  actual:   entered {len(entered)} time(s)"
    )


@posix_only
def test_s0_flushes_the_directories_its_copy_landed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0337 L1 — S0 fsynced each copy as a FILE and never its directory.

    A new file's bytes being durable does not make its directory entry durable.
    S1 is the first write to the live database, and INV-13 says no byte of the
    live pair moves until a verified copy exists — a copy whose entry a crash
    can still lose is not one. The same reasoning FIBR-0327 applied to S4's
    rename, one step earlier in the same sequence.

    The pair is split across two directories, because a single-directory vault
    lets one flush satisfy an assertion about the other.
    """
    db_dir = tmp_path / "db"
    sidecar_dir = tmp_path / "sidecar"
    db_dir.mkdir()
    sidecar_dir.mkdir()
    vault_path = db_dir / "vault.db"
    sidecar_path = sidecar_dir / "vault.kdf.json"
    vault, _params, _key = create_v1_vault(vault_path, sidecar_path)
    _seed(vault.connection)
    vault.close()

    def dir_id(directory: Path) -> tuple[int, int]:
        st = os.stat(directory)
        return (st.st_dev, st.st_ino)

    ids = {dir_id(db_dir): "db dir", dir_id(sidecar_dir): "sidecar dir"}
    flushed: list[str] = []
    real_fsync = os.fsync

    def recording_fsync(fd):  # type: ignore[no-untyped-def]
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) in ids:
            flushed.append(ids[(st.st_dev, st.st_ino)])
        return real_fsync(fd)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", recording_fsync)
        write_rollback_copy(vault_path, sidecar_path)

    assert set(flushed) == {"db dir", "sidecar dir"}, (
        "FIBR-0337 L1 / INV-13: S0's copy is the migration's only route back, "
        "and its directory entries were never flushed — so a crash during S1's "
        "first write to the live database can leave the copy the migration "
        "believes it took.\n"
        "  expected: both directories flushed\n"
        f"  actual:   {sorted(set(flushed))}"
    )


def test_FIBR0403_s6_flushes_the_vault_directory_before_clearing_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S6 unlinks the `.pre-v2` copy beside the VAULT, then clears the flag in
    the SIDECAR's directory, and flushed only the second. Where the two differ
    the cleared flag could reach the disk while the unlink does not, stranding
    a copy that still opens under an old password with nothing left to remove
    it -- the order § 13.2 S6 exists to prevent."""
    vault_dir, sidecar_dir = tmp_path / "db", tmp_path / "keys"
    vault_dir.mkdir()
    sidecar_dir.mkdir()
    vault_path, sidecar_path = vault_dir / "vault.db", sidecar_dir / "vault.kdf.json"
    events: list[str] = []
    monkeypatch.setattr(
        vault_migration, "fsync_dir", lambda d: events.append(f"flush {Path(d).name}")
    )
    monkeypatch.setattr(
        vault_migration,
        "write_sidecar_v2",
        lambda *_a, **_k: events.append("clear flag"),
    )

    monkeypatch.setattr(vault_migration, "replace", lambda record, **_k: record)

    vault_migration._finish(vault_path, sidecar_path, object())  # type: ignore[arg-type]

    assert "flush db" in events, events
    assert events.index("flush db") < events.index("clear flag"), events


def test_FIBR0403_migration_artefacts_names_the_temp_and_journal_files(
    tmp_path: Path,
) -> None:
    """Start-over and the post-restore prune delete what this lists. A crash
    mid-write leaves a temp file beside the rollback or migrating sidecar or a
    copied database file, and the migrating database is opened with a rollback
    journal, so any of them can survive a start-over that should leave nothing.
    A temp file's name is random (FIBR-0544); the one planted here has the
    writer's shape."""
    vault_path, sidecar_path = tmp_path / "vault.db", tmp_path / "vault.kdf.json"
    rollback_db, rollback_sidecar = vault_migration.rollback_copy_paths(
        vault_path, sidecar_path
    )
    migrating_db = vault_migration._suffixed(
        vault_path, vault_migration.MIGRATING_SUFFIX
    )
    migrating_sidecar = vault_migration._suffixed(
        sidecar_path, vault_migration.MIGRATING_SUFFIX
    )
    crashed = ".0123456789abcdef.tmp"
    temps = [
        p.with_name(p.name + crashed)
        for p in (
            rollback_sidecar,
            migrating_sidecar,
            # `_copy_owner_only`'s temp files, one per copied file (FIBR-0499).
            rollback_db,
            rollback_db.with_name(rollback_db.name + "-wal"),
            rollback_db.with_name(rollback_db.name + "-shm"),
        )
    ]
    for temp in temps:
        temp.write_bytes(b"a part-written copy")
    listed = set(vault_migration.migration_artefacts(vault_path, sidecar_path))
    for expected in (
        *temps,
        migrating_db.with_name(migrating_db.name + "-journal"),
        rollback_db.with_name(rollback_db.name + "-journal"),
    ):
        assert expected in listed, expected.name


# --------------------------------------------------------------------------- #
# FIBR-0499 — a retake that fails part-way keeps the copy it was replacing
# --------------------------------------------------------------------------- #
def test_a_copy_that_fails_part_way_leaves_the_previous_copy_intact(
    tmp_path: Path,
) -> None:
    """§ 13.3's branch-3 retake runs when the S0 copy failed its verify, and a
    disk-full error can cause that failure with the copy itself intact. The
    same full disk then fails the retake part-way. The copy used to be deleted
    before the new one was written, so that sequence lost the one good
    rollback route."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "retake")
    copy_vault, copy_sidecar = write_rollback_copy(vault_path, sidecar_path)
    before = (copy_vault.read_bytes(), copy_sidecar.read_bytes())

    def disk_full_part_way(source: Any, dest: Any, *args: Any) -> None:
        dest.write(source.read(4096))
        raise OSError(errno.ENOSPC, "No space left on device")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(vault_migration.shutil, "copyfileobj", disk_full_part_way)
        with pytest.raises(OSError) as excinfo:
            write_rollback_copy(vault_path, sidecar_path)
    assert excinfo.value.errno == errno.ENOSPC, (
        f"precondition: the copy failed on the injected error, got {excinfo.value!r}"
    )

    after = (copy_vault.read_bytes(), copy_sidecar.read_bytes())
    assert after == before, (
        "a copy that failed part-way destroyed the rollback copy it was about "
        "to replace.\n"
        f"  expected: {len(before[0])} database bytes, unchanged\n"
        f"  actual:   {len(after[0])} bytes"
    )
    leftovers = sorted(p.name for p in copy_vault.parent.glob("*.tmp"))
    assert leftovers == [], f"the failed copy left its temp file behind: {leftovers}"


# --------------------------------------------------------------------------- #
# FIBR-0544 — S6 removes the rollback copy's temp files too
# --------------------------------------------------------------------------- #
def test_FIBR0544_s6_removes_the_temp_files_of_a_crashed_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash mid-copy leaves _copy_owner_only's temp file beside the rollback
    copy. S6 removed the copy and its WAL siblings but never that temp file, so
    a part-copied vault could outlive a completed migration."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "s6tmp")

    def crash(*_args: Any) -> None:
        raise OSError(errno.EIO, "power lost before the rename")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", crash)
        patch.setattr(Path, "unlink", lambda *_a, **_k: None)  # no cleanup ran
        with pytest.raises(OSError, match="power lost"):
            write_rollback_copy(vault_path, sidecar_path)
    left = sorted(p.name for p in vault_path.parent.glob("*.tmp"))
    assert left, "precondition: the crash left a temp file"

    monkeypatch.setattr(vault_migration, "write_sidecar_v2", lambda *_a, **_k: None)
    monkeypatch.setattr(vault_migration, "replace", lambda record, **_k: record)
    vault_migration._finish(vault_path, sidecar_path, object())  # type: ignore[arg-type]

    after = sorted(p.name for p in vault_path.parent.glob("*.tmp"))
    assert after == [], f"a completed migration left the copy's temp files: {after}"


def test_FIBR0578_the_rollback_copy_takes_the_live_journal(tmp_path: Path) -> None:
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "journal")
    _suffixed(vault_path, "-journal").write_bytes(b"its crash recovery")
    copy_vault, _copy_sidecar = write_rollback_copy(vault_path, sidecar_path)
    assert _suffixed(copy_vault, "-journal").read_bytes() == b"its crash recovery"


def test_FIBR0578_each_rollback_step_is_on_disk_before_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A power cut could keep the sidecar's rename and lose the database's, which
    leaves a sidecar no password opens the database with."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "order")
    write_rollback_copy(vault_path, sidecar_path)
    events: list[str] = []
    real_replace, real_drop = os.replace, vault_migration._drop_wal_siblings

    def replace(src: Any, dst: Any) -> None:
        events.append(Path(dst).name)
        real_replace(src, dst)

    def drop(db_path: Path) -> None:
        events.append("drop")
        real_drop(db_path)

    monkeypatch.setattr(vault_migration.os, "replace", replace)
    monkeypatch.setattr(vault_migration, "_drop_wal_siblings", drop)
    monkeypatch.setattr(
        vault_migration, "fsync_dir", lambda _folder: events.append("flush")
    )
    vault_migration.restore_rollback_copy(vault_path, sidecar_path)
    assert events == ["drop", "flush", "vault.db", "flush", "vault.kdf.json", "flush"]


# --------------------------------------------------------------------------- #
# FIBR-0583 — a shortage of memory is not damage, and damage is not a shortage
# --------------------------------------------------------------------------- #
_FULL_READ_SHORT_OF_MEMORY = r"""
import sys
from pathlib import Path
from sqlcipher3 import dbapi2
from finbreak.services.vault_migration import reads_end_to_end

path, key = Path(sys.argv[1]), bytearray.fromhex(sys.argv[2])
keep = dbapi2.connect(":memory:")
answers = set()
# SQLite lets the limit go down only, so each round has less than the last.
for limit in range(800_000, 40_000, -40_000):
    keep.execute(f"PRAGMA hard_heap_limit = {limit}").fetchall()
    try:
        answers.add(str(reads_end_to_end(path, key, None)))
    except MemoryError:
        answers.add("MemoryError")
print(sorted(answers))
"""


def test_FIBR0583_an_intact_vault_never_reads_as_damaged_for_want_of_memory(
    tmp_path: Path,
) -> None:
    """The real shortage, not an injected one: ``integrity_check`` raises at some
    limits and at others answers "unable to get the page"."""
    vault, _params, key = create_v1_vault(tmp_path / "v.db", tmp_path / "v.json")
    vault.connection.executemany(
        "INSERT INTO settings(key, value) VALUES (?, ?)",
        [(f"filler-{n}", "x" * 200) for n in range(1500)],
    )
    vault.connection.commit()
    vault.close()
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _FULL_READ_SHORT_OF_MEMORY,
            str(tmp_path / "v.db"),
            key.hex(),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "['MemoryError', 'True']", (
        "a False here is the answer that offers an older copy over an intact vault"
    )


def test_FIBR0583_a_damaged_page_that_reads_as_a_shortage_is_damage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLCipher can raise a failed page as ``MemoryError``, so that error alone
    must not hide damage behind "close other programs"."""
    vault, _params, key = create_v1_vault(tmp_path / "v.db", tmp_path / "v.json")
    vault.close()
    pages = (tmp_path / "v.db").stat().st_size // _PAGE_SIZE
    with (tmp_path / "v.db").open("r+b") as handle:
        handle.seek((pages - 1) * _PAGE_SIZE + 100)
        byte = handle.read(1)
        handle.seek(-1, 1)
        handle.write(bytes([byte[0] ^ 0xFF]))

    for sql, answer in (
        ("PRAGMA integrity_check", vault_migration.reads_end_to_end),
        ("SELECT count(*)", vault_migration._row_counts_or_none),
    ):
        monkeypatch.setattr(vault_migration, "Vault", faulty_vault(sql, MemoryError()))
        assert not answer(tmp_path / "v.db", key, None)


@pytest.mark.parametrize(
    "fault",
    [
        "Tree 3 page 8: unable to get the page. error code=10",
        DatabaseError("database disk image is malformed"),
    ],
    ids=["as text", "as an error"],
)
def test_FIBR0583_a_page_the_disk_will_not_give_is_not_damage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Exception | str
) -> None:
    """A bad sector makes the page check list the page too. Read as damage, that
    deleted a finished replacement and offered an older copy over the vault."""
    vault, _params, key = create_v1_vault(tmp_path / "v.db", tmp_path / "v.json")
    vault.close()
    row = "error reading 4096 bytes from file page 8 at offset 28672"
    monkeypatch.setattr(
        vault_migration, "Vault", faulty_vault("PRAGMA integrity_check", fault, row)
    )
    with pytest.raises(OSError):
        vault_migration.reads_end_to_end(tmp_path / "v.db", key, None)


def test_FIBR0583_a_vault_another_program_holds_is_not_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup tool's lock outlasting the wait counted as a wrong key, which
    led to the offer of an older copy over an intact vault."""
    path = tmp_path / "v.db"
    vault, _params, key = create_v1_vault(path, tmp_path / "v.json")
    vault.close()
    holder = dbapi2.connect(str(path), isolation_level=None)
    holder.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(OSError, match="locked"):
            vault_migration._opens(path, key, None)
    finally:
        holder.close()
    assert vault_migration._opens(path, key, None), "precondition: it was intact"


def test_FIBR0588_a_schema_page_the_disk_will_not_give_is_not_damage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The open itself reads those pages, and SQLite calls one it cannot get
    "malformed", so the open answered with damage before any check ran."""
    vault, _params, key = create_v1_vault(tmp_path / "v.db", tmp_path / "v.json")
    vault.close()
    real = Vault._connect

    def faulty(self: Vault, *args: Any, **kwargs: Any) -> Any:
        return FaultyConnection(
            real(self, *args, **kwargs),
            "FROM sqlite_master",
            DatabaseError("database disk image is malformed"),
            "error reading 4096 bytes from file page 2 at offset 4096",
        )

    monkeypatch.setattr(Vault, "_connect", faulty)
    with pytest.raises(OSError, match="error reading"):
        Vault(tmp_path / "v.db", tmp_path / "v.json").open(key)


def test_FIBR0588_an_upgrade_a_damaged_page_stops_is_reported_as_damage(
    tmp_path: Path,
) -> None:
    """The vault opens, so the notice is all the user hears, and it named only a
    full disk or too little memory."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "damaged")
    pages = vault_path.stat().st_size // _PAGE_SIZE
    with vault_path.open("r+b") as handle:
        handle.seek((pages - 1) * _PAGE_SIZE + 100)
        byte = handle.read(1)
        handle.seek(-1, 1)
        handle.write(bytes([byte[0] ^ 0xFF]))
    service = AuthService(vault_path, sidecar_path)
    assert service.unlock(bytearray(MASTER_PASSWORD)) is True, "precondition"
    assert service.consume_migration_failure() == "damaged"
    service.lock()


def test_FIBR0588_a_locked_vault_under_a_wrong_key_is_not_damaged(
    tmp_path: Path,
) -> None:
    """Under a wrong key every page fails its check, so a lock met first was
    reported as damage."""
    path = tmp_path / "v.db"
    vault, _params, key = create_v1_vault(path, tmp_path / "v.json")
    vault.close()
    holder = dbapi2.connect(str(path), isolation_level=None)
    holder.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(OSError, match="locked"):
            Vault(path, tmp_path / "v.json").open(bytearray(32))
    finally:
        holder.close()


def test_FIBR0588_damage_in_the_upgrades_own_copy_is_not_the_vaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The notice said the vault was damaged and to restore a backup, which would
    replace a whole vault with older data."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "whole")
    real = vault_migration.fsync_file

    def spoils_the_copy(path: Path) -> None:
        real(path)
        if path == vault_migration.migrating_copy_path(vault_path):
            with path.open("r+b") as handle:
                handle.seek(-100, 2)
                byte = handle.read(1)
                handle.seek(-1, 1)
                handle.write(bytes([byte[0] ^ 0xFF]))

    monkeypatch.setattr(vault_migration, "fsync_file", spoils_the_copy)
    met: list[BaseException | None] = []
    convert = vault_migration.migrate_to_v2

    def recorded(*args: Any) -> None:
        try:
            convert(*args)
        except VaultStateError as exc:
            met.append(exc.__cause__)
            raise

    monkeypatch.setattr(vault_migration, "migrate_to_v2", recorded)
    service = AuthService(vault_path, sidecar_path)
    assert service.unlock(bytearray(MASTER_PASSWORD)) is True, "precondition"
    assert [type(cause) for cause in met] == [DamagedDatabaseError], "precondition"
    assert service.consume_migration_failure() == "machine"
    service.lock()


def test_FIBR0588_a_disk_that_refuses_the_older_key_record_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader wraps the fault, so it counted as "no copy"."""

    def refused(*_args: Any) -> None:
        raise KdfPolicyError("unreadable") from OSError(5, "Input/output error")

    monkeypatch.setattr(vault_migration, "verify_rollback_copy", refused)
    paths = (tmp_path / "v.db", tmp_path / "v.json")
    with pytest.raises(OSError, match="Input/output"):
        vault_migration.rollback_copy_is_usable(
            *paths, bytearray(32), disk_refusal_raises=True
        )
    assert not vault_migration.rollback_copy_is_usable(*paths, bytearray(32))


def test_FIBR0553_a_failed_retake_keeps_the_old_sidecar_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The branch-3 retake supplies the sidecar half itself; a write that fails
    there must leave the copy already on disk."""
    vault_path, sidecar_path, _key, _digests = _fresh_v1_vault(tmp_path, "retake-kdf")
    _copy_vault, copy_sidecar = write_rollback_copy(vault_path, sidecar_path)
    before = copy_sidecar.read_bytes()

    def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(vault_migration, "write_sidecar_json", disk_full)
    with pytest.raises(OSError, match="No space left"):
        write_rollback_copy(vault_path, sidecar_path, sidecar_payload={"new": True})

    assert copy_sidecar.read_bytes() == before
