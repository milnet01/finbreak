"""Key derivation and the plaintext sidecar (design.md "Components").

Argon2id key derivation with pinned parameters, the sidecar's reader and writer,
and the on-open validation that refuses a downgraded or malformed KDF record
(FIBR-0004 INV-2). Wrapping the vault's key is ``keywrap.py``. Parameters are
frozen from security-model.md INV-2 (a dated OWASP snapshot); do not tune.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO

from argon2.low_level import Type, hash_secret_raw

from finbreak.errors import KdfPolicyError
from finbreak.keywrap import (
    NONCE_LEN,
    SLOT_MASTER,
    WRAPPED_DEK_LEN,
    Slot,
)
from finbreak.models import (
    FORMAT_VERSION,
    KDF_COST_FIELDS,
    SIDECAR_VERSION,
    KdfParams,
)

log = logging.getLogger(__name__)

# Pinned Argon2id parameters (security-model.md INV-2). memory_cost is in KiB —
# 47104 KiB is the "46 MiB" human gloss; the API argument is 47104, not 46.
ARGON2_MEMORY_KIB = 47104
# The on-open acceptance floor, kept DISTINCT from the creation pin above so the
# pin can be raised (following an updated OWASP snapshot) to strengthen NEW
# vaults WITHOUT locking every EXISTING vault out — an existing vault records the
# older, now-below-pin memory_kib, and validate_params must still open it. Hold
# this at the minimum ever shipped; only raise it behind a re-derive migration.
# Equal to the pin today, so nothing changes until the pin is bumped.
ARGON2_MEMORY_FLOOR_KIB = 47104
ARGON2_TIME_COST = 1
ARGON2_PARALLELISM = 1
# Acceptance CEILINGS for a sidecar that arrived from outside — see
# `validate_untrusted_params`. Each sits far above any cost schedule finbreak
# would plausibly pin, so a backup written by a future build still restores,
# and far below what would exhaust the machine or hang the process.
ARGON2_MEMORY_CEILING_KIB = 1048576  # 1 GiB
ARGON2_TIME_COST_CEILING = 16
ARGON2_PARALLELISM_CEILING = 16
# What the Argon2 reference implementation can run at all (argon2.h): its
# fields are uint32, lanes stop at 2**24 - 1, and each lane needs 8 KiB.
_ARGON2_UINT32_MAX = 0xFFFFFFFF
_ARGON2_MAX_LANES = 0xFFFFFF
_ARGON2_MIN_KIB_PER_LANE = 8
KEY_LEN = 32
SALT_LEN = 16

# What a sidecar number can raise on the way to an int. OverflowError is the one
# that is NOT a ValueError subclass: json parses `1e400` as float inf, and
# int(inf) raises it, so that one literal escaped every guard here and reached a
# Qt slot from an IMPORTED .fbk. NaN is caught, which is why this was one hole
# rather than the class (FIBR-0337 M2).
_BAD_SIDECAR_NUMBER = (TypeError, ValueError, OverflowError)


def _json_int(value: Any) -> int:
    """A sidecar number, which the app writes as a JSON integer and nothing
    else. ``int()`` accepted ``true``, ``"32"`` and ``32.9``, so a hand-edited
    file passed INV-2's exact-format match (FIBR-0401). ``bool`` is an ``int``
    subclass, so the test is on the exact type."""
    if type(value) is not int:
        raise TypeError(f"expected a JSON integer, got {value!r}")
    return value


def _json_bool(value: Any) -> bool:
    """A sidecar flag. ``bool("false")`` is True, which sent an intact vault
    down the migration-resume ladder (FIBR-0401)."""
    if type(value) is not bool:
        raise TypeError(f"expected a JSON boolean, got {value!r}")
    return value


def _read_costs(record: Mapping[str, Any]) -> dict[str, Any]:
    """The cost fields out of a sidecar's JSON, each checked to be an integer."""
    return {name: _json_int(record[name]) for name in KDF_COST_FIELDS}


def _costs_of(source: KdfParams | VaultSidecar) -> dict[str, Any]:
    return {name: getattr(source, name) for name in KDF_COST_FIELDS}


