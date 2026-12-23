"""BackupService — encrypted backup export / restore (FIBR-0014).

The ``.fbk`` is a portable, self-contained, encrypted backup: a stdlib **zip** of
three entries — ``manifest.json`` (plaintext version integers), ``params.json``
(the KDF sidecar shape with a **fresh per-backup salt**), and ``vault.db`` (the
vault re-keyed to ``Argon2id(backup password)``, HMAC on). It is keyed by a
**separate** backup password, so a forgotten master password is recoverable with
the backup password + a *new* master password — never the old master (ADR-0003 /
security-model.md T11).

Export is synchronous on the main thread (no worker), so a blocked event loop
means the auto-lock timer cannot fire mid-export (INV-9). Every derived key and
the password buffer are wiped in a ``finally`` on all paths (INV-7).

A bare ``INV-n`` here resolves against FIBR-0014's invariant table first and the
backup feature contract (``tests/features/backup/spec.md``) otherwise — later
invariants were added to the second. Both are cited below.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import secrets
import shutil
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from argon2.exceptions import HashingError
from sqlcipher3.dbapi2 import DatabaseError

import finbreak
from finbreak.crypto import (
    KEY_LEN,
    SlotRecord,
    derive_key,
    fsync_dir,
    load_and_validate_params,
    new_sidecar,
    validate_untrusted_params,
    write_sidecar_v2,
)
from finbreak.errors import (
    BackupDamagedError,
    BackupDestinationError,
    BackupError,
    BackupMemoryError,
    BackupStorageError,
    BackupWriteError,
    InterruptedRestoreError,
    KdfPolicyError,
    SchemaVersionError,
    VaultStateError,
)
from finbreak.keywrap import SLOT_MASTER, wrap_dek
from finbreak.migrations import LATEST_SCHEMA_VERSION
from finbreak.services.auth import AuthService, _wipe
from finbreak.services.vault_migration import (
    migrating_copy_path,
    migration_artefacts,
    rollback_copy_paths,
    row_counts,
)
from finbreak.vault import (
    JOURNAL_SUFFIXES,
    OLD_COPY_STAMP_FORMAT,
    RESTORE_ASSEMBLY_PREFIX,
    SQLCIPHER_COMPAT,
    SQLCIPHER_COMPAT_ACCEPTED,
    VERIFY_STAGING_PREFIX,
    DamagedDatabaseError,
    Vault,
    disk_errno,
    is_out_of_memory,
    old_copy_sets,
    old_copy_time,
    refuse_damaged_pages,
    verify_staging_dirs,
)

log = logging.getLogger(__name__)

# The backup-password floor (mirrors the PDF-export floor, the user's policy).
# Lives here in a NON-UI module so it is not an upward import from ui/.
MIN_BACKUP_PASSWORD_LEN = 8

# The `.fbk` container-shape version — distinct from models.FORMAT_VERSION (the
# sidecar shape, also 1 today); kept separate so the two version checks can't
# conflate (INV-4).
MANIFEST_FORMAT_VERSION = 1

# INV-12 decompression-bomb caps, checked against ZipInfo.file_size BEFORE
# inflating. Tight on the JSON entries (the real bomb vector); generous on the DB
# (a large multi-year vault, well above the 16 MiB statement-import cap).
#
# MAX_BACKUP_DB_BYTES binds BOTH directions (INV-14, FIBR-0313 M1): export refuses
# a vault.db over it as well. Enforced on restore alone, it let an oversized vault
# export, report "Backup saved", and then be unrestorable on every machine.
MAX_MANIFEST_BYTES = 64 * 1024
MAX_BACKUP_DB_BYTES = 512 * 1024 * 1024

# INV-12's second half: reject a suspicious file_size/compress_size ratio. The caps
# alone are not enough, because a bomb sized to land exactly ON a cap passes them —
# measured, a ~500 KB hostile .fbk whose vault.db is deflated zeros inflates to the
# full 512 MiB in RAM, pre-login, on the restore path.
#
# ZIP_STORED closes this for files finbreak WRITES; restore reads an untrusted file
# and must not assume its own writer produced it. An honest stored entry has a ratio
# of exactly 1, and a deflated JSON manifest of a few hundred bytes stays far under
# 100 — so this rejects only what no legitimate `.fbk` looks like.
MAX_COMPRESSION_RATIO = 100

# The single test seam: invoked with (role, buffer) for each derived key — role in
# {"backup", "master", "dek", "post_move_aside"} — so a test captures the buffer
# to assert it is zeroed after the call, and may raise to inject a failure at that
# point. "dek" is FIBR-0019's: a restore mints a random DEK and wraps it under the
# new master password, so the restored vault has a key of its own (FIBR-0310 P11).
OnKey = Callable[[str, bytearray], None]

_MANIFEST_ENTRY = "manifest.json"
_PARAMS_ENTRY = "params.json"
_DB_ENTRY = "vault.db"


def _is_memory_error(exc: BaseException) -> bool:
    """True when argon2 or SQLite could not get memory (FIBR-0566)."""
    return isinstance(exc, HashingError) or is_out_of_memory(exc)


@contextmanager
def _assembly_dir(parent: Path) -> Iterator[str]:
    """The restore's assembly dir, removed on exit — best-effort. Its removal
    runs AFTER the install, inside the try that turns every OSError into
    "Restore failed ... unchanged", so a removal that failed (a handle still
    open on Windows) reported a failure over a vault that had been replaced
    (FIBR-0404). A leftover is swept by its prefix (FIBR-0337 M4)."""
    path = tempfile.mkdtemp(dir=parent, prefix=RESTORE_ASSEMBLY_PREFIX)
    try:
        yield path
    finally:
        try:
            shutil.rmtree(path)
        except OSError as exc:
            log.warning(
                "could not remove the restore assembly %s: %s",
                Path(path).name,
                exc.strerror,
            )


def _noop_on_key(role: str, buffer: bytearray) -> None:
    return None


def _fsync_file(path: Path) -> None:
    """Flush ``path``'s CONTENTS to stable storage before it is renamed into place.

    ``O_RDWR``, not ``O_RDONLY``: Windows maps ``os.fsync`` to ``_commit`` and
    thence to ``FlushFileBuffers``, which wants write access. Mirrors
    ``vault_migration._fsync``, whose docstring carries the measurement.

    Unlike ``_fsync_dir`` this RAISES rather than degrading. A directory fsync is
    genuinely unportable, so failing an otherwise complete write over it would be
    worse than the gap; a file that cannot be flushed is a vault installed with no
    guarantee it survives the next power loss, and there is no partial credit
    version of that (FIBR-0313 M2)."""
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class VerifyResult:
    """The outcome of a read-only ``verify_backup`` probe (FIBR-0033).

    ``ok`` is the headline answer. On success ``schema_version`` is the
    **as-migrated** version (``== LATEST_SCHEMA_VERSION`` — ``open`` upgrades the
    temp copy) and ``table_counts`` maps each application table to its row count;
    ``reason`` is ``None``. On failure both are ``None`` and ``reason`` is a
    **stable code** (never raw exception text) the UI maps to a translated
    message — see the reason table in the FIBR-0033 spec."""

    ok: bool
    schema_version: int | None
    table_counts: dict[str, int] | None
    reason: str | None


class BackupService:
    def __init__(self, vault: Vault, auth: AuthService):
        self._vault = vault
        self._auth = auth  # for new_params() (fresh backup / master salts)

    # -- export ---------------------------------------------------------------
    def export_backup(
        self, dest: Path, backup_password: str, *, on_key: OnKey | None = None
    ) -> None:
        """Write an encrypted ``.fbk`` backup of the unlocked vault to ``dest``.

        Derives a backup key from ``backup_password`` + a fresh salt, re-keys a
        copy of the vault to it (``Vault.export_to``), and frames it with the
        manifest + params into an atomically-written zip. Enforces
        ``MIN_BACKUP_PASSWORD_LEN`` (defence in depth, not only the UI). The backup
        key + password buffer are wiped on every path; a mid-export failure leaves
        no partial ``.fbk`` and no temp (INV-7). Refuses a ``vault.db`` over
        ``MAX_BACKUP_DB_BYTES`` rather than writing a backup restore could never
        take back (INV-14)."""
        on_key = on_key or _noop_on_key
        # The last step is `os.replace(tmp_zip, dest)`, so a destination that
        # resolves to the live pair destroys the vault this is a backup OF —
        # and on POSIX the rename succeeds under the open connection, so the app
        # writes on to a detached inode and the user finds out at the next
        # start. Restore carries the mirror guard from the other side, refusing
        # to run against an open vault for the same reason (FIBR-0337 L6).
        # `resolve` because dest comes from a file picker: a symlink or a `..`
        # reaches the same file by another name.
        # Its SQLite siblings too: the open connection owns them, and the rename
        # would replace one under it just the same (FIBR-0404).
        db = self._vault.vault_path
        live = (
            db,
            self._vault.sidecar_path,
            *(db.with_name(db.name + suffix) for suffix in JOURNAL_SUFFIXES),
        )
        if any(dest.resolve() == path.resolve() for path in live):
            raise BackupDestinationError(
                "a backup cannot be written over the vault itself"
            )
        if len(backup_password) < MIN_BACKUP_PASSWORD_LEN:
            raise ValueError(
                f"backup password must be at least {MIN_BACKUP_PASSWORD_LEN} chars"
            )
        password_buf = bytearray(backup_password, "utf-8")
        backup_key: bytearray | None = None
        # The temp zip sits beside the destination so the os.replace is a
        # same-filesystem rename, under a random `mkstemp` name (O_EXCL, 0o600):
        # a name derived from the destination can be a file the user owns, and
        # the export used to delete it (FIBR-0436). Only a temp this export
        # created is unlinked on failure, so no partial .fbk is left.
        tmp_zip: Path | None = None
        try:
            params = self._auth.new_params()  # fresh per-backup salt (INV-3)
            backup_key = derive_key(password_buf, params.salt, params)
            on_key("backup", backup_key)  # capture / inject-failure seam
            schema_version = self._vault.connection.execute(
                "SELECT version FROM schema_version"
            ).fetchone()[0]
            manifest = {
                "format_version": MANIFEST_FORMAT_VERSION,
                "app_version": finbreak.__version__,
                "schema_version": schema_version,
                "sqlcipher_compat": SQLCIPHER_COMPAT,
            }
            # The intermediate backup DB (already AES-encrypted, backup-keyed) is
            # staged beside dest, not in the system temp dir: it runs to the
            # restore cap, /tmp is RAM on a tmpfs host, and a full one read as
            # "choose another location" (FIBR-0404). TemporaryDirectory removes
            # it on exit.
            with tempfile.TemporaryDirectory(
                dir=dest.parent, prefix=".finbreak-backup-"
            ) as td:
                tmp_db = Path(td) / _DB_ENTRY
                self._vault.export_to(tmp_db, backup_key)
                # Refuse what restore could never take back (INV-14, FIBR-0313 M1).
                # `_read_capped` rejects on `file_size > MAX_BACKUP_DB_BYTES`, and
                # `vault.db` is stored ZIP_STORED, so this file's size IS the
                # `file_size` restore will measure — `>`, never `>=`, keeps the two
                # ends symmetric. Here is the only point where the user still HAS
                # the vault: past it, an over-cap `.fbk` reports success and is
                # unrestorable everywhere.
                db_bytes = tmp_db.stat().st_size
                if db_bytes > MAX_BACKUP_DB_BYTES:
                    raise BackupError(
                        f"vault is too large to back up: {db_bytes} bytes exceeds "
                        f"the {MAX_BACKUP_DB_BYTES}-byte restore cap"
                    )
                fd, tmp_name = tempfile.mkstemp(
                    dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp"
                )
                staged = tmp_zip = Path(tmp_name)
                self._write_fbk(fd, manifest, params.to_sidecar_dict(), tmp_db)
            os.replace(staged, dest)
            fsync_dir(dest.parent)
            log.info("backup exported")
        except BaseException as exc:
            if tmp_zip is not None:
                tmp_zip.unlink(missing_ok=True)
            if _is_memory_error(exc):
                raise BackupMemoryError(str(exc)) from exc
            raise
        finally:
            _wipe(backup_key)
            _wipe(password_buf)

    # -- restore --------------------------------------------------------------
    def restore_backup(
        self,
        src: Path,
        backup_password: str,
        new_master_password: str,
        *,
        on_key: OnKey | None = None,
    ) -> None:
        """Restore an encrypted ``.fbk``, replacing the current vault with one keyed
        by ``new_master_password`` — recovering the data with only the backup
        password + a new master, never the old master (INV-3).

        Reads the three fixed entries safely (INV-12), re-validates the backup's
        KDF params against the pinned floor before deriving any key (INV-11),
        guards the version both from the manifest (early) and the embedded table
        (on open, INV-6), assembles the new vault in a temp inside
        ``AppDataLocation`` (so the install ``os.replace`` can't cross-device),
        moves any existing vault aside to ``*.old`` (INV-5), then installs the
        restored pair (``vault.db`` first). Every derived key + password buffer is
        wiped on all paths. Any underlying failure changes nothing on disk and is
        normalised to ``BackupError`` (INV-4), except that a failed install which
        cannot be undone raises ``InterruptedRestoreError``, or a plain
        ``VaultStateError`` where there was no old vault (FIBR-0570).

        A backup with a damaged page is refused with ``BackupDamagedError``. The
        re-key below does not fail on one, and the vault it leaves does not open
        (measured 2026-12-23, FIBR-0587). So the re-keyed vault is read back too,
        before it replaces anything."""
        on_key = on_key or _noop_on_key
        if self._vault.is_open:
            # INV-8 makes restore pre-login only, and `_install` depends on it:
            # it moves the LIVE vault.db aside with os.replace. On Windows that
            # raises over an open handle, loudly and before anything changes; on
            # POSIX the rename SUCCEEDS and the still-open connection goes on
            # reading and writing the detached inode, so the user's later edits
            # land in a file nothing will open again. Held by the single
            # pre-login caller until now, which is a guarantee no code states
            # (INV-16).
            raise BackupError("restore requires a locked vault")
        if len(new_master_password) == 0:
            raise ValueError("new master password must not be empty")
        master_pw = bytearray(new_master_password, "utf-8")
        master_key: bytearray | None = None
        dek: bytearray | None = None
        install_dir = self._vault.vault_path.parent
        try:
            # The whole assembly lives in a temp dir INSIDE AppDataLocation, so the
            # final install os.replace is a same-filesystem rename (D4).
            # Prefixed, not left as `tmp*`: a crash skips the cleanup this
            # context manager does on every ordinary exit, and what survives is
            # a complete vault under the new master password. The prefix is
            # what lets `reset_vault` sweep it without guessing which
            # directories in the data location are ours (FIBR-0337 M4).
            with _assembly_dir(install_dir) as td:
                # Shared read -> guard -> materialise -> derive -> open sequence
                # (D1); the helper owns + wipes the backup key/password buffers and
                # returns the opened backup Vault (whose vault.db lives in this temp
                # dir, so it outlives the call for the install rename below).
                backup_vault, backup_compat = self._open_backup_vault(
                    src, backup_password, Path(td), on_key=on_key
                )
                try:
                    refuse_damaged_pages(backup_vault.connection)
                    # Mint the new master's params FIRST, derive its key from THAT
                    # salt, rekey to it, and persist THAT same params object as the
                    # sidecar — one object, so the sidecar salt and rekey key can't
                    # disagree and brick the vault (D4).
                    #
                    # Under FIBR-0019 the derived value is KEK-master and the
                    # database is re-keyed to a fresh random DEK, exactly as
                    # first-run does: a restore that wrote a v1 sidecar would put
                    # a SECOND key schedule back in the field on every restore,
                    # which is the one thing D2 exists to prevent. FIBR-0014 D4
                    # is amended to match. The restored vault has no recovery
                    # slot — Settings' Add is how one is put back (§ 4.7).
                    master_params = self._auth.new_params()
                    master_key = derive_key(
                        master_pw, master_params.salt, master_params
                    )
                    on_key("master", master_key)
                    dek = bytearray(secrets.token_bytes(KEY_LEN))
                    on_key("dek", dek)
                    backup_vault.rekey(dek)  # not a copy — see open() below
                    wrapped = wrap_dek(
                        master_key, bytes(dek), SLOT_MASTER, master_params
                    )
                    # `cipher_compatibility` is recorded for the same reason
                    # the migration records it (FIBR-0019 § 13.2): the database
                    # being installed came from `export_to`, which writes at an
                    # EXPLICIT level, while a `create`d vault takes the library
                    # default. They agree today and stop agreeing the moment a
                    # sqlcipher3-wheels bump moves the default — at which point
                    # every restored vault would be unopenable by the build that
                    # restored it, because `_open_with` passes what the sidecar
                    # holds and there was nothing to pass (FIBR-0307 finding 11).
                    write_sidecar_v2(
                        backup_vault.sidecar_path,
                        replace(
                            new_sidecar(
                                master_params,
                                {
                                    SLOT_MASTER: SlotRecord.from_wrap(
                                        master_params.salt, wrapped
                                    )
                                },
                            ),
                            cipher_compatibility=backup_compat,
                        ),
                    )
                finally:
                    backup_vault.close()
                self._read_back(backup_vault.vault_path, dek, backup_compat)
                made = self._install(
                    backup_vault.vault_path, backup_vault.sidecar_path, on_key
                )  # INV-5
            self._tidy_after_restore(made)
            log.info("backup restored")
        except HashingError as exc:
            # The params passed every check, so what argon2 lacked is memory (the
            # accepted ceiling is 1 GiB) or, rarely, a thread for a record with
            # more than one lane. Not a ValueError, so it escaped the window's
            # slot (FIBR-0565).
            raise BackupMemoryError(str(exc)) from exc
        except DamagedDatabaseError as exc:
            raise BackupDamagedError(str(exc)) from exc
        except (
            KdfPolicyError,
            SchemaVersionError,
            DatabaseError,
            zipfile.BadZipFile,
            OSError,
            MemoryError,  # a bomb's allocation on a small machine (FIBR-0212)
            # A backstop, and no longer the sidecar reader's route: since
            # `crypto._MALFORMED_SIDECAR` the params read normalises both of
            # these to `KdfPolicyError`, which this tuple already catches above.
            # They stay for any other reader on this path that does not
            # normalise — the bytes came out of an imported .fbk, so they are
            # not necessarily the user's own (FIBR-0310 P2).
            UnicodeDecodeError,
            RecursionError,
        ) as exc:
            # Normalise every underlying failure to BackupError; on-disk state is
            # as it was (INV-4/5).
            # A disk fault keeps its own subtype, so the window names the disk
            # rather than the password (FIBR-0436, FIBR-0575). `_read_fbk` words
            # its own, so an OSError here is the data folder's.
            if is_out_of_memory(exc):  # as export names it (FIBR-0584)
                raise BackupMemoryError(str(exc)) from exc
            number = disk_errno(exc) if isinstance(exc, DatabaseError) else None
            if isinstance(exc, OSError):
                number = exc.errno
            if number == errno.ENOSPC:
                raise BackupStorageError(str(exc)) from exc
            if number is not None or isinstance(exc, OSError):
                raise BackupWriteError(str(exc)) from exc
            raise BackupError(str(exc)) from exc
        finally:
            _wipe(master_key)
            _wipe(dek)
            _wipe(master_pw)

    @staticmethod
    def _read_back(vault_path: Path, dek: bytearray, compat: int) -> None:
        """Open the re-keyed vault afresh and check each page: ``PRAGMA rekey``
        reports no failure of its own (FIBR-0587)."""
        probe = Vault(vault_path, vault_path)
        try:
            probe.open(dek, in_memory_temp=True, cipher_compat=compat, migrate=False)
            refuse_damaged_pages(probe.connection)
        except DatabaseError as exc:
            raise BackupWriteError("the re-keyed vault did not read back") from exc
        finally:
            probe.close()

    # -- verify ---------------------------------------------------------------
    def verify_backup(
        self, src: Path, backup_password: str, *, on_key: OnKey | None = None
    ) -> VerifyResult:
        """Read-only "does this backup actually open?" check (FIBR-0033).

        Reuses restore's read -> guard -> open sequence (``_open_backup_vault``)
        but stops after the open: runs ``PRAGMA cipher_integrity_check`` (a
        full-DB per-page HMAC pass — catches the overflow pages ``count(*)`` never
        reads), reads the as-migrated ``schema_version`` and per-table row counts,
        then tears down. Never touches the live vault (D3); the backup key +
        password buffer are wiped on every path (INV-7). Each expected failure
        class maps to a stable ``reason`` code — a friendly answer, not a stack
        trace (D4). A ``verify-staging-`` ``TemporaryDirectory`` beside the vault —
        not the system temp dir, RAM on a tmpfs host (FIBR-0441) — holds only the
        backup's own ciphertext + a ``0o600`` params temp (D6). Its removal, and a
        crashed verify's leftover's, are best-effort and never change the answer
        (INV-5)."""
        on_key = on_key or _noop_on_key
        for leftover in verify_staging_dirs(self._vault.vault_path):
            shutil.rmtree(leftover, ignore_errors=True)
        try:
            with tempfile.TemporaryDirectory(
                dir=self._vault.vault_path.parent,
                prefix=VERIFY_STAGING_PREFIX,
                ignore_cleanup_errors=True,
            ) as td:
                backup_vault, _compat = self._open_backup_vault(
                    src, backup_password, Path(td), on_key=on_key
                )
                try:
                    conn = backup_vault.connection
                    # 4a — full-DB per-page HMAC; any row => a body/overflow-page
                    # corruption count(*) + the page-1 guard would miss, or a page
                    # the disk would not give. Raises before 4b/4c.
                    refuse_damaged_pages(conn)
                    # 4b — as-migrated schema (== LATEST after a clean open+migrate).
                    schema_version = conn.execute(
                        "SELECT version FROM schema_version"
                    ).fetchone()[0]
                    # 4c — per-table row counts, display only (never a pass gate).
                    table_counts = row_counts(conn)
                finally:
                    backup_vault.close()  # 4d
            return VerifyResult(
                ok=True,
                schema_version=schema_version,
                table_counts=table_counts,
                reason=None,
            )
        except DamagedDatabaseError:
            return VerifyResult(False, None, None, "corrupt")
        except DatabaseError as exc:
            if is_out_of_memory(exc):
                return VerifyResult(False, None, None, "no_memory")
            if disk_errno(exc) is not None:
                # The disk, not the backup: a full or failing disk while the temp
                # copy is opened and migrated (FIBR-0404) — the D7 io_error case.
                return VerifyResult(False, None, None, "io_error")
            # Wrong backup password OR a damaged page-1 header — page-1 HMAC
            # can't tell them apart (INV-3).
            return VerifyResult(False, None, None, "wrong_password")
        except KdfPolicyError:
            return VerifyResult(False, None, None, "bad_kdf_params")
        except (HashingError, MemoryError, BackupMemoryError):
            # Too little memory, for the backup's own (accepted) KDF cost or
            # anywhere else on the way, which says nothing about the file or the
            # password (FIBR-0565, FIBR-0584).
            return VerifyResult(False, None, None, "no_memory")
        except SchemaVersionError:
            return VerifyResult(False, None, None, "too_new")
        except BackupError:
            return VerifyResult(False, None, None, "invalid")
        except OSError as exc:
            # A temp-write failure (disk-full / read-only temp); the helper raises
            # it raw, so verify must catch it here (D7).
            log.warning("could not verify the backup: %s", exc.strerror)
            return VerifyResult(False, None, None, "io_error")

    def _open_backup_vault(
        self, src: Path, backup_password: str, work_dir: Path, *, on_key: OnKey
    ) -> tuple[Vault, int]:
        """Shared read -> guard -> materialise-params -> derive -> open sequence
        for restore and verify (D1).

        The **caller owns and cleans up** ``work_dir``: the returned ``Vault``
        holds an open SQLCipher connection to a ``vault.db`` inside it that must
        outlive this call (restore installs it; verify reads counts from it), so
        the helper must not own a ``TemporaryDirectory`` that would delete the dir
        on return. The helper builds the password buffer, derives the backup key,
        and **wipes both in its own finally on every path** (INV-7). Failures
        propagate **raw** — ``_read_fbk`` / ``_guard_manifest`` raise
        ``BackupError``; ``load_and_validate_params`` raises ``KdfPolicyError``;
        ``derive_key`` raises argon2's ``HashingError``; ``open`` raises
        ``DatabaseError`` / ``SchemaVersionError`` — so each caller
        can map a class to its own outcome (the ``BackupError`` normalisation stays
        in ``restore_backup``, D1)."""
        manifest, params_bytes, db_bytes = self._read_fbk(src)  # INV-12
        # INV-4 format, INV-13 compat, INV-6a. Returns the level THIS backup
        # was written at: opening at the module constant instead works only
        # while the accepted set has one member and fails silently the day it
        # does not; the restore caller also records it on the new sidecar.
        compat = self._guard_manifest(manifest)
        password_buf = bytearray(backup_password, "utf-8")
        backup_key: bytearray | None = None
        tmp_db = work_dir / "vault.db"
        tmp_sidecar = work_dir / "vault.kdf.json"
        tmp_params = work_dir / "params.json"
        try:
            # Materialise params.json to a 0o600 temp + re-validate the KDF floor
            # BEFORE any key is derived (INV-11).
            self._write_owner_only(tmp_params, params_bytes)
            backup_params = load_and_validate_params(tmp_params)
            # These numbers came from the file under inspection, so the one-sided
            # floor `validate_params` applies is not enough here (INV-2, T5).
            validate_untrusted_params(backup_params)
            self._write_owner_only(tmp_db, db_bytes)
            backup_key = derive_key(password_buf, backup_params.salt, backup_params)
            on_key("backup", backup_key)
            # Open + migrate the backup DB into the temp copy (a wrong backup
            # password fails page-1 here; a newer embedded schema raises
            # SchemaVersionError). Pass the derived key itself, NOT a copy: open()
            # only reads key.hex() (never mutates), so a copy would be an un-wiped
            # second reference to live key material outside the finally wipe (INV-7).
            backup_vault = Vault(tmp_db, tmp_sidecar)
            backup_vault.open(backup_key, in_memory_temp=True, cipher_compat=compat)
            return backup_vault, compat
        finally:
            _wipe(backup_key)
            _wipe(password_buf)

    def _guard_manifest(self, manifest: dict[str, object]) -> int:
        """The pre-disk manifest guards: container ``format_version`` (INV-4),
        ``sqlcipher_compat`` against the accepted set (INV-13), and the early
        schema version gate (INV-6a). Each raises ``BackupError`` before any disk
        change. Returns the accepted ``sqlcipher_compat``, so the one place that
        validates it is also the one place that narrows it to an ``int``."""
        if manifest.get("format_version") != MANIFEST_FORMAT_VERSION:
            raise BackupError("unrecognised backup format_version")
        compat = manifest.get("sqlcipher_compat")
        # isinstance FIRST: a list or object is unhashable, so the frozenset test
        # would raise TypeError (audit 2026-09-27 row 22).
        if not isinstance(compat, int) or compat not in SQLCIPHER_COMPAT_ACCEPTED:
            raise BackupError("unsupported backup cipher-compatibility level")
        schema_version = manifest.get("schema_version")
        if not isinstance(schema_version, int) or schema_version < 1:
            raise BackupError("backup manifest has no usable schema version")
        if schema_version > LATEST_SCHEMA_VERSION:
            raise BackupError("backup was made by a newer version of finbreak")
        return compat

    def _tidy_after_restore(self, made: str | None) -> None:
        """Remove what the finished restore supersedes; never raises. Reported as
        a failed restore, an error here invites a second one, which would prune
        the original vault's ``*.old`` copy (FIBR-0566)."""
        try:
            self._prune_superseded_old_copies(made)  # INV-17
        except Exception:
            log.exception("could not prune older vault copies")
        try:
            self._prune_migration_artefacts()  # FIBR-0337 M5
        except Exception:
            log.exception("could not prune migration artefacts")

    def _whole_old_copies(self, sets: dict[str, list[Path]]) -> list[str]:
        """The stamps of the ``*.old`` sets that hold a whole vault, oldest first."""
        live = (self._vault.vault_path, self._vault.sidecar_path)
        return sorted(
            stamp
            for stamp, paths in sets.items()
            if {f"{path.name}.{stamp}.old" for path in live}
            <= {path.name for path in paths}
        )

    def restore_would_delete_an_old_copy(self) -> bool:
        """Whether a restore now would delete a vault kept from an earlier restore
        (FIBR-0576) or by an upgrade (FIBR-0577), so the window can ask first. The
        copy from before an upgrade is a pair: half of one opens nothing. The
        upgrade's own copy is a lone database, which the live sidecar opens.
        ``_prune_superseded_old_copies`` decides which of the first go: a whole live
        vault becomes the set that is kept, and without one the newest whole set
        stays."""
        pre_upgrade = rollback_copy_paths(
            self._vault.vault_path, self._vault.sidecar_path
        )
        if all(path.exists() for path in pre_upgrade):
            return True
        if migrating_copy_path(self._vault.vault_path).exists():
            return True
        whole = self._whole_old_copies(
            old_copy_sets(self._vault.vault_path, self._vault.sidecar_path)
        )
        live = self._vault.vault_path.exists() and self._vault.sidecar_path.exists()
        return len(whole) > (0 if live else 1)

    def _prune_superseded_old_copies(self, made: str | None) -> None:
        """Keep the ``*.old`` set this restore made and drop the rest (INV-17).

        ``made`` is the stamp `_install` moved the replaced vault aside under.
        Keeping the lexically NEWEST stamp instead deleted the wrong set (audit
        2026-09-27 row 24): a retry after a partial install — the original pair
        aside, the sidecar never installed — moved aside a lone database, so the
        "newest" set was that orphan and the user's original vault was the one
        pruned. So when this restore's set is not a whole vault (no sidecar), or it
        made none, the newest WHOLE set is kept too.

        INV-5's crash window is the interval between the move-aside and the
        second install ``os.replace``; it shuts the moment the restore returns
        without raising, after which no path in the app can reach an older set
        again. Left alone they accumulate a full encrypted vault per restore,
        each still openable under the password in force when it was made.

        The NEWEST is deliberately kept. It is the user's "I restored the wrong
        backup" copy, and whether that has happened is a judgement only they can
        make — FIBR-0014's own prose calls the old vault "the one the user may
        be locked out of".

        Best-effort by design: the restore has already succeeded, so failing to
        tidy must not turn that into a reported failure. The caller normalises
        ``OSError`` to ``BackupError``, which would do exactly that.
        """
        sets = old_copy_sets(self._vault.vault_path, self._vault.sidecar_path)
        whole = self._whole_old_copies(sets)
        keep = {made} if made in whole else {made, *whole[-1:]}
        for stamp in set(sets) - keep:
            for path in sets[stamp]:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    log.warning(
                        "could not remove superseded copy %s: %s",
                        path.name,
                        exc.strerror,
                    )

    def _prune_migration_artefacts(self) -> None:
        """Drop FIBR-0019's on-disk artefacts, which this restore supersedes.

        The ``.pre-v2`` pair and the ``.migrating`` pair are each a complete
        encrypted vault, and the first opens under the master password the
        restore has just replaced — so leaving them keeps the user's data
        readable by anyone holding a credential they have moved on from. The
        same reason the ``*.old`` prune above exists (INV-17), and the same
        reason ``reset_vault`` names them (security-model INV-12).

        Best-effort by design, for the reason the sibling above is: the restore
        has already succeeded, and failing to tidy must not report it as a
        failure.
        """
        for path in migration_artefacts(
            self._vault.vault_path, self._vault.sidecar_path
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning(
                    "could not remove migration artefact %s: %s",
                    path.name,
                    exc.strerror,
                )

    def _install(self, new_db: Path, new_sidecar: Path, on_key: OnKey) -> str | None:
        """Move any existing vault + sidecar aside to timestamped ``*.old`` copies,
        then install the restored pair (``vault.db`` first, then the sidecar; D4).
        The ``on_key("post_move_aside", ...)`` seam fires between the two so a test
        can inject a failure with the old pair already safely aside (INV-5).

        **A vault is FOUR files, and the incumbent's ``-wal`` / ``-shm`` move with
        it.** They were left where they were, which cost both halves of what this
        method is for (FIBR-0310 P5). The restored database was installed beside
        a WAL belonging to a DIFFERENT database under a DIFFERENT key — the § 6
        hazard ``vault_migration`` names and handles twice. And the ``.old``
        copy, whose whole purpose is being recoverable, was left without its
        journal.

        MOVED rather than unlinked, and the stamp goes before the suffix so the
        ``.old`` set is a coherent SQLite triple: ``vault.db.<stamp>.old`` with
        ``vault.db.<stamp>.old-wal`` beside it is the name SQLite looks for.
        Unlinking would discard an uncommitted tail from exactly the vault the
        user is stepping away from — and a leftover ``-wal`` means the app did
        not close cleanly, which is one of the reasons someone restores.

        **A failure puts it all back** (FIBR-0570), so the caller can truthfully
        report that nothing changed. Where that fails too, it raises what
        ``_undo_install`` says.
        """
        real_db = self._vault.vault_path
        real_sidecar = self._vault.sidecar_path
        # `Vault` takes the two paths independently, so they need not share a
        # parent; dedupe rather than assume either way (FIBR-0313 M2).
        install_dirs = {real_db.parent, real_sidecar.parent}
        # An orphan `-wal` beside NO database is what a reset that aborted
        # part-way leaves, and gating the sibling move on a live pair left it
        # there for the restored database to be installed next to — a journal
        # written under a different key, which is the hazard this method exists
        # to handle (FIBR-0337 L4).
        wal_siblings = [
            real_db.with_name(real_db.name + suffix) for suffix in JOURNAL_SUFFIXES
        ]
        stamp: str | None = None  # the set moved aside, for the prune (INV-17)
        aside: list[tuple[Path, Path]] = []  # (live, kept), in the order moved

        def move_aside(live: Path, kept: Path) -> None:
            os.replace(live, kept)
            aside.append((live, kept))

        installed = False
        try:
            if (
                real_db.exists()
                or real_sidecar.exists()
                or any(sibling.exists() for sibling in wal_siblings)
            ):
                # Microseconds, not seconds (FIBR-0216): two restores inside the same
                # second produced the same stamp, so the second one's os.replace
                # silently overwrote the first recoverable copy — on the files that
                # exist to be recoverable.
                stamp = self._new_stamp()
                if real_db.exists():
                    move_aside(
                        real_db, real_db.with_name(f"{real_db.name}.{stamp}.old")
                    )
                for suffix, sibling in zip(JOURNAL_SUFFIXES, wal_siblings, strict=True):
                    if sibling.exists():
                        move_aside(
                            sibling,
                            real_db.with_name(f"{real_db.name}.{stamp}.old{suffix}"),
                        )
                if real_sidecar.exists():
                    # On disk first: recovery takes a set with its sidecar for
                    # complete, and a journal still live for the restore's own.
                    fsync_dir(real_db.parent)
                    move_aside(
                        real_sidecar,
                        real_sidecar.with_name(f"{real_sidecar.name}.{stamp}.old"),
                    )
                # The *.old pair IS the recovery copy (INV-5), so its directory
                # entries are made durable HERE, before the seam below -- whose whole
                # premise is that the old pair is already safely aside. A fsync
                # landing after the seam would leave that promise false for exactly
                # the crash the seam models.
                for directory in install_dirs:
                    fsync_dir(directory)
            on_key("post_move_aside", bytearray())  # INV-5 failure-injection seam
            # Contents, then the rename, then the directory ENTRY the rename created
            # -- the order export_backup already uses, now applied to the install it
            # was missing from entirely (FIBR-0313 M2). Without it a power loss right
            # after a restore had no durability guarantee at all, on the one path
            # whose purpose is recovering a vault.
            #
            # Only the database needs the file half: the sidecar arrives already
            # fsynced by `write_sidecar_json`, which flushes before its own
            # os.replace. Measured rather than assumed -- mutation_probe showed a
            # second fsync of it changed nothing the suite could see. INV-15 still
            # pins the sidecar's durability as an OUTCOME, so if that writer ever
            # stops flushing the test goes red rather than the guarantee going quiet.
            _fsync_file(new_db)
            os.replace(new_db, real_db)
            installed = True
            os.replace(new_sidecar, real_sidecar)
            for directory in install_dirs:
                fsync_dir(directory)
        except BaseException:
            self._undo_install(installed, aside)
            raise
        return stamp

    def _new_stamp(self) -> str:
        """Now, or just after the newest ``*.old`` set where the clock has been
        set back since: the next start takes the newest set for the one a broken-off
        restore moved aside (FIBR-0575)."""
        now = datetime.now(UTC)
        for old in old_copy_sets(self._vault.vault_path, self._vault.sidecar_path):
            made = old_copy_time(old)
            if made is not None and made >= now:
                now = made + timedelta(microseconds=1)
        return now.strftime(OLD_COPY_STAMP_FORMAT)

    def _undo_install(self, installed: bool, aside: list[tuple[Path, Path]]) -> None:
        """Remove the database a failed install put in place, then move each
        ``(live, kept)`` back, last moved first.

        The old database goes back last, once the rest is on disk, so it never
        sits live beside the wrong sidecar or without its journal: a stop before
        that leaves a state the next start recognises
        (``MainWindow._reconcile_interrupted_restore``)."""
        real_db = self._vault.vault_path
        orphan = installed
        # Each step is flushed before the next: the disk may otherwise keep a later
        # one and lose an earlier (FIBR-0575).
        try:
            if orphan:
                real_db.unlink()
                fsync_dir(real_db.parent)
                orphan = False
            for live, kept in reversed(aside):
                os.replace(kept, live)
                fsync_dir(live.parent)
        except OSError:
            log.exception("could not undo a restore that broke off")
            if any(live == real_db for live, _kept in aside):
                raise InterruptedRestoreError(real_db.parent) from None
            if orphan:  # no old vault, so nothing for the next start to recover
                raise VaultStateError(
                    f"a half-restored vault could not be removed: {real_db}"
                ) from None

    def _read_fbk(self, src: Path) -> tuple[dict[str, object], bytes, bytes]:
        """Read exactly the three fixed entries of the `.fbk` safely (INV-12): only
        ``manifest.json`` / ``params.json`` / ``vault.db`` (never ``extractall``),
        rejecting extra / duplicate / renamed / traversal names and any entry over
        its cap. Returns ``(manifest, params_bytes, db_bytes)``."""
        expected = sorted([_MANIFEST_ENTRY, _PARAMS_ENTRY, _DB_ENTRY])
        try:
            with zipfile.ZipFile(src) as zf:
                infos = zf.infolist()
                if sorted(i.filename for i in infos) != expected:
                    raise BackupError(
                        "backup has unexpected / missing / duplicate entries"
                    )
                # Unreachable while the exact entry-set check above stands; kept
                # as defence in depth if that check is ever loosened.
                for info in infos:
                    name = info.filename
                    if name != os.path.basename(name) or ".." in Path(name).parts:
                        raise BackupError(f"unsafe entry name in backup: {name!r}")
                by_name = {i.filename: i for i in infos}
                manifest_bytes = self._read_capped(
                    zf, by_name[_MANIFEST_ENTRY], MAX_MANIFEST_BYTES
                )
                params_bytes = self._read_capped(
                    zf, by_name[_PARAMS_ENTRY], MAX_MANIFEST_BYTES
                )
                db_bytes = self._read_capped(
                    zf, by_name[_DB_ENTRY], MAX_BACKUP_DB_BYTES
                )
            manifest = json.loads(manifest_bytes)
        except (
            zipfile.BadZipFile,
            OSError,
            # JSONDecodeError, the UnicodeDecodeError of a non-UTF-8
            # manifest.json, and the plain ValueError json.loads raises for an
            # integer literal past CPython's 4,300-digit conversion limit (such
            # a manifest fits well under MAX_MANIFEST_BYTES).
            ValueError,
            # An entry whose bytes end before its declared size, as when the
            # file shrinks while it is read: ZipExtFile raises EOFError, which
            # is not an OSError. (zipfile refuses a crafted size that overruns
            # the next entry as overlapped, a BadZipFile.)
            EOFError,
            # A deeply nested manifest. json.loads raises RecursionError, which
            # is NOT a ValueError, so ValueError above does not cover it —
            # measured 2026-08-25 on 200k nested brackets. Same class of hostile
            # input as the zip bomb below and the same answer: a refused backup
            # (FIBR-0310 P2).
            RecursionError,
            zlib.error,  # a corrupt DEFLATE stream in any entry (zf.open read)
            # An entry flagged encrypted, or packed with a compression method
            # zipfile lacks (NotImplementedError is a subclass): `zf.open`
            # raises these, not BadZipFile (audit 2026-09-27 row 22).
            RuntimeError,
        ) as exc:
            raise BackupError(f"unreadable backup: {exc}") from exc
        except MemoryError as exc:
            # The INV-12 caps + ratio bound what an entry inflates to, but the
            # bound is still 512 MiB and a small machine can lose that allocation
            # over an honest backup (FIBR-0212, FIBR-0584).
            raise BackupMemoryError("no memory to read the backup") from exc
        if not isinstance(manifest, dict):
            raise BackupError("backup manifest is not a JSON object")
        return manifest, params_bytes, db_bytes

    @staticmethod
    def _read_capped(zf: zipfile.ZipFile, info: zipfile.ZipInfo, cap: int) -> bytes:
        """Read one zip entry with a hard byte cap (INV-12). Rejects on the declared
        ``ZipInfo.file_size`` and on a suspicious compression RATIO BEFORE inflating,
        then reads through ``zf.open`` with a bounded read — never ``zf.read(name)``
        (which would inflate the whole entry first).

        The ratio is what bounds the read against the SOURCE file's size rather than
        against the cap alone: a bomb sized to land exactly on ``cap`` passes the
        size gate, and the bounded read then still allocates the whole cap. Both
        gates use the same ``allowed`` figure, so even a lying ``file_size`` cannot
        inflate past what its own compressed bytes could honestly produce."""
        allowed = min(cap, max(info.compress_size, 1) * MAX_COMPRESSION_RATIO)
        too_big = f"backup entry {info.filename!r} exceeds its size cap"
        bad_ratio = f"backup entry {info.filename!r} has a suspicious compression ratio"
        if info.file_size > allowed:
            raise BackupError(too_big if info.file_size > cap else bad_ratio)
        with zf.open(info) as handle:
            data = handle.read(allowed + 1)
        if len(data) > allowed:
            raise BackupError(too_big if len(data) > cap else bad_ratio)
        return data

    @staticmethod
    def _write_owner_only(path: Path, data: bytes) -> None:
        """Write ``data`` to ``path`` owner-only (``0o600``), refusing to follow a
        symlink — the restore-temp analogue of the sidecar's guarded write (INV-7)."""
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)

    @staticmethod
    def _write_fbk(
        fd: int,
        manifest: dict[str, object],
        params_dict: dict[str, int | str],
        db_path: Path,
    ) -> None:
        """Assemble the three-entry `.fbk` zip into ``fd``, fsynced, and close it.

        ``vault.db`` is stored (not deflated) — AES ciphertext is incompressible,
        and ZIP_STORED closes the DEFLATE-bomb vector on the DB entry (INV-12).

        ``fd`` is a ``tempfile.mkstemp`` beside the destination: a random name
        opened ``O_EXCL`` at 0o600, so a file planted at a predictable name is
        never adopted — the attacker-owned backup of FIBR-0212 — and a user's
        own file is never touched (FIBR-0436). Same shape as ``pdf_export``."""
        with os.fdopen(fd, "wb") as handle:
            with zipfile.ZipFile(handle, "w") as zf:
                zf.writestr(_MANIFEST_ENTRY, json.dumps(manifest, indent=2))
                zf.writestr(_PARAMS_ENTRY, json.dumps(params_dict, indent=2))
                zf.write(db_path, _DB_ENTRY, compress_type=zipfile.ZIP_STORED)
            handle.flush()
            os.fsync(handle.fileno())
