"""The single owned SQLCipher connection (design.md — UI never touches storage).

Reads/writes the plaintext KDF sidecar, opens the encrypted database with the
Argon2id-derived raw key, creates the schema on first-run, and refuses use while
locked. Wrong-key / tamper detection is SQLCipher's (FIBR-0004 INV-1); the
sidecar is written atomically and both files are owner-only (INV-7).
"""

from __future__ import annotations

import errno
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from sqlcipher3 import dbapi2

from finbreak.crypto import replace_file, write_sidecar_json
from finbreak.errors import VAULT_LOCKED, VaultLockedError, VaultStateError
from finbreak.migrations import run_migrations
from finbreak.models import KdfParams

# The baseline version create() writes; migrations.py brings it to
# LATEST_SCHEMA_VERSION. SCHEMA_VERSION must equal the first migration step's
# from-version (FIBR-0005 INV-4, Baseline-complete).
SCHEMA_VERSION = 1

# The SQLCipher cipher-compatibility level the backup DB is written under
# (FIBR-0014 INV-13). Pinned so a `.fbk` made today still opens after a
# sqlcipher3-wheels bump that changes the page/HMAC/KDF-iter defaults: export
# writes at this level and records it in the manifest; restore re-applies the
# recorded level (validated against this one-element allowlist in
# services/backup.py). Lives HERE — the module that issues the PRAGMA — because
# vault.py cannot import it from services/backup.py without a circular import;
# backup.py imports it from here (spec placed it in backup.py, refined).
SQLCIPHER_COMPAT = 4

# What a restore will ACCEPT, which is not the same question as what an export
# WRITES. One constant answered both, so bumping it to write a new level would
# have made every `.fbk` already in the field unrestorable — at the moment the
# user needs it most. Widening this set is the safe half of such a bump; the
# restore path opens each backup at the level its own manifest records, so an
# older level stays readable. Never narrow it below a level ever shipped.
SQLCIPHER_COMPAT_ACCEPTED = frozenset({SQLCIPHER_COMPAT})

# The level every database with NO recorded level is created and opened at
# (FIBR-0019 INV-14): every vault created fresh, a v1 vault still under a
# migration-pending sidecar, and the `.pre-v2` rollback copy. Every vault
# finbreak has created was written under SQLCipher 4's defaults, which are this
# level, so pinning it changes no file; it removes the dependence on a library
# default a wheel bump could move (FIBR-0401). Its own literal, never an alias of
# SQLCIPHER_COMPAT, and it never changes: raising the export level must not move
# the level these databases open at.
LIVE_VAULT_CIPHER_COMPAT = 4

# The files SQLite can leave beside a database, which go wherever it goes: found
# beside another one, SQLite recovers that from them and damages it. `-journal`
# is left by a crash before the switch to WAL mode (FIBR-0578).
JOURNAL_SUFFIXES = ("-wal", "-shm", "-journal")

# What a restore's move-aside leaves behind. `BackupService._install` renames
# the incumbent to `<name>.<stamp>.old`, carrying its SQLite siblings and the
# sidecar's own copy under the same stamp, so one stamp names one coherent set.
OLD_COPY_SUFFIXES = (".old", *(f".old{suffix}" for suffix in JOURNAL_SUFFIXES))

# The stamp in those names, UTC. Fixed width, so sorting the text is chronological.
OLD_COPY_STAMP_FORMAT = "%Y%m%dT%H%M%S%f"


def is_out_of_memory(exc: BaseException) -> bool:
    """True when SQLite could not get memory. A plain statement raises
    ``MemoryError``; SQL run inside another statement reports it under the
    generic code, so only the message tells (FIBR-0566)."""
    return isinstance(exc, MemoryError) or (
        isinstance(exc, dbapi2.DatabaseError) and str(exc) == "out of memory"
    )


# SQLite's primary result codes for a disk, or another program's lock, that
# refused, with the errno each is raised as and the text SQLite gives it.
_DISK_FAULTS = {
    5: (errno.EBUSY, "database is locked"),
    6: (errno.EBUSY, "database table is locked"),
    8: (errno.EROFS, "attempt to write a readonly database"),
    10: (errno.EIO, "disk I/O error"),
    13: (errno.ENOSPC, "database or disk is full"),
    14: (errno.EIO, "unable to open database file"),
}