# The flat fields a valid v1 sidecar must carry (models.KdfParams, with
# salt → salt_hex). A sidecar missing any of them is malformed (INV-2c).
_REQUIRED_SIDECAR_FIELDS = frozenset({"format_version", *KDF_COST_FIELDS, "salt_hex"})


# The malformed-sidecar failures beyond OSError, which both readers below
# normalise (FIBR-0310 P2). ValueError covers JSONDecodeError, the
# UnicodeDecodeError `read_text` raises on non-UTF-8 bytes, and the plain
# ValueError `json.loads` raises for an integer past CPython's 4,300-digit
# limit (FIBR-0549). RecursionError, from 200k nested brackets, is not a
# ValueError at all. MemoryError joins them for the same reason backup.py
# catches it: a huge file on a small machine is a refused sidecar, not an
# unhandled exception out of a Qt slot (FIBR-0212).
#
# It matters beyond a tidy error type: this path is reachable from an IMPORTED
# .fbk, so the bytes are not necessarily the user's own.
_MALFORMED_SIDECAR = (
    OSError,
    ValueError,
    RecursionError,
    MemoryError,
)


def derive_key(password: bytearray, salt: bytes, params: KdfParams) -> bytearray:
    """Derive the vault's 32-byte raw key with Argon2id.

    Always passed by keyword: the low-level signature puts ``time_cost`` before
    ``memory_cost``, so positional args would silently transpose them. The
    immutable ``bytes`` result is copied into a wipeable ``bytearray``.

    ``bytes(password)`` makes an immutable copy the C binding requires; it can't
    be wiped and lingers until GC — an accepted best-effort gap (D5), the same
    one flagged on the raw-key hex ``str`` in ``vault._connect``.

    ``password`` stays the CALLER's: this function copies it and never writes to
    it, so wiping it is the caller's job. Build it under a name rather than
    inline in the call, or there is nothing left to wipe it by.
    """
    raw = hash_secret_raw(
        secret=bytes(password),
        salt=salt,
        time_cost=params.time_cost,
        memory_cost=params.memory_kib,
        parallelism=params.parallelism,
        hash_len=params.key_len,
        type=Type.ID,
    )
    return bytearray(raw)


def validate_params(params: KdfParams) -> None:
    """Enforce the strength floor and exact on-disk format, else ``KdfPolicyError``.

    The floor (memory) is directional — below is refused, at-or-above passes —
    checked against ``ARGON2_MEMORY_FLOOR_KIB``, which is deliberately SEPARATE
    from the creation pin (``ARGON2_MEMORY_KIB``) so the pin can be raised later
    to strengthen new vaults without locking out existing ones (their recorded
    ``memory_kib`` stays at-or-above the unchanged floor).
    ``time_cost`` and ``parallelism`` are floored at 1, Argon2id's own minimum,
    so a recorded 0 is refused here instead of escaping ``derive_key`` as a
    ``HashingError`` (FIBR-0341). The same holds for a record
    past what Argon2id's API accepts: a field over 32 bits, too many lanes, or
    under 8 KiB of memory per lane. Those are the algorithm's limits, not a
    cost policy, and a record inside them may still be too costly to run. No
    cost ceiling, as for memory: an inflated cost is bounded at the trust
    boundary by ``validate_untrusted_params``.
    The salt exists on disk, so both its real length and the recorded
    ``salt_len`` must equal ``SALT_LEN``; the key is never on disk, so only its
    recorded ``key_len`` is checked against the constant.

    An unknown ``format_version`` is refused up front: a future/foreign layout
    must not be silently reinterpreted against this version's field meanings.
    """
    if params.format_version != FORMAT_VERSION:
        raise KdfPolicyError(
            f"unsupported sidecar format_version {params.format_version} "
            f"(expected {FORMAT_VERSION})"
        )
    if params.key_len != KEY_LEN:
        raise KdfPolicyError(f"key_len must be {KEY_LEN}, got {params.key_len}")
    if len(params.salt) != SALT_LEN or params.salt_len != len(params.salt):
        raise KdfPolicyError(
            f"salt must be {SALT_LEN} bytes with a matching salt_len; "
            f"got len={len(params.salt)} salt_len={params.salt_len}"
        )
    if params.memory_kib < ARGON2_MEMORY_FLOOR_KIB:
        raise KdfPolicyError(
            f"memory_kib {params.memory_kib} is below the floor "
            f"{ARGON2_MEMORY_FLOOR_KIB}"
        )
    for name in ("time_cost", "parallelism"):
        value = getattr(params, name)
        if value < 1:
            raise KdfPolicyError(f"{name} {value} is below Argon2id's minimum of 1")
    # What Argon2id's API accepts, which is not a cost ceiling: past these it
    # raises HashingError or OverflowError, so such a damaged record reads as
    # damaged. A record inside them can still be more than this machine can
    # run: a failed allocation still raises HashingError from derive_key (the
    # unlock, restore and verify screens report it as short of memory), and a
    # huge time_cost just runs long. Only validate_untrusted_params bounds those
    # (INV-2).
    for name in ("memory_kib", "time_cost"):
        value = getattr(params, name)
        if value > _ARGON2_UINT32_MAX:
            raise KdfPolicyError(f"{name} {value} is past Argon2id's 32-bit limit")
    if params.parallelism > _ARGON2_MAX_LANES:
        raise KdfPolicyError(
            f"parallelism {params.parallelism} is past Argon2id's maximum of "
            f"{_ARGON2_MAX_LANES}"
        )
    if params.memory_kib < _ARGON2_MIN_KIB_PER_LANE * params.parallelism:
        raise KdfPolicyError(
            f"memory_kib {params.memory_kib} is below Argon2id's "
            f"{_ARGON2_MIN_KIB_PER_LANE} KiB per lane for parallelism "
            f"{params.parallelism}"
        )


def validate_untrusted_params(params: KdfParams) -> None:
    """Bound the Argon2 cost record of a sidecar that came from OUTSIDE.

    `validate_params` is deliberately one-sided — a floor and no ceiling
    (security-model.md INV-2) — because a ceiling there would bind every
    existing vault and could lock one out. That leaves an inflated recorded
    cost unchecked, and THIS is what bounds it: a `.fbk` a stranger crafted is
    parsed and derived from before any authentication, so its numbers are
    bounded where they enter rather than where every vault is read.
    security-model T5 named that gap as an open residual until this shipped
    and now points here (FIBR-0327).

    Two vectors, and neither needs the other: `memory_kib` forces an arbitrarily
    large allocation, and `time_cost` an arbitrarily long derivation needing no
    memory at all. Below Argon2id's own minimum of 1, `argon2-cffi` raises
    `HashingError`, which restore and verify report as short of memory — so the
    low side is refused here too, as `KdfPolicyError`.

    Call this IN ADDITION to `validate_params`, at the trust boundary only.
    """
    if params.memory_kib > ARGON2_MEMORY_CEILING_KIB:
        raise KdfPolicyError(
            f"memory_kib {params.memory_kib} is above the accepted ceiling "
            f"{ARGON2_MEMORY_CEILING_KIB}"
        )
    if not 1 <= params.time_cost <= ARGON2_TIME_COST_CEILING:
        raise KdfPolicyError(
            f"time_cost {params.time_cost} is outside the accepted range "
            f"1..{ARGON2_TIME_COST_CEILING}"
        )
    if not 1 <= params.parallelism <= ARGON2_PARALLELISM_CEILING:
        raise KdfPolicyError(
            f"parallelism {params.parallelism} is outside the accepted range "
            f"1..{ARGON2_PARALLELISM_CEILING}"
        )


def load_and_validate_params(sidecar_path: Path) -> KdfParams:
    """Read the plaintext sidecar into a validated ``KdfParams``.

    Every malformed-input path — unreadable, non-UTF-8, non-JSON, nested past
    the recursion limit, too large for this machine, wrong shape, missing
    field, bad hex — is normalised to ``KdfPolicyError`` so callers assert one
    failure type, never a bare ``JSONDecodeError`` / ``KeyError`` (INV-2c). The
    set is ``_MALFORMED_SIDECAR``; three of those were escaping it until
    FIBR-0310 P2, and this file is reachable from an imported ``.fbk``.

    Dispatches on the sidecar's shape (FIBR-0019 § 4.4). A **v2** file yields
    the ``master`` slot's params — the KDF record the password route derives
    under, which is what every existing caller means by "this vault's params".
    A **v1** file takes the flat path below, unchanged: it is the on-disk shape
    of every vault in the field and § 13's only migration source.
    """
    if sidecar_version(sidecar_path) == SIDECAR_VERSION:
        return read_sidecar_v2(sidecar_path).params_for(SLOT_MASTER)

    data = _read_json(sidecar_path)
    if not _REQUIRED_SIDECAR_FIELDS <= data.keys():
        raise KdfPolicyError("sidecar is missing one or more required KDF fields")

    try:
        params = KdfParams(
            format_version=_json_int(data["format_version"]),
            **_read_costs(data),
            salt=bytes.fromhex(data["salt_hex"]),
        )
    except _BAD_SIDECAR_NUMBER as exc:
        raise KdfPolicyError(f"sidecar field has a bad value: {exc}") from exc

    validate_params(params)
    return params