def disk_errno_of_code(code: int) -> int | None:
    """The errno for a SQLite result code in ``_DISK_FAULTS``, else None.
    The low byte: an extended code carries the primary one there."""
    fault = _DISK_FAULTS.get(code & 0xFF)
    return None if fault is None else fault[0]


def disk_errno(exc: dbapi2.DatabaseError) -> int | None:
    """The errno for an error in ``_DISK_FAULTS``, else None. As with memory, SQL
    run inside another statement reports it under the generic code (measured
    2026-12-23 on ``sqlcipher_export``), so there only the text tells."""
    code = getattr(exc, "sqlite_errorcode", 0)
    if code == 1:  # SQLITE_ERROR
        texts = {text: number for number, text in _DISK_FAULTS.values()}
        return texts.get(str(exc))
    return disk_errno_of_code(code)


@contextmanager
def machine_faults_named() -> Iterator[None]:
    """Raise SQLite's out-of-memory as ``MemoryError``, and a disk or a lock that
    refused as ``OSError``, whichever way each came.

    Every caller reads a ``DatabaseError`` as an answer about the key or the
    file, and neither of these is one (FIBR-0571, FIBR-0581)."""
    try:
        yield
    except dbapi2.DatabaseError as exc:
        if is_out_of_memory(exc):
            raise MemoryError(str(exc)) from exc
        number = disk_errno(exc)
        if number is not None:
            raise OSError(number, str(exc)) from exc
        raise


class DamagedDatabaseError(dbapi2.DatabaseError):
    """The key fits and a page of the file is damaged."""


# The rows of SQLCipher's page check that are about the page's own bytes. Its
# others, "error reading …" and "HMAC operation failed …", are the machine's.
_DAMAGED_PAGE = re.compile(r"HMAC verification failed|page \d+ has an invalid size")

# SQLite's code for a file the key does not open. Every page fails its check
# under a wrong key, so there the check says nothing.
_NOT_A_DATABASE = 26
# Its code for a file whose first page the key opens and whose content is wrong.
_CORRUPT = 11


def _failing_pages(conn: dbapi2.Connection) -> list[str]:
    with machine_faults_named():
        rows = conn.execute("PRAGMA cipher_integrity_check").fetchall()
    return [str(row[0]) for row in rows]


def _first_page_fails(rows: list[str]) -> bool:
    return any(re.search(r"HMAC verification failed for page 1$", r) for r in rows)


def refuse_damaged_pages(conn: dbapi2.Connection) -> None:
    """Check each page of the open database against its HMAC, short of memory or
    not (measured 2026-12-23, FIBR-0583): ``DamagedDatabaseError`` for a page that
    fails, ``OSError`` for one the disk would not give."""
    rows = _failing_pages(conn)
    unread = [row for row in rows if not _DAMAGED_PAGE.match(row)]
    if unread:
        raise OSError(errno.EIO, unread[0])
    if rows:
        raise DamagedDatabaseError("a page of the database is damaged")


@contextmanager
def file_faults_told_apart(conn: dbapi2.Connection) -> Iterator[None]:
    """Raise ``DamagedDatabaseError`` where a fault is in ``conn``'s own file, so
    a shortage of memory is always a ``MemoryError`` and a disk or a lock that
    refused an ``OSError``.

    The error alone cannot say: a page whose HMAC fails can surface as
    ``MemoryError``, and one the disk would not give as "malformed"
    (FIBR-0583, FIBR-0588). The page check settles it."""
    try:
        with machine_faults_named():
            yield
    except (dbapi2.DatabaseError, MemoryError, OSError) as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code == _NOT_A_DATABASE:
            raise
        try:
            if _first_page_fails(_failing_pages(conn)):
                raise exc  # as under a wrong key, so nothing says it is damage
            refuse_damaged_pages(conn)
        except (dbapi2.DatabaseError, OSError, MemoryError) as found:
            if found is exc:
                raise
            raise found from exc
        if code == _CORRUPT:
            # Every page left is whole, as in a file cut short between two.
            raise DamagedDatabaseError(str(exc)) from exc
        raise