# --------------------------------------------------------------------------- #
# The version-2 slots sidecar (FIBR-0019 § 4.4)
# --------------------------------------------------------------------------- #
# The `kdf` group's fields — the Argon2id cost parameters SHARED by every slot,
# so neither route is cheaper to attack than the other — and the per-slot
# record's, each slot carrying its own salt and its own wrapped copy of the DEK.
_V2_KDF_FIELDS = frozenset(KDF_COST_FIELDS)
_V2_SLOT_FIELDS = frozenset({"salt_hex", "nonce_hex", "wrapped_dek_hex"})

# The two optional top-level fields, and they have different lifetimes:
# `migration_pending` is written at § 13.2's S3 and removed at S6, while
# `cipher_compatibility` is written at S3 and STAYS. It is carried by every
# vault whose database was written at an EXPLICIT cipher level — a migrated one
# (§ 13.2) and a restored one, whose database comes from `export_to` — and never
# by one created fresh, which is written and opened at LIVE_VAULT_CIPHER_COMPAT
# without recording it (INV-14). Neither may be rejected as
# a foreign key: a loader that refused an unrecognised v2 field would refuse the
# resume sidecar on the next open and take § 13.3's resume down with it.
MIGRATION_PENDING_FIELD = "migration_pending"
CIPHER_COMPATIBILITY_FIELD = "cipher_compatibility"

# The top-level keys this version RECOGNISES — never the ones it allows. An
# unrecognised key, at this level or inside `kdf` or a slot, is carried back out
# verbatim on the next write. Tolerating one on read was never enough on its
# own: every writer is read-modify-write, so a field this build does not know
# about was being deleted the first time an older build touched the sidecar
# (FIBR-0313 M9). § 4.1 expects the format to grow.
_V2_TOP_FIELDS = frozenset(
    {
        "sidecar_version",
        "kdf",
        "slots",
        MIGRATION_PENDING_FIELD,
        CIPHER_COMPATIBILITY_FIELD,
    }
)


@dataclass(frozen=True)
class SlotRecord:
    """One slot as it sits on disk: its own salt, plus the wrapped DEK."""

    salt: bytes
    nonce: bytes
    wrapped_dek: bytes
    #: Fields of this slot that this build does not recognise, kept verbatim so
    #: a write does not delete them. Empty for every slot this build creates.
    extra: dict[str, object] = field(default_factory=dict)
    #: An OPTIONAL slot too damaged to parse at all (odd-length hex, a missing
    #: field, not an object) is carried as the record found on disk, with empty
    #: bytes above so its own route refuses it — and written back unchanged
    #: rather than pruned (audit 2026-09-27 row 25; FIBR-0310 R5).
    damaged: bool = False
    raw: object = None

    @property
    def wrapped(self) -> Slot:
        """The ciphertext half, in the shape ``keywrap.unwrap_dek`` consumes."""
        return Slot(nonce=self.nonce, wrapped_dek=self.wrapped_dek)

    @classmethod
    def from_wrap(cls, salt: bytes, slot: Slot) -> SlotRecord:
        return cls(salt=salt, nonce=slot.nonce, wrapped_dek=slot.wrapped_dek)

    def to_dict(self) -> object:
        if self.damaged:
            return self.raw
        # Unrecognised fields first, so a stray key colliding with one this
        # build owns loses to the real value rather than overwriting it.
        return {
            **self.extra,
            "salt_hex": self.salt.hex(),
            "nonce_hex": self.nonce.hex(),
            "wrapped_dek_hex": self.wrapped_dek.hex(),
        }


@dataclass(frozen=True)
class VaultSidecar:
    """A parsed v2 sidecar — the cost parameters, the slots, and the two
    migration-only fields (§ 4.4).

    ``memory_kib`` and friends record the parameters the slots were actually
    derived under, **not necessarily today's pin**: a migrated vault carries the
    v1 vault's own recorded costs (§ 13.1), which is what lets
    ``validate_params``' directional floor keep opening it after the pin is
    raised. A migrated vault is exactly as strong as it was, and no stronger.
    """

    memory_kib: int
    time_cost: int
    parallelism: int
    key_len: int
    salt_len: int
    slots: dict[str, SlotRecord]
    migration_pending: bool = False
    cipher_compatibility: int | None = None
    #: Top-level and `kdf`-group keys this build does not recognise, kept
    #: verbatim across a read-modify-write. Both are empty for a vault this
    #: build creates, which is what keeps INV-4's exact field-set pin true.
    extra: dict[str, object] = field(default_factory=dict)
    kdf_extra: dict[str, object] = field(default_factory=dict)

    def params_for(self, slot: str) -> KdfParams:
        """The per-slot ``KdfParams`` — the shared costs plus THAT slot's salt.

        ``format_version`` is always ``FORMAT_VERSION`` (1), the params-record
        version, and never the sidecar's 2: ``validate_params``' first check is
        ``format_version != FORMAT_VERSION``, so building one from the file's
        own version would refuse every v2 vault — which is exactly why § 4.4
        gives the sidecar its own ``sidecar_version`` field name.
        """
        return self.params_with_salt(self.slots[slot].salt)

    def params_with_salt(self, salt: bytes) -> KdfParams:
        """The shared costs against an arbitrary salt — what a NEW slot derives
        under, so an added slot inherits this vault's schedule exactly."""
        return KdfParams(
            format_version=FORMAT_VERSION,
            **_costs_of(self),
            salt=salt,
        )

    def with_slot(self, name: str, record: SlotRecord) -> VaultSidecar:
        """A copy carrying ``record`` at ``name`` — add or replace, never mutate."""
        return replace(self, slots={**self.slots, name: record})

    def without_slot(self, name: str) -> VaultSidecar:
        return replace(self, slots={k: v for k, v in self.slots.items() if k != name})

    def to_dict(self) -> dict[str, object]:
        # Unrecognised keys first at both levels, so one colliding with a name
        # this build owns loses to the real value rather than overwriting it.
        payload: dict[str, object] = dict(self.extra)
        payload.update(
            {
                "sidecar_version": SIDECAR_VERSION,
                "kdf": {**self.kdf_extra, **_costs_of(self)},
                "slots": {name: rec.to_dict() for name, rec in self.slots.items()},
            }
        )
        # Written only when true / set, so a freshly created vault carries
        # exactly the three top-level keys INV-4 pins.
        if self.migration_pending:
            payload[MIGRATION_PENDING_FIELD] = True
        if self.cipher_compatibility is not None:
            payload[CIPHER_COMPATIBILITY_FIELD] = self.cipher_compatibility
        return payload


def new_sidecar(params: KdfParams, slots: dict[str, SlotRecord]) -> VaultSidecar:
    """A v2 sidecar taking its shared costs from ``params`` (whose own salt is
    ignored — a salt belongs to a slot, never to the ``kdf`` group)."""
    return VaultSidecar(**_costs_of(params), slots=slots)


def fsync_dir(directory: Path) -> None:
    """Flush ``directory``'s own entries, so a rename into it is durable.

    ``os.replace`` commits the rename, but POSIX does not guarantee the directory
    ENTRY it creates reaches stable storage. A power loss just after an atomic
    write can therefore revert it, on files whose whole point is surviving one.

    Best-effort, deliberately: a directory fsync is not portable (Windows refuses
    it outright, and some filesystems do too), and failing an otherwise complete
    write over it would be worse than the gap it closes.

    ``O_RDONLY``, unlike :func:`fsync_file` -- a directory cannot be opened for
    writing, which is exactly why this one degrades where that raises.

    Lives here rather than in either service because both of them, plus
    ``write_sidecar_json`` below, need it (coding.md § 1.3).
    """
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        log.debug("directory fsync unsupported here; the rename is not flushed")
    finally:
        os.close(fd)