def old_copy_time(stamp: str) -> datetime | None:
    """When ``stamp`` says its set was made; None for text that is no stamp.
    Stamps carried no microseconds before FIBR-0216."""
    if re.fullmatch(r"[0-9]{8}T[0-9]{6}(?:[0-9]{6})?", stamp) is None:
        return None
    try:
        return datetime.strptime(stamp.ljust(21, "0"), OLD_COPY_STAMP_FORMAT).replace(
            tzinfo=UTC
        )
    except ValueError:  # digits that are no date
        return None


_SET_ASIDE_SUFFIX = ".aside"


def set_aside(paths: Iterable[Path]) -> None:
    """Rename each file that exists out of the way, as ``<name>.<stamp>.aside``.

    Start-time recovery uses it in place of deleting: files alone cannot prove that
    a live one is a broken-off restore's leftover rather than the user's only copy
    (FIBR-0575). Recovery ignores the new names; only "start over" removes them."""
    stamp = datetime.now(UTC).strftime(OLD_COPY_STAMP_FORMAT)
    for path in paths:
        if path.exists():
            replace_file(
                path, path.with_name(f"{path.name}.{stamp}{_SET_ASIDE_SUFFIX}")
            )


def set_aside_files(vault_path: Path, sidecar_path: Path) -> list[Path]:
    """Every file ``set_aside`` renamed, for "start over" to delete."""
    return [
        path
        for base in (vault_path, sidecar_path)
        for path in base.parent.glob(f"{base.name}*{_SET_ASIDE_SUFFIX}")
        if old_copy_time(path.name.split(".")[-2]) is not None
    ]


RESTORE_ASSEMBLY_PREFIX = "restore-assembly-"


def restore_assembly_dirs(vault_path: Path) -> list[Path]:
    """Every leftover restore-assembly directory beside the vault.

    `services/backup.py` assembles a restored vault in a temp directory inside
    the data location, so the install rename cannot cross a filesystem. The
    context manager removes it on every ORDINARY exit, a failure included — a
    crash gets no ordinary exit, and what survives is a complete vault that
    opens under the master password chosen for that restore. `reset_vault`
    must remove it, and backup imports auth, so this sits below both for the
    same reason `old_copy_sets` does (FIBR-0337 M4).

    The prefix is what makes the sweep safe: it names this app's own
    directories rather than every `tmp*` in the data location.
    """
    parent = vault_path.parent
    return sorted(
        path for path in parent.glob(f"{RESTORE_ASSEMBLY_PREFIX}*") if path.is_dir()
    )


VERIFY_STAGING_PREFIX = "verify-staging-"


def verify_staging_dirs(vault_path: Path) -> list[Path]:
    """Every leftover verify-staging directory beside the vault.

    Verify stages its copy of the backup here rather than in the system temp
    dir, which is RAM on a tmpfs host (FIBR-0441). Its cleanup is best-effort,
    so a crash or a failed removal leaves the copy behind; the next verify and
    `reset_vault` both remove it, which is why the prefix lives here, below
    backup and auth alike (FIBR-0033 INV-5)."""
    parent = vault_path.parent
    return sorted(
        path for path in parent.glob(f"{VERIFY_STAGING_PREFIX}*") if path.is_dir()
    )


def old_copy_path(live: Path, stamp: str, suffix: str = "") -> Path:
    """Where a restore stamped ``stamp`` keeps the replaced ``live`` file, or its
    journal ``suffix``. ``old_copy_sets`` reads these names back."""
    return live.with_name(f"{live.name}.{stamp}.old{suffix}")