def fsync_file(path: Path) -> None:
    """Flush ``path``'s contents to stable storage. Raises if it cannot.

    A file that cannot be flushed is a vault with no guarantee it survives the
    next power loss, so unlike :func:`fsync_dir` this does not degrade.

    ``O_RDWR``: Windows refuses to flush a read-only descriptor, with
    ``OSError(9, 'Bad file descriptor')`` (measured on windows-latest / CPython
    3.12.10, 2026-08-25).

    ``O_BINARY``: without it Windows opens the file as text, and a read-and-write
    text open removes a last byte of 0x1A. An encrypted database ends in a random byte,
    so 1 in 256 lost it and failed its last page (measured 2026-12-23, FIBR-0594).
    """
    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# The waits between tries, about a second in all. None off Windows, where a file
# somebody has open can still be replaced.
_REPLACE_WAITS = (0.02, 0.05, 0.1, 0.2, 0.3, 0.4) if os.name == "nt" else ()


def replace_file(src: Path, dst: Path) -> None:
    """``os.replace``, trying again for about a second on Windows.

    Windows refuses the rename while another program holds either file, as a virus
    scanner or an indexer does for a moment after a write (FIBR-0595). A refused
    rename changes nothing, so trying again is safe. A file held for longer still
    raises ``PermissionError``.
    """
    for wait in _REPLACE_WAITS:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(src, dst)


_TEMP_SUFFIX = ".tmp"
_TEMP_TOKEN_BYTES = 8


def temp_files_of(dest: Path) -> list[Path]:
    """The temp files :func:`replace_owner_only` left beside ``dest``, if any.

    A crash between its open and its rename leaves one, under a random name.
    Builds up to 1.1.0 used the fixed ``<dest name>.tmp`` instead, which this
    takes too. The match is exact, ``<dest name>[.<16 hex digits>].tmp``, so a
    sibling whose name only starts with ``dest``'s (``vault.kdf.json.pre-v2``)
    is never taken for one.
    """
    pattern = re.compile(
        re.escape(dest.name)
        + rf"(\.[0-9a-f]{{{2 * _TEMP_TOKEN_BYTES}}})?"
        + re.escape(_TEMP_SUFFIX)
    )
    try:
        names = os.listdir(dest.parent)
    except OSError:
        return []
    return sorted(dest.parent / name for name in names if pattern.fullmatch(name))


def replace_owner_only(dest: Path, fill: Callable[[BinaryIO], object]) -> None:
    """Replace ``dest`` whole with what ``fill`` writes, owner-only, or leave it.

    ``fill`` writes into a temp file beside ``dest``, which is flushed to disk
    and then renamed over it, so a failure part-way leaves ``dest`` as it was
    and removes the temp file.

    Each call gets its own temp file under a random name, opened
    ``O_CREAT | O_EXCL | O_NOFOLLOW`` at ``0o600``. So two writers at once never
    write into one file (FIBR-0544), a file or symlink already at the name is
    refused rather than reused or followed, and the bytes are owner-only from
    the first one (coding.md § 7). ``O_NOFOLLOW`` is absent on Windows, where
    ``getattr`` makes it a no-op.

    A crash's temp file is never reused, so a write that lands removes any left
    beside ``dest``: an old sidecar's can hold a wrap under a password the user
    has since changed. A second writer at that moment loses its temp file and
    fails instead of landing; two copies at once is not a supported case
    (``single_instance``). The removal is best-effort, as Windows refuses to
    delete a file another process holds open.

    The rename is durable only once ``dest``'s directory is flushed, which is
    the caller's to do (:func:`fsync_dir`).
    """
    tmp = dest.with_name(
        f"{dest.name}.{secrets.token_hex(_TEMP_TOKEN_BYTES)}{_TEMP_SUFFIX}"
    )
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        handle = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)  # fdopen never took it over
        tmp.unlink(missing_ok=True)
        raise
    try:
        with handle:
            fill(handle)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    for leftover in temp_files_of(dest):
        with contextlib.suppress(OSError):
            leftover.unlink(missing_ok=True)