def old_copy_sets(vault_path: Path, sidecar_path: Path) -> dict[str, list[Path]]:
    """Every `*.old` set beside the vault, keyed by its stamp.

    Two callers need this and neither can own it: `services/backup.py` prunes
    the superseded sets after a restore, and `services/auth.py` deletes all of
    them on "start over" — and backup imports auth, so the shared helper sits
    below both, for the same reason `SQLCIPHER_COMPAT` does.

    Stamps are fixed-width UTC (`%Y%m%dT%H%M%S%f`), so sorting the keys as
    strings is chronological and the last one is the most recent.
    """
    sets: dict[str, list[Path]] = {}
    # Each name in ITS OWN directory. `Vault` takes the two paths
    # independently, and `_install` refuses to assume they share a parent —
    # this globbed both under the vault's, so a sidecar kept elsewhere left its
    # `*.old` copies invisible to the prune and to "start over" (FIBR-0337 L5).
    for base_path in (vault_path, sidecar_path):
        base = base_path.name
        for path in base_path.parent.glob(f"{base}.*.old*"):
            stamp, _, suffix = path.name[len(base) + 1 :].partition(".")
            # A stamp with no suffix, or one this version does not know, is not
            # ours, nor is a name with no stamp ("vault.db.mycopy.old"): better to
            # leave a stranger's file than to delete it.
            if f".{suffix}" in OLD_COPY_SUFFIXES and old_copy_time(stamp) is not None:
                sets.setdefault(stamp, []).append(path)
    return sets