def write_sidecar_json(sidecar_path: Path, payload: Mapping[str, object]) -> None:
    """Atomically write the plaintext sidecar as owner-only (coding.md § 7).

    The one writer for both shapes — ``Vault._write_sidecar``'s flat v1 record
    and the v2 slots object — so the durability and permission posture cannot
    drift between them.
    """
    data = json.dumps(payload, indent=2).encode("utf-8")
    replace_owner_only(sidecar_path, lambda handle: handle.write(data))
    # The rename itself is atomic, but its directory entry is not durable until
    # the parent is flushed -- without this a crash can silently revert a new
    # master password or recovery key back to the old sidecar (FIBR-0327).
    fsync_dir(sidecar_path.parent)


def write_sidecar_v2(sidecar_path: Path, sidecar: VaultSidecar) -> None:
    write_sidecar_json(sidecar_path, sidecar.to_dict())


def _read_json(sidecar_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(sidecar_path.read_text())
    except _MALFORMED_SIDECAR as exc:
        raise KdfPolicyError(f"sidecar unreadable or not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise KdfPolicyError("sidecar is not a JSON object")
    return data


def sidecar_version(sidecar_path: Path) -> int:
    """``2`` for the slots shape, ``1`` for today's flat one.

    Dispatch is on the PRESENCE of ``sidecar_version``: absent means the v1
    shape every vault in the field is written in, which is § 13's only
    migration source. A v2-only loader would reject all of them, and the
    migration could then never run — it needs the v1 vault *open* to copy it.
    """
    return _version_of(_read_json(sidecar_path))


def _version_of(data: dict[str, Any]) -> int:
    """:func:`sidecar_version`'s answer, from an ALREADY-parsed sidecar.

    Split out so a caller holding the parsed dict does not re-read and re-parse
    the file to ask its version — ``read_sidecar_v2`` did exactly that, so every
    v2 sidecar was read twice, and three times through ``auth.read_sidecar``
    (FIBR-0313 L16). One implementation, so the two entry points cannot drift.
    """
    if "sidecar_version" not in data:
        return 1
    try:
        version = _json_int(data["sidecar_version"])
    except _BAD_SIDECAR_NUMBER as exc:
        raise KdfPolicyError(f"sidecar_version is not an integer: {exc}") from exc
    if version != SIDECAR_VERSION:
        raise KdfPolicyError(
            f"unsupported sidecar_version {version} (expected {SIDECAR_VERSION})"
        )
    return version


def _validate_slot_lengths(name: str, record: SlotRecord) -> None:
    """§ 4.4's fixed sizes for the ciphertext half — the salt is validate_params'.

    Without this the loader hands a malformed record to ``unwrap_dek``, which
    fails closed with the one undifferentiated error it gives everything — and
    the unlock path reports that as an ordinary failed attempt. So a damaged
    key record told the user to check a password that was right, and charged
    the § 6 throttle for it (FIBR-0307 finding 9).

    **A length is not an oracle**, which is why the check belongs here and not
    beside the unwrap. It is public: the sidecar is plaintext, so anyone who
    can read the file can measure both fields without any credential. And this
    runs before a password is derived at all. ``unwrap_dek`` still answers
    everything it sees with one error, because the causes it can distinguish
    ARE secret-dependent.
    """
    if len(record.nonce) != NONCE_LEN:
        raise KdfPolicyError(
            f"slot {name!r} has a {len(record.nonce)}-byte nonce, expected {NONCE_LEN}"
        )
    if len(record.wrapped_dek) != WRAPPED_DEK_LEN:
        raise KdfPolicyError(
            f"slot {name!r} has a {len(record.wrapped_dek)}-byte wrapped DEK, "
            f"expected {WRAPPED_DEK_LEN}"
        )


def validate_slot(sidecar: VaultSidecar, name: str) -> None:
    """§ 4.4's per-slot checks for one slot: its ciphertext lengths and the
    cost record its own salt gives.

    Public because the route that uses an OPTIONAL slot has to run it itself:
    :func:`read_sidecar_v2` hard-fails on `master` alone, so a damaged
    `recovery` slot loads (FIBR-0310 R5) and the recovery route is what has to
    refuse it — with FIBR-0307 finding 9's distinct "the record is damaged"
    rather than the throttled "wrong credential" an unwrap would give.
    """
    _validate_slot_lengths(name, sidecar.slots[name])
    validate_params(sidecar.params_for(name))


def _parse_slot(name: str, record: object) -> SlotRecord:
    """One slot record as read from disk, else an exception naming the damage."""
    if not isinstance(record, dict) or not _V2_SLOT_FIELDS <= record.keys():
        raise KdfPolicyError(f"slot {name!r} is missing a required field")
    return SlotRecord(
        salt=bytes.fromhex(record["salt_hex"]),
        nonce=bytes.fromhex(record["nonce_hex"]),
        wrapped_dek=bytes.fromhex(record["wrapped_dek_hex"]),
        extra={k: v for k, v in record.items() if k not in _V2_SLOT_FIELDS},
    )


def read_sidecar_v2(sidecar_path: Path) -> VaultSidecar:
    """Parse and validate the v2 slots sidecar, else ``KdfPolicyError``.

    Every slot is validated **individually**: the cost parameters come from the
    shared ``kdf`` group but the salt-length legs are checked against *that
    slot's* salt, so ``salt_len: 16`` beside a 4-byte ``slots.master.salt_hex``
    is rejected. Reading ``kdf`` alone would silently drop the real-salt-length
    leg ``security-model.md`` INV-2's exact-format match requires.

    The nonce and wrapped DEK are the same class of check and are
    :func:`_validate_slot_lengths`'.
    """
    data = _read_json(sidecar_path)
    # From the dict just parsed, not by re-reading the path (FIBR-0313 L16).
    if _version_of(data) != SIDECAR_VERSION:
        raise KdfPolicyError("not a version-2 sidecar")

    kdf = data.get("kdf")
    slots_raw = data.get("slots")
    if not isinstance(kdf, dict) or not _V2_KDF_FIELDS <= kdf.keys():
        raise KdfPolicyError("v2 sidecar is missing one or more `kdf` fields")
    if not isinstance(slots_raw, dict) or not slots_raw:
        raise KdfPolicyError("v2 sidecar carries no `slots`")

    slots: dict[str, SlotRecord] = {}
    for name, record in slots_raw.items():
        try:
            slots[name] = _parse_slot(name, record)
        except (KdfPolicyError, *_BAD_SIDECAR_NUMBER) as exc:
            # Structural damage gets the same per-slot tolerance as the length
            # damage below: only `master` bars the vault (audit row 25).
            if name == SLOT_MASTER:
                if isinstance(exc, KdfPolicyError):
                    raise
                raise KdfPolicyError(f"sidecar field has a bad value: {exc}") from exc
            slots[name] = SlotRecord(b"", b"", b"", damaged=True, raw=record)
    try:
        compat_raw = data.get(CIPHER_COMPATIBILITY_FIELD)
        sidecar = VaultSidecar(
            **_read_costs(kdf),
            slots=slots,
            migration_pending=_json_bool(data.get(MIGRATION_PENDING_FIELD, False)),
            cipher_compatibility=None if compat_raw is None else _json_int(compat_raw),
            extra={k: v for k, v in data.items() if k not in _V2_TOP_FIELDS},
            kdf_extra={k: v for k, v in kdf.items() if k not in _V2_KDF_FIELDS},
        )
    except _BAD_SIDECAR_NUMBER as exc:
        raise KdfPolicyError(f"sidecar field has a bad value: {exc}") from exc

    if SLOT_MASTER not in sidecar.slots:
        raise KdfPolicyError("v2 sidecar carries no `master` slot")
    for name in sidecar.slots:
        try:
            validate_slot(sidecar, name)
        except KdfPolicyError:
            # Damage in an OPTIONAL slot must not bar the routes that still
            # work. `master` is the one slot every vault has and the one every
            # other route depends on, so it hard-fails here; a damaged
            # `recovery` slot would otherwise lock a user out of their own
            # correct password because a credential they may never have used is
            # corrupt (FIBR-0310 R5).
            #
            # The record is KEPT rather than pruned. `AuthService` reads this
            # object, edits it and writes it back, so dropping the slot here
            # would silently delete the damaged one from disk the next time
            # anything touched the sidecar — turning a recoverable file into an
            # unrecoverable one. The route that USES the slot validates it
            # first, which is where FIBR-0307 finding 9's distinct error
            # belongs for an optional credential.
            if name == SLOT_MASTER:
                raise
            log.warning("sidecar slot %r is malformed; its route will refuse", name)
    return sidecar