class Vault:
    def __init__(self, vault_path: Path, sidecar_path: Path):
        self._vault_path = vault_path
        self._sidecar_path = sidecar_path
        self._conn: dbapi2.Connection | None = None

    @property
    def connection(self) -> dbapi2.Connection:
        if self._conn is None:
            raise VaultLockedError(VAULT_LOCKED)
        return self._conn

    @property
    def is_open(self) -> bool:
        """Whether a connection is held — the open/locked state as a question.

        ``_conn`` was the only marker, so a collaborator needing to ASK had to
        reach into it or provoke ``connection``'s exception. Restore is the
        caller that needs it (FIBR-0014 INV-8, INV-16).
        """
        return self._conn is not None

    @property
    def vault_path(self) -> Path:
        """The on-disk vault DB path — the install target a restore writes to
        (readable while locked, so restore works pre-login; FIBR-0014)."""
        return self._vault_path

    @property
    def sidecar_path(self) -> Path:
        """The on-disk KDF sidecar path — the restore's second install target."""
        return self._sidecar_path

    def presence_state(self) -> str:
        """Route by file presence; a mixed pair raises ``VaultStateError``."""
        vault_there = self._vault_path.exists()
        sidecar_there = self._sidecar_path.exists()
        if vault_there and sidecar_there:
            return "unlock"
        if not vault_there and not sidecar_there:
            return "first_run"
        raise VaultStateError(
            "mixed install: exactly one of the vault / sidecar is present"
        )

    def create(
        self,
        key: bytearray,
        params: KdfParams,
        base_currency: str,
        exponent: int,
        *,
        write_sidecar: bool = True,
    ) -> None:
        """Create the encrypted vault, its settings, and the sidecar (in that order).

        The vault (schema + settings + ``schema_version``) is written first and
        the sidecar last, so a crash mid-first-run leaves at most a
        vault-without-sidecar — caught as a mixed state next launch (INV-5).
        The connection is left open (the caller is now unlocked).

        ``write_sidecar=False`` creates the database and stops, leaving the
        sidecar to the caller (FIBR-0019 § 4.5 step 6/7). First-run takes that
        branch: ``key`` is the random DEK there and ``params`` describes only
        the master slot, so the flat v1 record this method would otherwise write
        does not describe the vault at all. Writing it and overwriting it a
        moment later would leave a v1 sidecar standing over a DEK-keyed database
        if creation stopped in between — unopenable, where the vault-without-
        sidecar this leaves instead is the clean mixed-state retry.
        """
        # Create the vault file owner-only BEFORE SQLCipher writes any ciphertext
        # into it, so there is never a window where the at-rest file sits at the
        # process umask (world-readable), and a failure mid-create can't leave a
        # readable file behind (INV-7). O_EXCL asserts the first-run invariant —
        # presence_state() only routes here when neither file exists.
        os.close(os.open(self._vault_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        conn = self._connect(key)
        # Mirror open()'s close-and-reset over the WHOLE build: any failure — a
        # CREATE/INSERT or the schema commit (e.g. a disk-full OSError from
        # SQLite), a migration bug, or the sidecar write — must close the
        # connection and reset self._conn, never leak an open fd / file-lock or
        # (post-commit) a live unlocked connection that defeats the
        # VaultLockedError guard. self._conn is set only after the schema commit,
        # so it stays locked on any earlier failure either way.
        try:
            # WAL for the live vault (FIBR-0025): readers no longer block the
            # import writer, so the UI stays responsive during a long import. Set
            # as the FIRST statement — while the DB is empty and no transaction is
            # open (journal_mode cannot change mid-transaction). WAL persists in the
            # DB header, so every later open() inherits it. synchronous stays at the
            # default FULL, so each commit still fsyncs the WAL — the "DB durable
            # before sidecar" ordering below (INV-5) is unaffected.
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            conn.execute(
                "INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,)
            )
            conn.execute(
                "CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO settings(key, value) VALUES ('base_currency', ?)",
                (base_currency,),
            )
            conn.execute(
                "INSERT INTO settings(key, value) VALUES ('minor_unit_exponent', ?)",
                (str(exponent),),
            )
            conn.execute(
                "CREATE TABLE transactions("
                "id INTEGER PRIMARY KEY, occurred_on TEXT NOT NULL, "
                "amount_minor INTEGER NOT NULL, description TEXT NOT NULL, "
                "created_at TEXT NOT NULL)"
            )
            conn.commit()
            self._conn = conn
            # Bring the fresh v1 baseline to the latest schema, THEN write the
            # sidecar last — so a migration failure leaves a vault-without-sidecar
            # (the clean mixed-state retry, INV-5), never a sidecar over a
            # half-migrated vault (FIBR-0005 D1/D2). The "DB durable before
            # sidecar" half relies on per-commit fsync: WAL is enabled above but
            # synchronous stays at the default FULL, so each commit still fsyncs the
            # WAL — the ordering holds. Only ALSO lowering synchronous to NORMAL
            # would need the sidecar write deferred until the DB is durably flushed.
            run_migrations(conn)
            if write_sidecar:
                self._write_sidecar(params)
        except Exception:
            self._conn = None
            conn.close()
            raise

    @machine_faults_named()
    def open(
        self,
        key: bytearray,
        *,
        in_memory_temp: bool = False,
        cipher_compat: int | None = None,
        migrate: bool = True,
    ) -> None:
        """Open the vault with the raw key; a wrong key / tamper raises here.

        Too little memory raises ``MemoryError`` and a disk that refuses raises
        ``OSError``, never a ``DatabaseError``; a damaged page under a key that
        fits raises ``DamagedDatabaseError``.

        ``in_memory_temp`` sets ``temp_store=MEMORY`` on the connection *before*
        ``run_migrations`` runs, so a restore's migration rebuilds spill no
        plaintext to a temp store (FIBR-0014 INV-1b). ``cipher_compat`` applies a
        recorded ``cipher_compatibility`` level (before ``cipher_use_hmac=ON``) so
        an older `.fbk` opens under a library whose default differs (INV-13).

        ``migrate=False`` opens WITHOUT running the schema migrations, for a
        caller asking whether the key fits rather than intending to use the
        vault. ``vault_migration._opens`` is that caller and its docstring said
        so — "a question, not a use" — while ``run_migrations`` COMMITTED schema
        writes to the live v1 database, in § 13.3 branch 3, before any rollback
        copy had been secured. INV-13 says no byte of the live pair moves until
        a verified copy exists, and this was a byte of it (FIBR-0310 P7).

        A probe that skips them still proves everything it is asked to: the
        guard read below is what decrypts and HMAC-checks page 1, so a wrong key
        or a flipped byte still raises."""
        conn = self._connect(
            key, in_memory_temp=in_memory_temp, cipher_compat=cipher_compat
        )
        try:
            with file_faults_told_apart(conn):
                # First read forces SQLCipher to decrypt + HMAC-check page 1: a wrong
                # key or a flipped body byte raises DatabaseError rather than
                # returning corrupt data (INV-1).
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
                # Convert a pre-WAL vault (created before FIBR-0025) to WAL on the LIVE
                # connection — a no-op if already WAL. Set AFTER the guard read above so
                # a wrong key still surfaces there (switching journal mode touches
                # page 1, which a wrong key cannot decrypt). SKIPPED for the transient
                # restore/backup-assembly connection (in_memory_temp): backup._install
                # moves vault.db at the file level WITHOUT its -wal sidecar, so that
                # connection must keep the self-contained rollback journal (and the
                # security-model backup-journal guarantee, FIBR-0014 INV-1).
                if not in_memory_temp:
                    conn.execute("PRAGMA journal_mode = WAL")
        except Exception:
            conn.close()
            raise
        # Close a connection this replaces rather than dropping it open.
        self.close()
        self._conn = conn
        if not migrate:
            return  # a question, not a use — see `migrate` above
        # Migrations run on unlock (design.md "Persistence"). A failure rolls
        # back inside the runner, leaving a re-openable vault at its old
        # version; drop the connection and re-raise so nothing uses a
        # half-open state (FIBR-0005 INV-4).
        try:
            with file_faults_told_apart(conn):
                run_migrations(conn)
        except Exception:
            self._conn = None
            conn.close()
            raise

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _connect(
        self,
        key: bytearray,
        *,
        in_memory_temp: bool = False,
        cipher_compat: int | None = None,
    ) -> dbapi2.Connection:
        # Default isolation_level "" → manual-commit (DBAPI), so writes are
        # delimited by an explicit commit() (INV-4a).
        conn = dbapi2.connect(str(self._vault_path))
        # Closed on any setup failure: a leaked handle can block a later rename
        # or delete of the vault on Windows (FIBR-0401).
        try:
            # Raw-key pragma MUST be the first statement. key.hex() is exactly 64
            # chars from [0-9a-f] (random or derived bytes, never user text), so
            # this interpolation has no injection surface; SQLCipher does not
            # bind-parameterise PRAGMA key. The transient hex `str` is an
            # un-wipeable copy of the key (SQLCipher's PRAGMA takes a string) — an
            # accepted best-effort gap, consistent with the D5 stance on the other
            # immutable key/password intermediates.
            conn.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
            # Apply the cipher_compatibility level right after PRAGMA key and
            # BEFORE cipher_use_hmac — a lower level resets the per-page HMAC off,
            # so setting it first then forcing HMAC ON means HMAC can never be
            # left disabled. A recorded level (FIBR-0014 INV-13) is an int, never
            # user text, and is NOT validated here: a caller that read it from a
            # file checks it against SQLCIPHER_COMPAT_ACCEPTED first. With none
            # recorded it is LIVE_VAULT_CIPHER_COMPAT, never the library default
            # (FIBR-0019 INV-14). Every create and open comes through here.
            level = LIVE_VAULT_CIPHER_COMPAT if cipher_compat is None else cipher_compat
            conn.execute(f"PRAGMA cipher_compatibility = {int(level)}")
            # Pin per-page HMAC integrity ON explicitly (FIBR-0077, revisiting
            # FIBR-0004 D4 which only *asserted* the SQLCipher-4 default). AES gives
            # confidentiality, not integrity; the HMAC is what makes a tampered page
            # fail to open (security-model INV-1/T9). Every vault is created with the
            # default ON, so pinning ON here can never mismatch an existing file — it
            # only removes the reliance on a dep default a future bump could flip
            # (global rule §5). Must be issued right after PRAGMA key, before the
            # first read, as a cipher-configuration statement.
            conn.execute("PRAGMA cipher_use_hmac = ON")
            # Enforce the transactions->accounts foreign key (FIBR-0005 D4). Set on
            # a fresh connection before its first statement: a *change* to
            # foreign_keys is a no-op mid-transaction, but once ON it stays enforced.
            conn.execute("PRAGMA foreign_keys = ON")
            # Wait up to 5s for a held lock instead of raising OperationalError
            # immediately (FIBR-0076): a second app instance or a slow backup/AV
            # holding a transient read lock serialises rather than crashing the UI.
            conn.execute("PRAGMA busy_timeout = 5000")
            # Keep temp tables / migration-rebuild scratch in memory so a restore's
            # v1→v2 transactions rebuild spills no plaintext to a temp file (INV-1b).
            # Set here, before the first read/migration, so it covers run_migrations.
            if in_memory_temp:
                conn.execute("PRAGMA temp_store = MEMORY")
        except BaseException:
            conn.close()
            raise
        return conn

    def rekey(self, new_key: bytearray) -> None:
        """Re-key the open vault in place to ``new_key`` (``PRAGMA rekey``, FIBR-0014
        D4). After it the old key no longer opens the file and the new key does,
        with data intact (spike-proven). Raises ``VaultLockedError`` if locked."""
        # new_key.hex() is 64 hex chars from random or derived bytes (never user
        # text), so this interpolation has no injection surface — same posture as
        # PRAGMA key, and the same accepted residual (security-model INV-3): the
        # hex SQL is an unwipeable copy the connection keeps referenced until it
        # closes.
        self.connection.execute(f"PRAGMA rekey = \"x'{new_key.hex()}'\"")

    def export_to(self, dest_db: Path, backup_key: bytearray) -> None:
        """ATTACH ``dest_db`` (keyed by ``backup_key``) onto the live, master-keyed
        connection and ``sqlcipher_export`` the whole vault into it (FIBR-0014 D2).

        Runs on the already-unlocked connection because only it holds the master
        key that can read the source vault. Pre-creates the target ``0o600`` (so
        SQLite doesn't create it umask-readable), sets ``temp_store=MEMORY`` so no
        plaintext spills (INV-1b), writes the backup at ``SQLCIPHER_COMPAT`` with
        HMAC on (INV-13/INV-4), DETACHes, and restores the connection's prior
        ``temp_store``. Raises ``VaultLockedError`` if locked."""
        conn = self.connection  # VaultLockedError if locked
        # Create the ATTACH target owner-only before SQLCipher writes ciphertext,
        # so it never sits at the process umask (world-readable), mirroring
        # create()'s O_EXCL 0o600 posture (INV-7).
        os.close(os.open(dest_db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        prior_temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
        attached = began = False
        try:
            conn.execute("PRAGMA temp_store = MEMORY")
            # The path is BOUND, never interpolated: an apostrophe anywhere in
            # it (an `O'Brien` home directory) is a syntax error that breaks
            # backup export and the § 13 migration's S1 permanently, for a user
            # who can do nothing about their own name. `bandit` B608 does not
            # match ATTACH, so nothing else was going to catch this.
            # The KEY stays interpolated — it is `x'<hex>'` blob syntax, which a
            # bound string parameter is not, and the hex comes from us.
            conn.execute(
                f"ATTACH DATABASE ? AS backup KEY \"x'{backup_key.hex()}'\"",
                (str(dest_db),),
            )
            attached = True
            # cipher_compatibility BEFORE cipher_use_hmac (INV-13) so HMAC-on can't
            # be reset by the level change; both on the attached `backup` schema.
            conn.execute(f"PRAGMA backup.cipher_compatibility = {SQLCIPHER_COMPAT}")
            conn.execute("PRAGMA backup.cipher_use_hmac = ON")
            # One transaction for the whole copy. Without it every table and
            # index is its own, each flushed to disk (FIBR-0543).
            conn.execute("BEGIN")
            began = True
            conn.execute("SELECT sqlcipher_export('backup')")
            conn.execute("COMMIT")
        finally:
            # Always DETACH a successful ATTACH and restore temp_store, even on a
            # mid-export failure — else a dangling `backup` schema / changed
            # temp_store would corrupt the still-open live session.
            # Only its own: a caller's open transaction makes the ATTACH refuse,
            # and that work is not this function's to undo.
            if began and conn.in_transaction:
                conn.execute("ROLLBACK")  # an open one refuses the DETACH
            if attached:
                conn.execute("DETACH DATABASE backup")
            conn.execute(f"PRAGMA temp_store = {prior_temp_store}")

    def _write_sidecar(self, params: KdfParams) -> None:
        """Atomically write the flat v1 sidecar as owner-only (coding.md § 7).

        The atomic-write mechanics live in ``crypto.write_sidecar_json``, shared
        with the v2 slots writer, so the durability and permission posture of
        the two shapes cannot drift apart (coding.md § 1.3).
        """
        write_sidecar_json(self._sidecar_path, params.to_sidecar_dict())
