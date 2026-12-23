"""FIBR-0014 — encrypted backup export/restore. Enforces tests/features/backup/spec.md.

Slice 1 covers the Deliverable-2 reuse helpers on ``Vault`` (``export_to`` /
``rekey`` / ``open(in_memory_temp, cipher_compat)``) — the D2 SQLCipher mechanics
the spike proved, now wrapped and unit-tested against a real temp vault. Higher
slices add ``BackupService`` export/restore and the UI. Every vault lives under
``tmp_path``; no network, no real financial data (testing.md § 6).
"""

import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest
import sqlcipher3
from sqlcipher3.dbapi2 import DatabaseError

import finbreak
from conftest import _PW, default_cipher_level, posix_only, raising_conn
from finbreak.crypto import (
    ARGON2_PARALLELISM_CEILING,
    SALT_LEN,
    derive_key,
    load_and_validate_params,
    read_sidecar_v2,
    sidecar_version,
)
from finbreak.errors import BackupError, KdfPolicyError, VaultLockedError
from finbreak.keywrap import SLOT_MASTER, unwrap_dek
from finbreak.migrations import LATEST_SCHEMA_VERSION
from finbreak.models import FORMAT_VERSION, SIDECAR_VERSION, KdfParams
from finbreak.services.auth import (
    ARGON2_MEMORY_KIB,
    ARGON2_PARALLELISM,
    ARGON2_TIME_COST,
    AuthService,
)
from finbreak.services.backup import (
    MANIFEST_FORMAT_VERSION,
    MIN_BACKUP_PASSWORD_LEN,
    BackupService,
    VerifyResult,
)
from finbreak.services.vault_migration import (
    MIGRATING_SUFFIX,
    rollback_copy_paths,
)
from finbreak.vault import SQLCIPHER_COMPAT, Vault, old_copy_sets

pytestmark = pytest.mark.features

KEY_LEN = 32
_SENTINEL = "SENTINEL-" + secrets.token_hex(6)
_BACKUP_PW = "backup-pass-1234"

# FIBR-0302 (INV-20) — real .fbk fixtures written by an OLDER release's own
# code, not simulated by today's. See tests/fixtures/backup_restore/README.md
# for provenance/regeneration.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_OLD_RELEASE_FIXTURE_DIR = _REPO_ROOT / "tests" / "fixtures" / "backup_restore"


def _seeded_auth(paths) -> AuthService:
    """A first-run, unlocked ``AuthService`` with a sentinel transaction seeded, so a
    backup's fidelity + no-plaintext can be checked. Locked by the caller/teardown."""
    auth = AuthService(*paths)
    auth.first_run(bytearray(_PW), "ZAR")
    conn = auth.vault.connection
    acct = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()[0]
    conn.execute(
        "INSERT INTO transactions"
        "(account_id, occurred_on, amount_minor, description, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (acct, "2026-07-01", -1234, _SENTINEL, "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()
    return auth


def _params(salt: bytes) -> KdfParams:
    return KdfParams(
        format_version=FORMAT_VERSION,
        memory_kib=ARGON2_MEMORY_KIB,
        time_cost=ARGON2_TIME_COST,
        parallelism=ARGON2_PARALLELISM,
        key_len=KEY_LEN,
        salt_len=SALT_LEN,
        salt=salt,
    )


def _make_vault(paths, *, seed: bool = True) -> tuple[Vault, bytearray]:
    """Create a fresh vault, optionally seed a sentinel transaction, and return the
    still-open (unlocked) ``Vault`` plus the raw master key used."""
    vault_path, sidecar_path = paths
    salt = bytes(range(SALT_LEN))
    params = _params(salt)
    key = derive_key(bytearray(_PW), salt, params)
    vault = Vault(vault_path, sidecar_path)
    vault.create(bytearray(key), params, "ZAR", 2)
    if seed:
        acct = vault.connection.execute("SELECT id FROM accounts LIMIT 1").fetchone()[0]
        vault.connection.execute(
            "INSERT INTO transactions"
            "(account_id, occurred_on, amount_minor, description, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (acct, "2026-07-01", -1234, _SENTINEL, "2026-01-01T00:00:00+00:00"),
        )
        vault.connection.commit()
    return vault, bytearray(key)


def test_export_to_roundtrips_via_backup_key(paths, tmp_path):
    vault, _key = _make_vault(paths)
    backup_key = bytearray(secrets.token_bytes(KEY_LEN))
    dest = tmp_path / "backup.db"

    vault.export_to(dest, backup_key)
    vault.close()

    # Reopen the exported DB with the backup key + recorded compat level.
    conn = __import__("sqlcipher3").dbapi2.connect(str(dest))
    conn.execute(f"PRAGMA key = \"x'{backup_key.hex()}'\"")
    conn.execute(f"PRAGMA cipher_compatibility = {SQLCIPHER_COMPAT}")
    conn.execute("PRAGMA cipher_use_hmac = ON")
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "schema_version" in tables and "transactions" in tables
    desc = conn.execute("SELECT description FROM transactions").fetchone()[0]
    assert desc == _SENTINEL, "every row travels into the backup DB"
    conn.close()


def test_export_to_wrong_key_fails_page_one(paths, tmp_path):
    vault, _key = _make_vault(paths)
    backup_key = bytearray(secrets.token_bytes(KEY_LEN))
    dest = tmp_path / "backup.db"
    vault.export_to(dest, backup_key)
    vault.close()

    conn = __import__("sqlcipher3").dbapi2.connect(str(dest))
    conn.execute(f"PRAGMA key = \"x'{secrets.token_bytes(KEY_LEN).hex()}'\"")
    conn.execute(f"PRAGMA cipher_compatibility = {SQLCIPHER_COMPAT}")
    conn.execute("PRAGMA cipher_use_hmac = ON")
    with pytest.raises(DatabaseError):
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    conn.close()


def test_export_to_writes_no_plaintext_and_is_owner_only(paths, tmp_path):
    vault, _key = _make_vault(paths)
    backup_key = bytearray(secrets.token_bytes(KEY_LEN))
    dest = tmp_path / "backup.db"
    vault.export_to(dest, backup_key)
    vault.close()

    assert dest.read_bytes()[:16] != b"SQLite format 3\x00", "backup is ciphertext"
    assert _SENTINEL.encode() not in dest.read_bytes(), "no plaintext row in the backup"
    if hasattr(os, "getuid"):
        assert dest.stat().st_mode & 0o777 == 0o600, "backup DB is owner-only"


def test_export_to_restores_prior_temp_store(paths, tmp_path):
    vault, _key = _make_vault(paths)
    before = vault.connection.execute("PRAGMA temp_store").fetchone()[0]
    vault.export_to(tmp_path / "backup.db", bytearray(secrets.token_bytes(KEY_LEN)))
    after = vault.connection.execute("PRAGMA temp_store").fetchone()[0]
    assert after == before, (
        "export must leave the live connection's temp_store as it was"
    )
    vault.close()


def test_FIBR0543_the_whole_export_is_one_transaction(paths, tmp_path):
    """Table by table, each was flushed on its own: 100 flushes for a small vault,
    and seconds of frozen window on a slow disk."""
    vault, _key = _make_vault(paths)
    ran: list[str] = []
    vault.connection.set_trace_callback(ran.append)
    vault.export_to(tmp_path / "backup.db", bytearray(secrets.token_bytes(KEY_LEN)))
    vault.connection.set_trace_callback(None)
    begin, commit = ran.index("BEGIN"), ran.index("COMMIT")
    assert any("sqlcipher_export" in sql for sql in ran[begin:commit])


def test_FIBR0543_a_failed_export_leaves_the_session_usable(
    paths, tmp_path, monkeypatch
):
    vault, _key = _make_vault(paths)
    real = vault.connection
    with monkeypatch.context() as scoped:
        scoped.setattr(
            vault, "_conn", raising_conn(real, "sqlcipher_export", "disk failed")
        )
        with pytest.raises(RuntimeError, match="disk failed"):
            vault.export_to(tmp_path / "a.db", bytearray(secrets.token_bytes(KEY_LEN)))
    assert not real.in_transaction
    assert [row[1] for row in real.execute("PRAGMA database_list")] == ["main"]
    vault.export_to(tmp_path / "b.db", bytearray(secrets.token_bytes(KEY_LEN)))


def test_FIBR0543_an_export_leaves_a_callers_open_transaction_alone(paths, tmp_path):
    vault, _key = _make_vault(paths)
    vault.connection.execute("BEGIN")
    vault.connection.execute("UPDATE transactions SET description = 'pending'")
    with pytest.raises(DatabaseError):
        vault.export_to(tmp_path / "a.db", bytearray(secrets.token_bytes(KEY_LEN)))
    kept = vault.connection.execute("SELECT description FROM transactions").fetchone()
    assert kept == ("pending",)


def test_export_to_on_locked_vault_raises(paths, tmp_path):
    vault, _key = _make_vault(paths)
    vault.close()  # now locked
    with pytest.raises(VaultLockedError):
        vault.export_to(tmp_path / "backup.db", bytearray(secrets.token_bytes(KEY_LEN)))


def test_rekey_old_key_fails_new_key_opens(paths):
    vault, key = _make_vault(paths)
    new_key = bytearray(secrets.token_bytes(KEY_LEN))
    vault.rekey(new_key)
    vault.close()

    vault_path, sidecar_path = paths
    with pytest.raises(DatabaseError):
        Vault(vault_path, sidecar_path).open(key)  # old key no longer opens

    reopened = Vault(vault_path, sidecar_path)
    reopened.open(bytearray(new_key))
    desc = reopened.connection.execute(
        "SELECT description FROM transactions"
    ).fetchone()[0]
    assert desc == _SENTINEL, "the new key opens the rekeyed vault with data intact"
    reopened.close()


def test_open_in_memory_temp_sets_temp_store_before_migrations(paths):
    vault, key = _make_vault(paths)
    vault.close()
    vault_path, sidecar_path = paths
    reopened = Vault(vault_path, sidecar_path)
    reopened.open(bytearray(key), in_memory_temp=True)
    assert reopened.connection.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
    reopened.close()


# --------------------------------------------------------------------------- #
# Slice 2 — BackupService.export_backup (INV-1 / INV-1b / INV-7)
# --------------------------------------------------------------------------- #
def test_INV1_fbk_is_three_entry_zip_with_no_plaintext(paths, tmp_path):
    auth = _seeded_auth(paths)
    try:
        dest = tmp_path / "my.fbk"
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)

        assert zipfile.is_zipfile(dest)
        with zipfile.ZipFile(dest) as zf:
            assert set(zf.namelist()) == {"manifest.json", "params.json", "vault.db"}
            vault_bytes = zf.read("vault.db")
        assert vault_bytes[:16] != b"SQLite format 3\x00", "backup DB is ciphertext"
        assert _SENTINEL.encode() not in dest.read_bytes(), (
            "no seeded plaintext sentinel anywhere in the .fbk"
        )
    finally:
        auth.lock()


def test_INV1_manifest_records_schema_app_and_compat(paths, tmp_path):
    auth = _seeded_auth(paths)
    try:
        dest = tmp_path / "my.fbk"
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
        with zipfile.ZipFile(dest) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            params = json.loads(zf.read("params.json"))
        assert manifest["format_version"] == MANIFEST_FORMAT_VERSION
        assert manifest["app_version"] == finbreak.__version__
        assert manifest["schema_version"] == LATEST_SCHEMA_VERSION
        assert manifest["sqlcipher_compat"] == SQLCIPHER_COMPAT
        # params.json carries a fresh per-backup salt, not the master sidecar's.
        assert set(params) == {
            "format_version",
            "memory_kib",
            "time_cost",
            "parallelism",
            "key_len",
            "salt_len",
            "salt_hex",
        }
        assert params["salt_hex"] != auth.load_params().salt.hex(), (
            "the backup salt is freshly minted (INV-3), not the master salt"
        )
    finally:
        auth.lock()


def test_INV7_export_enforces_min_backup_password(paths, tmp_path):
    auth = _seeded_auth(paths)
    try:
        dest = tmp_path / "my.fbk"
        short = "x" * (MIN_BACKUP_PASSWORD_LEN - 1)
        with pytest.raises(ValueError):
            BackupService(auth.vault, auth).export_backup(dest, short)
        assert not dest.exists(), "a rejected export writes no file"
    finally:
        auth.lock()


def test_INV7_export_wipes_backup_key_via_on_key_seam(paths, tmp_path):
    auth = _seeded_auth(paths)
    try:
        captured: list[tuple[str, bytearray]] = []
        dest = tmp_path / "my.fbk"
        BackupService(auth.vault, auth).export_backup(
            dest, _BACKUP_PW, on_key=lambda role, buf: captured.append((role, buf))
        )
        roles = [role for role, _ in captured]
        assert roles == ["backup"], "export derives only the backup key (no master)"
        _, key_buf = captured[0]
        assert bytes(key_buf) == bytes(len(key_buf)), (
            "the backup key buffer is zeroed after export returns"
        )
    finally:
        auth.lock()


def test_INV8_export_requires_unlocked_vault(paths, tmp_path):
    auth = _seeded_auth(paths)
    service = BackupService(auth.vault, auth)
    auth.lock()  # now locked
    with pytest.raises(VaultLockedError):
        service.export_backup(tmp_path / "my.fbk", _BACKUP_PW)


def test_INV14_export_refuses_intermediate_db_over_cap(tmp_path, monkeypatch):
    """FIBR-0313 M1 — export_backup applies no size cap at all on the intermediate
    ``vault.db`` it re-keys and zips: restore's ``_read_capped`` refuses anything
    over ``MAX_BACKUP_DB_BYTES``, but nothing on the export side stops a vault over
    that same cap from being written, reported "Backup saved", and then being
    unrestorable on any machine. Learns the real intermediate-DB size from an
    unconstrained export first (no size assumption baked in), then lowers the cap
    one byte below it so the SAME export must now be refused."""
    import finbreak.services.backup as backup_mod
    from finbreak.errors import BackupError

    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    try:
        dest = tmp_path / "over.fbk"
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
        with zipfile.ZipFile(dest) as zf:
            db_size = zf.getinfo("vault.db").file_size
        dest.unlink()

        monkeypatch.setattr(backup_mod, "MAX_BACKUP_DB_BYTES", db_size - 1)
        with pytest.raises(BackupError):
            BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
        assert not dest.exists(), "a refused export writes no .fbk"
        leftovers = list(tmp_path.glob("*.tmp"))
        assert leftovers == [], f"no leftover <dest>.tmp on refusal: {leftovers}"
    finally:
        auth.lock()


def test_INV14_export_allows_intermediate_db_exactly_at_cap(tmp_path, monkeypatch):
    """FIBR-0313 M1 — the boundary is symmetric with restore's ``_read_capped``
    (``file_size > cap`` is the refusal edge, never ``==``): an intermediate DB
    exactly at ``MAX_BACKUP_DB_BYTES`` still exports."""
    import finbreak.services.backup as backup_mod

    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    try:
        dest = tmp_path / "atcap.fbk"
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
        with zipfile.ZipFile(dest) as zf:
            db_size = zf.getinfo("vault.db").file_size
        dest.unlink()

        monkeypatch.setattr(backup_mod, "MAX_BACKUP_DB_BYTES", db_size)
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
        assert dest.exists(), "exactly-at-cap is allowed, symmetric with restore"
    finally:
        auth.lock()


# --------------------------------------------------------------------------- #
# Slice 3 — BackupService.restore_backup happy path (INV-2 / INV-3 / INV-5)
# --------------------------------------------------------------------------- #
_M2 = "new-master-pass-9876"


def _snapshot_tables(conn) -> dict[str, list]:
    """Every application table's full, order-independent row-set — the dynamic
    enumeration INV-2 compares (excludes sqlite_% internal tables)."""
    names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    # B608: `n` is a table name read from sqlite_master (never user input) —
    # the dynamic enumeration INV-2 mandates; not an injectable interpolation.
    return {
        n: sorted(map(str, conn.execute(f"SELECT * FROM {n}").fetchall()))  # nosec B608
        for n in names
    }


def _export_from_seed(tmp_path) -> tuple[Path, dict[str, list]]:
    """First-run + seed a source vault under tmp_path/src, export a `.fbk`, snapshot
    its tables, and lock it. Returns (fbk_path, source-table-snapshot)."""
    src = tmp_path / "src"
    src.mkdir()
    src_paths = (src / "vault.db", src / "vault.kdf.json")
    auth = _seeded_auth(src_paths)
    snapshot = _snapshot_tables(auth.vault.connection)
    fbk = tmp_path / "backup.fbk"
    BackupService(auth.vault, auth).export_backup(fbk, _BACKUP_PW)
    auth.lock()
    return fbk, snapshot


def _dest_auth(tmp_path, name="dest") -> AuthService:
    d = tmp_path / name
    d.mkdir()
    return AuthService(d / "vault.db", d / "vault.kdf.json")


def test_INV2_restore_reproduces_every_table(tmp_path):
    fbk, snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)  # empty location, no vault yet
    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)

    assert dest.unlock(bytearray(_M2, "utf-8")) is True
    try:
        assert _snapshot_tables(dest.vault.connection) == snapshot, (
            "every table's row-set is reproduced exactly"
        )
    finally:
        dest.lock()


def test_FIBR0404_a_restore_leaves_no_assembly_directory(tmp_path):
    """The assembly dir holds a complete vault under the new master password,
    so an ordinary restore must remove it (the crash case is FIBR-0337 M4's)."""
    from finbreak.vault import RESTORE_ASSEMBLY_PREFIX

    fbk, _snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)
    left = list(dest.vault.vault_path.parent.glob(RESTORE_ASSEMBLY_PREFIX + "*"))
    assert left == [], left


def test_FIBR0404_a_failed_tidy_after_a_good_restore_is_not_a_failure(
    tmp_path, monkeypatch
):
    """The restore assembles the new vault in a temp dir and installs it; the
    dir's removal ran inside the try that turns every OSError into BackupError,
    so a removal that failed AFTER the install - a handle still open on Windows -
    told the user "Restore failed ... unchanged" over a vault that HAD been
    replaced. Tidying is best-effort; the restore stands."""
    import shutil

    fbk, snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)

    def _busy(*a, **k):
        raise OSError("the directory is in use")

    with monkeypatch.context() as patched:  # not undo(): that lifts the
        patched.setattr(shutil, "rmtree", _busy)  # suite-wide redirects too
        BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)

    assert dest.unlock(bytearray(_M2, "utf-8")) is True
    try:
        assert _snapshot_tables(dest.vault.connection) == snapshot
    finally:
        dest.lock()


def test_INV3_separate_password_recovers_without_old_master(tmp_path):
    fbk, _snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)

    # The restored vault opens under the NEW master, and the OLD master fails.
    assert dest.unlock(bytearray(_M2, "utf-8")) is True
    dest.lock()
    assert dest.unlock(bytearray(_PW)) is False, (
        "the old master never opens the restore"
    )
    assert dest._key is None


def test_INV5_existing_vault_moved_aside_not_destroyed(tmp_path):
    fbk, _snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    # Give dest its OWN pre-existing vault first (a different master), then restore.
    dest.first_run(bytearray(b"the original dest master"), "USD")
    dest.lock()

    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)

    olds = list((tmp_path / "dest").glob("*.old"))
    assert len(olds) == 2, f"the old vault.db + sidecar are kept as *.old: {olds}"
    # The active vault is the RESTORED one: opens under M2, the old dest master fails.
    assert dest.unlock(bytearray(_M2, "utf-8")) is True
    dest.lock()
    assert dest.unlock(bytearray(b"the original dest master")) is False


def test_INV5_failure_after_move_aside_puts_the_old_pair_back(tmp_path):
    fbk, _snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    dest.first_run(bytearray(b"the original dest master"), "USD")
    dest.lock()

    before = {p.name: p.read_bytes() for p in (tmp_path / "dest").iterdir()}

    def boom(role: str, buf: bytearray) -> None:
        if role == "post_move_aside":
            olds = list((tmp_path / "dest").glob("*.old"))
            assert len(olds) == 2, "the old pair is aside before the install"
            raise RuntimeError("injected failure right after the move-aside")

    with pytest.raises(RuntimeError):
        BackupService(dest.vault, dest).restore_backup(
            fbk, _BACKUP_PW, _M2, on_key=boom
        )

    after = {p.name: p.read_bytes() for p in (tmp_path / "dest").iterdir()}
    assert after == before, "the original pair is back in place, unchanged (INV-5)"


def test_FIBR0570_the_undo_flushes_before_the_old_database_goes_back(
    tmp_path, monkeypatch
):
    """The renames of an undo are not ordered on disk until the folder is
    flushed, so a power cut could keep the database's and lose the sidecar's."""
    import finbreak.services.backup as backup_mod

    fbk, _snapshot = _export_from_seed(tmp_path)
    auth, d, _vb, _sb = _dest_with_vault(tmp_path)
    events: list[str] = []
    real_replace, real_flush = backup_mod.os.replace, backup_mod.fsync_dir

    def replace(src, dst):
        real_replace(src, dst)
        if Path(src).suffix == ".old":
            events.append(Path(dst).name)

    def flush(directory):
        events.append("flush")
        real_flush(directory)

    def boom(role: str, buf: bytearray) -> None:
        if role == "post_move_aside":
            events.clear()
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup_mod.os, "replace", replace)
    monkeypatch.setattr(backup_mod, "fsync_dir", flush)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(
            fbk, _BACKUP_PW, _M2, on_key=boom
        )
    assert events == ["vault.kdf.json", "flush", "vault.db", "flush"], events


def test_FIBR0570_a_lone_journal_that_cannot_go_back_is_no_old_vault(
    tmp_path, monkeypatch
):
    """With only an orphan journal moved aside, a failed undo must not say an
    old vault is kept in ``.old`` files: there is none."""
    import finbreak.services.backup as backup_mod

    fbk, _snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    (tmp_path / "dest" / "vault.db-wal").write_bytes(b"orphan")
    real_replace = backup_mod.os.replace

    def replace(src, dst):
        if Path(src).name.endswith(".old-wal"):
            raise OSError(5, "Input/output error")
        real_replace(src, dst)

    def boom(role: str, buf: bytearray) -> None:
        if role == "post_move_aside":
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup_mod.os, "replace", replace)
    with pytest.raises(BackupError):
        BackupService(dest.vault, dest).restore_backup(
            fbk, _BACKUP_PW, _M2, on_key=boom
        )
    assert dest.state() == "first_run"


@posix_only
def test_INV15_install_fsyncs_files_and_each_distinct_parent_dir(tmp_path, monkeypatch):
    """FIBR-0313 M2 — ``_install``'s final ``os.replace(new_db, real_db)`` /
    ``os.replace(new_sidecar, real_sidecar)`` fsync NEITHER the source files nor
    their containing directories, though ``export_backup`` does both
    (``fsync_dir(dest.parent)`` after its own ``os.replace``) and
    ``vault_migration.fsync_file`` exists for the file half. ``vault_path`` and
    ``sidecar_path`` are injected independently on ``Vault``, so this dest
    deliberately does NOT share a parent between them — a fix that fsyncs only
    "the" directory once would leave one of the two undone. Identifies the
    installed files by INODE (stable across the os.replace rename, whichever
    side of it the fsync lands on) and the directories by their resolved path."""
    import finbreak.services.backup as backup_mod

    fbk, _snapshot = _export_from_seed(tmp_path)

    db_dir = tmp_path / "dest_db"
    sidecar_dir = tmp_path / "dest_sidecar"
    db_dir.mkdir()
    sidecar_dir.mkdir()
    dest = AuthService(db_dir / "vault.db", sidecar_dir / "vault.kdf.json")

    dir_fsyncs: list[Path] = []
    file_fsync_ids: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def recording_fsync(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            dir_fsyncs.append(Path(os.readlink(f"/proc/self/fd/{fd}")).resolve())
        else:
            file_fsync_ids.append((st.st_dev, st.st_ino))
        return real_fsync(fd)

    monkeypatch.setattr(backup_mod.os, "fsync", recording_fsync)
    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)
    dest.lock()

    installed_db = db_dir / "vault.db"
    installed_sidecar = sidecar_dir / "vault.kdf.json"
    installed_db_id = (installed_db.stat().st_dev, installed_db.stat().st_ino)
    installed_sidecar_id = (
        installed_sidecar.stat().st_dev,
        installed_sidecar.stat().st_ino,
    )

    assert installed_db_id in file_fsync_ids, (
        "the installed vault.db must be fsynced as a FILE at some point during "
        "_install (before or after the rename — the inode is the same either "
        "side of it).\n"
        f"  expected: {installed_db_id} (the installed vault.db's (dev, ino)) "
        "among the fsync'd files\n"
        f"  actual:   {file_fsync_ids}"
    )
    assert installed_sidecar_id in file_fsync_ids, (
        "the installed sidecar must be fsynced as a FILE too.\n"
        f"  expected: {installed_sidecar_id} among the fsync'd files\n"
        f"  actual:   {file_fsync_ids}"
    )
    assert db_dir.resolve() in dir_fsyncs, (
        "the database's own parent directory must be fsynced after install.\n"
        f"  expected: {db_dir.resolve()} among the fsync'd directories\n"
        f"  actual:   {dir_fsyncs}"
    )
    assert sidecar_dir.resolve() in dir_fsyncs, (
        "the sidecar's own parent directory must ALSO be fsynced — it is a "
        "DIFFERENT directory from the database's here, and a fix that fsyncs "
        "only one shared 'the' directory leaves this one durable-blind.\n"
        f"  expected: {sidecar_dir.resolve()} among the fsync'd directories\n"
        f"  actual:   {dir_fsyncs}"
    )


@posix_only
def test_INV15_move_aside_dir_fsynced_before_post_move_aside_seam(
    tmp_path, monkeypatch
):
    """FIBR-0313 M2 — the ``*.old`` move-aside pair created just above the
    ``on_key("post_move_aside", ...)`` seam is never directory-fsynced before
    that seam fires. The seam's whole purpose (INV-5) is that the old pair is
    "already safely aside" at that point, so a crash between the move-aside and
    its own directory fsync can still lose the recoverable ``*.old`` pair even
    though the seam already promised it survived. Asserts ORDER: a directory
    fsync of the aside pair's parent must appear in the recorded event list
    before the seam fires, not merely that both eventually happen."""
    import finbreak.services.backup as backup_mod

    fbk, _snapshot = _export_from_seed(tmp_path)
    auth, d, _vb, _sb = _dest_with_vault(tmp_path)

    events: list[str] = []
    real_fsync = os.fsync
    aside_dir = d.resolve()

    def recording_fsync(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            path = Path(os.readlink(f"/proc/self/fd/{fd}")).resolve()
            if path == aside_dir:
                events.append("fsync_dir:aside_parent")
        return real_fsync(fd)

    def seam(role: str, buf: bytearray) -> None:
        if role == "post_move_aside":
            events.append("seam:post_move_aside")
            raise RuntimeError("stop right at the seam")

    monkeypatch.setattr(backup_mod.os, "fsync", recording_fsync)

    with pytest.raises(RuntimeError):
        BackupService(auth.vault, auth).restore_backup(
            fbk, _BACKUP_PW, _M2, on_key=seam
        )

    dir_events = [e for e in events if e == "fsync_dir:aside_parent"]
    assert dir_events, (
        "expected the *.old pair's directory to be fsynced before the "
        "post_move_aside seam fires; no such directory fsync was recorded "
        "before the restore stopped at the seam.\n"
        f"  expected: at least one 'fsync_dir:aside_parent' entry\n"
        f"  actual:   {events}"
    )
    assert events.index(dir_events[0]) < events.index("seam:post_move_aside"), (
        "the *.old pair's directory fsync must happen BEFORE the "
        "post_move_aside seam fires — INV-5's premise is that the old pair is "
        "already safely aside at that seam, which a fsync landing after it "
        "would falsify.\n"
        "  expected: 'fsync_dir:aside_parent' before 'seam:post_move_aside'\n"
        f"  actual order: {events}"
    )


def test_INV16_restore_refuses_while_live_vault_is_open(tmp_path):
    """FIBR-0014 INV-8 says restore is pre-login only, and ``_install``'s final
    ``os.replace(new_db, real_db)`` assumes ``self._vault``'s files are not the
    backing store of an open connection: on Windows that assumption failing
    raises loudly (``PermissionError``), but on POSIX the rename SUCCEEDS while
    the still-open connection goes on reading/writing the now-detached inode —
    silent divergence, no error at all. ``restore_backup`` today has no
    precondition that catches this itself; it currently relies entirely on its
    one caller (the pre-login screen) never calling it with a vault open.

    Locks the OUTCOME, not the mechanism: called against an OPEN live vault,
    ``restore_backup`` must refuse with ``BackupError`` *before* touching disk.
    A fix that raises only *after* already moving the live vault aside (or
    after installing the restored one) must still fail this test — the
    move-aside / byte-identity assertions below exist so that a "raises, but
    too late" fix does not pass it."""
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    # _dest_with_vault leaves the vault LOCKED; re-open it so the live vault is
    # OPEN at the moment restore is attempted -- the one state no existing test
    # in this suite covers (measured: every restore_backup call elsewhere in
    # this file, and the sole production caller, enters with the vault closed).
    assert auth.unlock(bytearray(b"the original dest master")) is True
    own_snapshot = _snapshot_tables(auth.vault.connection)

    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)

    # Nothing on disk moved or changed -- not the *.old move-aside, not the
    # live vault.db/sidecar bytes themselves.
    _assert_unchanged(d, vb, sb)

    # And the live vault is still functionally what it was: whatever state the
    # refusal leaves the connection in, it must still open under its ORIGINAL
    # password and hold its ORIGINAL rows -- never any part of the restore.
    if auth._key is not None:
        auth.lock()
    assert auth.unlock(bytearray(b"the original dest master")) is True, (
        "the live vault must still open under its original password"
    )
    assert _snapshot_tables(auth.vault.connection) == own_snapshot, (
        "the live vault's rows must be exactly what they were before the "
        "refused restore attempt"
    )
    auth.lock()


def test_INV17_second_restore_prunes_older_old_set_keeps_newest(tmp_path):
    """FIBR-0318 Q4 -- nothing in ``src/`` ever unlinks a ``*.old`` set
    (``BackupService._install`` only ever MOVES one into place), so repeated
    restores accumulate full encrypted vault copies indefinitely. FIBR-0014
    INV-5 requires the set to exist; no document says for how long. The
    decision this locks: a SUCCESSFUL restore prunes OLDER ``*.old`` sets,
    keeping only the most recent one -- and does NOT prune the set it just
    created, which is the user's own "I restored the wrong backup" undo
    window (the same crash window INV-5's prose already protects, stretched
    to human timescale).

    Two restores into the same dest, back to back. The first leaves the
    ORIGINAL vault's ``*.old`` set (set A) on disk -- confirmed as a
    precondition, not assumed. The second restore must remove set A and
    leave only the set it just created (set B, the just-superseded M1
    vault) -- identified by a straight before/after directory diff, so the
    check does not depend on the stamp format or any glob a fix might
    choose (`*.old*` is the pre-existing naming from `_install`, unchanged
    by this decision; only which sets SURVIVE is what Q4 decides).

    Asserting "exactly one set remains" is not enough -- a fix that deletes
    the WRONG set (drops what it just created and keeps the stale one, or
    prunes both) would still pass a bare count. So the surviving set is
    also proven to be the right one: intact and still openable under M1,
    the password that was in force immediately before the second restore
    -- not M2 (the brand new master the second restore just installed), and
    not the ORIGINAL dest master (set A's password, which must be gone).
    """
    fbk1, _snap1 = _export_from_seed(tmp_path)
    # _dest_with_vault's master password is "the original dest master".
    auth, d, _vb0, _sb0 = _dest_with_vault(tmp_path)

    M1 = "restore-one-new-master"
    BackupService(auth.vault, auth).restore_backup(fbk1, _BACKUP_PW, M1)
    old_after_r1 = {p.name for p in d.glob("*.old*")}
    assert old_after_r1, "precondition: restore #1 must leave an *.old set behind"

    # A second, independent backup -- _export_from_seed hardcodes tmp_path/"src"
    # for the source vault, already used above, so build this one by hand under
    # its own directory rather than colliding with it.
    src2 = tmp_path / "src2"
    src2.mkdir()
    src2_auth = _seeded_auth((src2 / "vault.db", src2 / "vault.kdf.json"))
    fbk2 = tmp_path / "backup2.fbk"
    BackupService(src2_auth.vault, src2_auth).export_backup(fbk2, _BACKUP_PW)
    src2_auth.lock()
    M2 = "restore-two-new-master"
    BackupService(auth.vault, auth).restore_backup(fbk2, _BACKUP_PW, M2)
    old_after_r2 = {p.name for p in d.glob("*.old*")}

    stale_from_set_a = old_after_r1 & old_after_r2
    assert not stale_from_set_a, (
        "a second successful restore must prune the OLDER *.old set (from "
        "the original vault M1's restore just superseded), not just add to "
        "it -- repeated restores must not accumulate indefinitely\n"
        f"  still present from the first restore's *.old set: "
        f"{sorted(stale_from_set_a)}"
    )
    set_b = old_after_r2 - old_after_r1
    assert set_b, (
        "the *.old set THIS restore just created must survive -- it is the "
        "user's own undo window for 'I restored the wrong backup', not "
        "something a restore prunes about itself"
    )

    # set_b is proven to be the RIGHT survivor, not merely A survivor: it must
    # be the moved-aside M1 vault, still openable under M1.
    db_names = [n for n in set_b if n.startswith("vault.db.") and n.endswith(".old")]
    sidecar_names = [
        n for n in set_b if n.startswith("vault.kdf.json.") and n.endswith(".old")
    ]
    assert len(db_names) == 1 and len(sidecar_names) == 1, (
        "expected exactly one surviving *.old vault.db + one sidecar in the "
        f"newly-created set, got db={db_names} sidecar={sidecar_names}"
    )
    recovery = tmp_path / "recovered_from_old"
    recovery.mkdir()
    recovered_db = recovery / "vault.db"
    recovered_sidecar = recovery / "vault.kdf.json"
    recovered_db.write_bytes((d / db_names[0]).read_bytes())
    recovered_sidecar.write_bytes((d / sidecar_names[0]).read_bytes())

    recovered_auth = AuthService(recovered_db, recovered_sidecar)
    assert recovered_auth.unlock(bytearray(M1, "utf-8")) is True, (
        "the surviving *.old set must be the M1 vault the second restore "
        "just moved aside -- it did not open under M1, the password in "
        "force immediately before that restore"
    )
    assert _snapshot_tables(recovered_auth.vault.connection) == _snap1, (
        "the surviving *.old set's rows must be exactly M1's vault's rows"
    )
    recovered_auth.lock()


# --------------------------------------------------------------------------- #
# Slice 4 — restore fail-closed + safe-zip + INV-11 / INV-13
#
# The guards these pin (safe-zip read, manifest version/compat gates, KDF-floor
# re-validation) landed on the restore critical path in slice 3; slice 4 locks in
# the fail-closed + no-disk-change behaviour explicitly (money/crypto surface).
# --------------------------------------------------------------------------- #
# Audit 2026-09-27 row 24 — the prune kept the lexically NEWEST stamp, not the
# set this restore made, so two ordinary events deleted the copy INV-5 promises.
_FAR_FUTURE = "29991231T235959999999"
_LONG_AGO = "20200101T000000000000"


def _stamp_set(d: Path, stamp: str, *, db: bool = True, sidecar: bool = True):
    """Move the live pair aside under ``stamp``, as `_install` would."""
    if db:
        (d / "vault.db").replace(d / f"vault.db.{stamp}.old")
    if sidecar:
        (d / "vault.kdf.json").replace(d / f"vault.kdf.json.{stamp}.old")


def test_row24_a_clock_set_back_does_not_prune_the_set_just_made(tmp_path):
    """A set stamped in the "future" (the clock has since been set back) sorted
    last, so it survived and the set this restore had just created was
    deleted."""
    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vault_bytes, _sb = _dest_with_vault(tmp_path)
    shutil.copy(d / "vault.db", tmp_path / "stale.db")
    shutil.copy(d / "vault.kdf.json", tmp_path / "stale.kdf.json")
    # A stale set whose stamp sorts after anything this clock will produce.
    shutil.copy(tmp_path / "stale.db", d / f"vault.db.{_FAR_FUTURE}.old")
    shutil.copy(tmp_path / "stale.kdf.json", d / f"vault.kdf.json.{_FAR_FUTURE}.old")
    before = {p.name for p in d.glob("*.old*")}

    BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)

    made = {p.name for p in d.glob("*.old*")} - before
    assert any(n.startswith("vault.db.") for n in made), (
        "the set this restore made survives the prune"
    )
    kept_db = next(d / n for n in made if n.startswith("vault.db."))
    assert kept_db.read_bytes() == vault_bytes, "and it is the vault it replaced"


def test_FIBR0576_a_lone_sidecar_is_no_vault_to_ask_about(tmp_path):
    """It opens nothing, and a prune that stops half-way can leave one."""
    auth, d, _vb, sidecar_bytes = _dest_with_vault(tmp_path)
    (d / f"vault.kdf.json.{_LONG_AGO}.old").write_bytes(sidecar_bytes)
    assert not BackupService(auth.vault, auth).restore_would_delete_an_old_copy()


@pytest.mark.parametrize("old", ["29991231T235959", "29991231T235959000000", "mycopy"])
def test_FIBR0575_a_new_stamp_sorts_after_every_older_one(tmp_path, old):
    """Both widths a stamp has had; a name that is no stamp is passed over."""
    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, _vb, _sb = _dest_with_vault(tmp_path)
    (d / f"vault.db.{old}.old").write_bytes(b"older")
    service = BackupService(auth.vault, auth)
    stamp = service._new_stamp()
    assert re.fullmatch(r"[0-9]{8}T[0-9]{12}", stamp), stamp
    assert (stamp > old) is (old != "mycopy"), stamp


@pytest.mark.parametrize(
    ("code", "error"),
    [(13, "BackupStorageError"), (10, "BackupWriteError"), (8, "BackupWriteError")]
    + [(14, "BackupWriteError"), (266, "BackupWriteError"), (26, "BackupError")],
)
def test_FIBR0575_a_sqlite_disk_error_names_the_disk(
    tmp_path, monkeypatch, code, error
):
    """Read-only and cannot-open blamed the file and password, and an I/O error said
    there was not enough free space."""
    from finbreak.errors import BackupError as Base

    fbk, _snap = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)

    class Fault(DatabaseError):
        sqlite_errorcode = code

    def fail(*a, **k):
        raise Fault("disk")

    monkeypatch.setattr(BackupService, "_open_backup_vault", fail)
    with pytest.raises(Base) as caught:
        BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)
    assert type(caught.value).__name__ == error


def test_FIBR0575_the_undo_flushes_the_removed_database_first(tmp_path, monkeypatch):
    """The restored database and the old sidecar together pass for a healthy vault,
    so a power cut may not keep the second and lose the first's removal."""
    import finbreak.services.backup as backup_mod

    fbk, _snapshot = _export_from_seed(tmp_path)
    auth, d, _vb, _sb = _dest_with_vault(tmp_path)
    events: list[str] = []
    real_replace, real_flush = backup_mod.os.replace, backup_mod.fsync_dir

    def replace(src, dst):
        if Path(dst) == d / "vault.kdf.json" and Path(src).suffix != ".old":
            events.clear()
            raise OSError(5, "Input/output error")
        real_replace(src, dst)
        events.append(Path(dst).name)

    def flush(directory):
        real_flush(directory)
        events.append("flush" if not (d / "vault.db").exists() else "late flush")

    monkeypatch.setattr(backup_mod.os, "replace", replace)
    monkeypatch.setattr(backup_mod, "fsync_dir", flush)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    assert events[:2] == ["flush", "vault.kdf.json"], events


@pytest.mark.parametrize("live", ["whole", "database only", "none"])
@pytest.mark.parametrize("older", [0, 1, 2])
def test_FIBR0576_the_question_matches_what_the_restore_deletes(tmp_path, live, older):
    """Asked exactly when a whole older set goes: silence would lose a vault, and
    a false alarm teaches the user to click through."""
    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vault_bytes, sidecar_bytes = _dest_with_vault(tmp_path)
    for year in range(older):
        stamp = f"200{year}0101T000000000000"
        (d / f"vault.db.{stamp}.old").write_bytes(vault_bytes)
        (d / f"vault.kdf.json.{stamp}.old").write_bytes(sidecar_bytes)
    if live != "whole":
        (d / "vault.kdf.json").unlink()
    if live == "none":
        (d / "vault.db").unlink()
    before = set(d.glob("vault.kdf.json.*.old"))
    service = BackupService(auth.vault, auth)

    asks = service.restore_would_delete_an_old_copy()
    service.restore_backup(fbk, _BACKUP_PW, _M2)

    deleted = before - set(d.glob("vault.kdf.json.*.old"))
    assert asks == bool(deleted), deleted


def test_row24_a_retry_after_a_partial_install_keeps_the_original(tmp_path):
    """A first restore moved the original pair aside and then failed installing
    the sidecar, leaving the restored database alone. The retry moved that
    orphan aside (a set with no sidecar), installed, and pruned — deleting the
    user's original vault in favour of the orphan."""
    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vault_bytes, sidecar_bytes = _dest_with_vault(tmp_path)
    _stamp_set(d, _LONG_AGO)  # the original pair, moved aside by attempt one
    shutil.copy(d / f"vault.db.{_LONG_AGO}.old", d / "vault.db")  # the orphan
    assert not (d / "vault.kdf.json").exists(), "precondition: no live sidecar"

    BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)

    assert (d / f"vault.db.{_LONG_AGO}.old").read_bytes() == vault_bytes
    assert (d / f"vault.kdf.json.{_LONG_AGO}.old").read_bytes() == sidecar_bytes


def _rebuild_fbk(src: Path, dest: Path, *, manifest=None, params=None, extra=None):
    """Copy ``src`` into ``dest`` with optional manifest/params field overrides and
    optional extra entries, to synthesise a tampered `.fbk`."""
    with zipfile.ZipFile(src) as zf:
        m = json.loads(zf.read("manifest.json"))
        p = json.loads(zf.read("params.json"))
        db = zf.read("vault.db")
    if manifest:
        m.update(manifest)
    if params:
        p.update(params)
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("manifest.json", json.dumps(m))
        zf.writestr("params.json", json.dumps(p))
        zf.writestr("vault.db", db, compress_type=zipfile.ZIP_STORED)
        for name, data in (extra or {}).items():
            zf.writestr(name, data)


def _dest_with_vault(tmp_path, name="dest"):
    """A dest location holding a pre-existing first-run vault. Returns
    (auth, dest_dir, vault_bytes, sidecar_bytes) for byte-identity assertions."""
    d = tmp_path / name
    d.mkdir()
    auth = AuthService(d / "vault.db", d / "vault.kdf.json")
    auth.first_run(bytearray(b"the original dest master"), "USD")
    auth.lock()
    return (
        auth,
        d,
        (d / "vault.db").read_bytes(),
        (d / "vault.kdf.json").read_bytes(),
    )


def _assert_unchanged(dest_dir, vault_bytes, sidecar_bytes):
    assert (dest_dir / "vault.db").read_bytes() == vault_bytes, (
        "vault.db is byte-identical"
    )
    assert (dest_dir / "vault.kdf.json").read_bytes() == sidecar_bytes, (
        "sidecar unchanged"
    )
    assert list(dest_dir.glob("*.old")) == [], "no move-aside on a failed restore"


def test_INV4_wrong_backup_password_fails_closed(tmp_path):
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(fbk, "wrong-backup-pw!!", _M2)
    _assert_unchanged(d, vb, sb)


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda p: p.write_bytes(b"not a zip at all"),
        lambda p: p.write_bytes(p.read_bytes()[: len(p.read_bytes()) // 2]),  # truncate
    ],
    ids=["non-zip", "truncated"],
)
def test_INV4_corrupt_or_truncated_fails_closed(tmp_path, corrupt):
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    corrupt(fbk)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_INV4_bad_format_version_fails_closed(tmp_path):
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    bad = tmp_path / "bad.fbk"
    _rebuild_fbk(fbk, bad, manifest={"format_version": MANIFEST_FORMAT_VERSION + 1})
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_INV6a_newer_schema_manifest_refused_before_disk_change(tmp_path):
    from finbreak.errors import BackupError
    from finbreak.migrations import LATEST_SCHEMA_VERSION

    fbk, _snap = _export_from_seed(tmp_path)
    newer = tmp_path / "newer.fbk"
    _rebuild_fbk(fbk, newer, manifest={"schema_version": LATEST_SCHEMA_VERSION + 1})
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(newer, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_INV11_below_floor_params_refused_before_any_key(tmp_path):
    from finbreak.errors import BackupError
    from finbreak.services.auth import ARGON2_MEMORY_KIB

    fbk, _snap = _export_from_seed(tmp_path)
    weak = tmp_path / "weak.fbk"
    _rebuild_fbk(fbk, weak, params={"memory_kib": ARGON2_MEMORY_KIB - 1})
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    captured: list[str] = []
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(
            weak, _BACKUP_PW, _M2, on_key=lambda role, buf: captured.append(role)
        )
    assert captured == [], "no key is derived when the params are below the floor"
    _assert_unchanged(d, vb, sb)


@pytest.mark.parametrize(
    "extra",
    [
        {"../evil.txt": b"traversal"},
        {"extra.txt": b"an unexpected fourth entry"},
    ],
    ids=["traversal-name", "extra-entry"],
)
def test_INV12_unsafe_zip_refused(tmp_path, extra):
    """Both are refused by the exact entry-set check, which runs first: a
    traversal name is a fourth entry, so the unsafe-name check after it is
    never reached by this case."""
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    bad = tmp_path / "bad.fbk"
    _rebuild_fbk(fbk, bad, extra=extra)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError, match="unexpected / missing / duplicate"):
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_INV12_oversized_manifest_entry_refused(tmp_path):
    from finbreak.errors import BackupError
    from finbreak.services.backup import MAX_MANIFEST_BYTES

    fbk, _snap = _export_from_seed(tmp_path)
    bad = tmp_path / "bomb.fbk"
    # A params.json padded past the tight manifest cap (the real bomb vector).
    _rebuild_fbk(fbk, bad, params={"pad": "A" * (MAX_MANIFEST_BYTES + 1)})
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_INV12_deflate_bomb_refused_on_the_ratio(tmp_path, monkeypatch):
    """FIBR-0212 — INV-12 requires "a suspicious ``file_size / compress_size`` ratio"
    to be rejected, and it was not implemented. The ZIP_STORED note in the code
    covers files finbreak WRITES; a restore reads an untrusted file, and
    ``_read_capped`` never inspected ``compress_type``. MEASURED here: a small
    hostile ``.fbk`` whose ``vault.db`` is deflated zeros inflates to the 512 MiB
    cap in RAM, pre-login. The declared size is honest, so only the ratio catches
    it.

    The cap is lowered to 4 MiB for the test: ``_read_fbk`` reads it at call
    time, and building the bomb at the real 512 MiB cost seconds and a large
    memory spike for the same ratio check."""
    import finbreak.services.backup as backup_mod
    from finbreak.errors import BackupError

    cap = 4 * 1024 * 1024
    fbk, _snap = _export_from_seed(tmp_path)
    monkeypatch.setattr(backup_mod, "MAX_BACKUP_DB_BYTES", cap)
    bomb = tmp_path / "bomb.fbk"
    with zipfile.ZipFile(fbk) as zf:
        m, p = zf.read("manifest.json"), zf.read("params.json")
    with zipfile.ZipFile(bomb, "w") as zf:
        zf.writestr("manifest.json", m)
        zf.writestr("params.json", p)
        # Zeros deflate ~1000:1, so this is a few KB on disk.
        zf.writestr("vault.db", b"\0" * cap, compress_type=zipfile.ZIP_DEFLATED)
    assert bomb.stat().st_size < cap // 100, "the bomb file itself is small"

    auth, d, vb, sb = _dest_with_vault(tmp_path)
    # `match=` is load-bearing: the declared file_size is exactly the cap, so the
    # `file_size > cap` gate does NOT fire, and without the ratio check the restore
    # inflates the whole cap and *still* raises BackupError from the downstream
    # "this isn't a vault" failure — a green that proves nothing (measured).
    with pytest.raises(BackupError, match="compression ratio"):
        BackupService(auth.vault, auth).restore_backup(bomb, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


@posix_only
def test_INV7_export_temp_refuses_a_pre_planted_file(tmp_path):
    """FIBR-0212 — ``_write_fbk`` opened its temp O_TRUNC, so an attacker who
    pre-creates ``dest.fbk.tmp`` (mode 0666) in a shared export dir has it filled
    and renamed into place: the user's backup is then attacker-owned and
    world-readable. O_NOFOLLOW stops only the symlink case. Its sibling
    ``_write_owner_only`` in the same file already used O_EXCL, as does
    ``pdf_export`` since FIBR-0204. Since FIBR-0436 the temp is a random
    ``mkstemp`` name, so a planted file at the old name is never even opened."""
    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    dest = tmp_path / "out.fbk"

    planted = dest.with_name(dest.name + ".tmp")
    planted.touch(mode=0o666)
    planted.chmod(0o666)  # touch() honours the umask; force the hostile mode

    BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
    auth.lock()

    mode = dest.stat().st_mode & 0o777
    assert mode == 0o600, f"the backup is owner-only, not {oct(mode)}"


@posix_only
def test_INV7_export_fsyncs_the_destination_directory(tmp_path, monkeypatch):
    """FIBR-0212 — ``_write_fbk`` fsyncs the FILE, then ``os.replace``s it. POSIX
    does not guarantee the directory ENTRY reaches stable storage, so a power loss
    after "Backup saved" can leave no dest at all — on the one artifact whose whole
    purpose is surviving a disaster. Asserts the destination's own folder is fsynced
    after the rename."""
    import finbreak.services.backup as backup_mod

    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    dest = tmp_path / "out.fbk"

    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace
    folder = dest.parent.stat()

    def recording_fsync(fd):
        real_fsync(fd)
        if os.path.samestat(os.fstat(fd), folder):
            events.append("folder flushed")

    def recording_replace(a, b, *args, **kwargs):
        real_replace(a, b, *args, **kwargs)
        if Path(b) == dest:
            events.append("renamed into place")

    with monkeypatch.context() as scoped:
        scoped.setattr(backup_mod.os, "fsync", recording_fsync)
        scoped.setattr(backup_mod.os, "replace", recording_replace)
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
    auth.lock()

    assert events[-2:] == ["renamed into place", "folder flushed"], (
        f"the destination folder is not flushed after the rename: {events}"
    )


def test_INV12_large_legit_db_restores(tmp_path):
    from finbreak.services.backup import MAX_MANIFEST_BYTES

    # Seed a vault whose DB exceeds the TIGHT manifest cap, proving vault.db is read
    # under the generous MAX_BACKUP_DB_BYTES, not the manifest cap.
    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    conn = auth.vault.connection
    acct = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()[0]
    for i in range(400):
        conn.execute(
            "INSERT INTO transactions"
            "(account_id, occurred_on, amount_minor, description, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (acct, "2026-07-01", i, "x" * 400, "2026-01-01T00:00:00+00:00"),
        )
    conn.commit()
    fbk = tmp_path / "big.fbk"
    BackupService(auth.vault, auth).export_backup(fbk, _BACKUP_PW)
    auth.lock()
    with zipfile.ZipFile(fbk) as zf:
        assert zf.getinfo("vault.db").file_size > MAX_MANIFEST_BYTES, (
            "DB exceeds tight cap"
        )

    dest = _dest_auth(tmp_path, "big-dest")
    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)
    assert dest.unlock(bytearray(_M2, "utf-8")) is True
    dest.lock()


def test_INV13_wrong_cipher_compat_refused(tmp_path):
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    bad = tmp_path / "compat3.fbk"
    _rebuild_fbk(
        fbk, bad, manifest={"sqlcipher_compat": 3}
    )  # a lower level resets HMAC
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    # Without the allowlist the open at level 3 fails on page 1 and still raises
    # BackupError, so the guard is pinned by its message and by no key derived.
    captured: list[str] = []
    with pytest.raises(BackupError, match="cipher-compatibility"):
        BackupService(auth.vault, auth).restore_backup(
            bad, _BACKUP_PW, _M2, on_key=lambda role, buf: captured.append(role)
        )
    assert captured == [], "no key is derived for an unsupported compat level"
    _assert_unchanged(d, vb, sb)


@pytest.mark.parametrize("compat", [[], {}], ids=["list", "object"])
def test_row22_unhashable_cipher_compat_refused(tmp_path, compat):
    """Audit 2026-09-27 row 22: a list or object compat level raised TypeError
    from the frozenset membership test before `isinstance` could refuse it."""
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    bad = tmp_path / "compat-unhashable.fbk"
    _rebuild_fbk(fbk, bad, manifest={"sqlcipher_compat": compat})
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_row22_an_encrypted_zip_entry_is_refused(tmp_path):
    """Audit 2026-09-27 row 22: an entry with the zip encryption flag makes
    `zf.open` raise RuntimeError (an unknown compression method raises its
    subclass NotImplementedError); neither was in `_read_fbk`'s net."""
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    bad = tmp_path / "encrypted-entry.fbk"
    # `zipfile` clears flag bits on write, so set bit 0 ("encrypted") in the
    # bytes: +6 into each local header, +8 into each central-directory record.
    # Offsets come from the archive itself, so the encrypted vault bytes can
    # never be mistaken for a header.
    raw = bytearray(fbk.read_bytes())
    with zipfile.ZipFile(fbk) as zf:
        local = [i.header_offset for i in zf.infolist()]
        central = zf.start_dir
    for at in local:
        raw[at + 6] |= 0x1
    at = raw.find(b"PK\x01\x02", central)
    while at != -1:
        raw[at + 8] |= 0x1
        at = raw.find(b"PK\x01\x02", at + 4)
    bad.write_bytes(bytes(raw))
    with zipfile.ZipFile(bad) as zf:
        assert all(i.flag_bits & 0x1 for i in zf.infolist()), "precondition"
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_INV13_restore_under_forced_different_process_default(tmp_path):
    fbk, _snap = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    # The process default is forced to another level: the compat-4 backup still
    # restores, because restore applies the recorded level itself (INV-13). The
    # verification unlock runs outside the block, as a real unlock would.
    with default_cipher_level(3):
        BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)
    assert dest.unlock(bytearray(_M2, "utf-8")) is True, "restored data is intact"
    dest.lock()


# --------------------------------------------------------------------------- #
# Review fixes — restore fail-closed normalises non-UTF-8 / corrupt-DEFLATE
# entries too (INV-4: no raw traceback escapes on crafted input)
# --------------------------------------------------------------------------- #
def test_INV4_non_utf8_manifest_fails_closed(tmp_path):
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    with zipfile.ZipFile(fbk) as zf:
        params, db = zf.read("params.json"), zf.read("vault.db")
    bad = tmp_path / "bad.fbk"
    with zipfile.ZipFile(bad, "w") as zf:
        # No byte-order mark: a leading \xff\xfe is read as UTF-16 and raises
        # JSONDecodeError instead, so the UnicodeDecodeError branch never ran.
        zf.writestr("manifest.json", b'{"a": "\xff"}')
        zf.writestr("params.json", params)
        zf.writestr("vault.db", db, compress_type=zipfile.ZIP_STORED)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError, match="unreadable backup") as excinfo:
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    assert isinstance(excinfo.value.__cause__, UnicodeDecodeError), (
        "the refusal must come from the non-UTF-8 manifest, not another error.\n"
        "  expected: __cause__ is a UnicodeDecodeError\n"
        f"  actual:   {excinfo.value.__cause__!r}"
    )
    _assert_unchanged(d, vb, sb)


def test_INV4_corrupt_deflate_entry_fails_closed(tmp_path):
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    with zipfile.ZipFile(fbk) as zf:
        params, db = zf.read("params.json"), zf.read("vault.db")
    bad = tmp_path / "bad.fbk"
    # manifest.json DEFLATED (the first entry), then corrupt its deflate stream.
    with zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"format_version": 1}) + " " * 200)
        zf.writestr("params.json", params)
        zf.writestr("vault.db", db, compress_type=zipfile.ZIP_STORED)
    raw = bytearray(bad.read_bytes())
    namelen = int.from_bytes(raw[26:28], "little")
    extralen = int.from_bytes(raw[28:30], "little")
    raw[30 + namelen + extralen] = 0xFF  # invalid deflate block type -> zlib.error
    bad.write_bytes(raw)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):  # not a raw zlib.error
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


# --------------------------------------------------------------------------- #
# FIBR-0033 — read-only verify_backup (INV-1..7, local numbering; the reason
# codes of the spec's mapping table). Reuses _export_from_seed / _rebuild_fbk.
# --------------------------------------------------------------------------- #
def _verify_service(tmp_path, name="vsvc") -> BackupService:
    """A BackupService over an empty dest location. Verify never touches this live
    vault (D3), so any location — locked or absent — is fine."""
    a = _dest_auth(tmp_path, name)
    return BackupService(a.vault, a)


def _open_embedded_db(fbk: Path, work: Path):
    """Open the `.fbk`'s ciphertext ``vault.db`` with its backup key (derived from
    the embedded params.json) so a fixture can mutate the DB below the manifest —
    beyond what ``_rebuild_fbk`` (which copies vault.db verbatim) can do."""
    with zipfile.ZipFile(fbk) as zf:
        params_bytes, db = zf.read("params.json"), zf.read("vault.db")
    dbp = work / "vault.db"
    dbp.write_bytes(db)
    pp = work / "params.json"
    pp.write_bytes(params_bytes)
    params = load_and_validate_params(pp)
    key = derive_key(bytearray(_BACKUP_PW, "utf-8"), params.salt, params)
    conn = sqlcipher3.dbapi2.connect(str(dbp))
    conn.execute(f"PRAGMA key = \"x'{bytes(key).hex()}'\"")
    conn.execute(f"PRAGMA cipher_compatibility = {SQLCIPHER_COMPAT}")
    conn.execute("PRAGMA cipher_use_hmac = ON")
    return conn, dbp


def _write_fbk_with_db(fbk: Path, out: Path, db_bytes: bytes) -> None:
    """Rebuild ``out`` from ``fbk`` swapping in ``db_bytes`` for vault.db, manifest
    + params byte-identical."""
    with zipfile.ZipFile(fbk) as zf:
        m, p = zf.read("manifest.json"), zf.read("params.json")
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("manifest.json", m)
        zf.writestr("params.json", p)
        zf.writestr("vault.db", db_bytes, compress_type=zipfile.ZIP_STORED)


def test_INV2_verify_valid_backup_ok_with_counts(tmp_path):
    fbk, snapshot = _export_from_seed(tmp_path)
    res = _verify_service(tmp_path).verify_backup(fbk, _BACKUP_PW)
    assert res.ok is True
    assert res.reason is None
    assert res.schema_version == LATEST_SCHEMA_VERSION  # as-migrated (INV-2)
    assert res.table_counts == {n: len(rows) for n, rows in snapshot.items()}
    assert res.table_counts["transactions"] == 1, "the seeded sentinel is counted"


def test_INV3_verify_wrong_password_reason(tmp_path):
    fbk, _snap = _export_from_seed(tmp_path)
    res = _verify_service(tmp_path).verify_backup(fbk, "wrong-backup-pw!!")
    assert res == VerifyResult(False, None, None, "wrong_password")


def _a_real_disk_full_error() -> Exception:
    """A genuine SQLITE_FULL from the engine, not a hand-made one: a scratch
    database capped at one page, then written to."""
    conn = sqlcipher3.dbapi2.connect(":memory:")
    conn.execute("PRAGMA max_page_count = 1")
    try:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("CREATE TABLE u (x)")
    except sqlcipher3.dbapi2.OperationalError as exc:
        return exc
    finally:
        conn.close()
    raise AssertionError("precondition: the engine did not report a full database")


def test_FIBR0404_verify_reports_a_full_disk_as_io_error(tmp_path, monkeypatch):
    """Verify opens and migrates a temp copy of the backup. A full disk there is
    an SQLite OperationalError - a DatabaseError - which verify reported as
    wrong_password, sending the user to retype a password that was right."""
    fbk, _snap = _export_from_seed(tmp_path)
    full = _a_real_disk_full_error()
    # sqlcipher3 ships no type stubs, so mypy cannot see sqlite_errorcode.
    assert full.sqlite_errorcode & 0xFF == 13, (  # type: ignore[attr-defined]
        "precondition: SQLITE_FULL"
    )

    def _disk_full(*a, **k):
        raise full

    monkeypatch.setattr(BackupService, "_open_backup_vault", _disk_full)
    res = _verify_service(tmp_path).verify_backup(fbk, _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "io_error")


def test_FIBR0436_restore_reports_a_full_disk_as_a_storage_error(tmp_path, monkeypatch):
    """Restore normalised a full disk (SQLITE_FULL, a DatabaseError) to a plain
    BackupError, which the window words as "check the file and the backup
    password". It is now BackupStorageError — still a BackupError, so nothing on
    disk changed (FIBR-0014 INV-4) — and a wrong password stays plain."""
    from finbreak.errors import BackupStorageError

    fbk, _snap = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    with pytest.raises(BackupError) as wrong:
        BackupService(dest.vault, dest).restore_backup(fbk, "not-the-password1", _M2)
    assert not isinstance(wrong.value, BackupStorageError), "a wrong password"

    full = _a_real_disk_full_error()

    def _disk_full(*a, **k):
        raise full

    monkeypatch.setattr(BackupService, "_open_backup_vault", _disk_full)
    with pytest.raises(BackupStorageError):
        BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)


def test_FIBR0436_export_leaves_a_users_dest_tmp_alone(tmp_path):
    """Export's temp was ``<dest>.tmp``, and ``_write_fbk`` unlinked that path
    before its O_EXCL open, so a successful export deleted a user's own file of
    that name. The temp is now a random ``mkstemp`` name beside the destination."""
    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    try:
        dest = tmp_path / "out.fbk"
        users = dest.with_name(dest.name + ".tmp")
        users.write_text("someone else's file\n", encoding="utf-8")
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)
        assert users.read_text(encoding="utf-8") == "someone else's file\n"
        if os.name == "posix":
            assert dest.stat().st_mode & 0o777 == 0o600
    finally:
        auth.lock()


def test_INV4_verify_corrupt_overflow_page_reason(tmp_path):
    # A latest-schema backup with a long transaction description forces overflow
    # pages count(*) never reads; flip a byte in the tail overflow region so page-1
    # + count(*) still pass but cipher_integrity_check catches it (INV-4 corrupt).
    src = tmp_path / "srcbig"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    conn = auth.vault.connection
    acct = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()[0]
    conn.execute(
        "INSERT INTO transactions"
        "(account_id, occurred_on, amount_minor, description, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (acct, "2026-07-02", -99, "Q" * 60000, "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()
    fbk = tmp_path / "big.fbk"
    BackupService(auth.vault, auth).export_backup(fbk, _BACKUP_PW)
    auth.lock()

    with zipfile.ZipFile(fbk) as zf:
        db = bytearray(zf.read("vault.db"))
    db[len(db) - 100] ^= 0xFF  # tail overflow page — a count(*)-invisible byte
    bad = tmp_path / "corrupt.fbk"
    _write_fbk_with_db(fbk, bad, bytes(db))

    res = _verify_service(tmp_path).verify_backup(bad, _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "corrupt")


def test_INV4_verify_too_new_embedded_schema_reason(tmp_path):
    # manifest-under-states: the manifest's schema stays at the gate-passing LATEST
    # while the EMBEDDED vault.db's schema_version is bumped above LATEST, so it
    # slips _guard_manifest and trips run_migrations -> SchemaVersionError -> too_new.
    fbk, _snap = _export_from_seed(tmp_path)
    with tempfile.TemporaryDirectory() as td:
        conn, dbp = _open_embedded_db(fbk, Path(td))
        conn.execute(
            "UPDATE schema_version SET version = ?", (LATEST_SCHEMA_VERSION + 1,)
        )
        conn.commit()
        conn.close()
        db2 = dbp.read_bytes()
    bad = tmp_path / "too_new.fbk"
    _write_fbk_with_db(fbk, bad, db2)  # manifest schema unchanged (== LATEST)

    res = _verify_service(tmp_path).verify_backup(bad, _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "too_new")


def test_INV4_verify_bad_kdf_params_reason(tmp_path):
    fbk, _snap = _export_from_seed(tmp_path)
    weak = tmp_path / "weak.fbk"
    _rebuild_fbk(fbk, weak, params={"memory_kib": ARGON2_MEMORY_KIB - 1})
    res = _verify_service(tmp_path).verify_backup(weak, _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "bad_kdf_params")


def test_INV4_verify_invalid_non_zip_reason(tmp_path):
    fbk, _snap = _export_from_seed(tmp_path)
    fbk.write_bytes(b"not a zip at all")
    res = _verify_service(tmp_path).verify_backup(fbk, _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "invalid")


def test_INV4_verify_io_error_reason(tmp_path, monkeypatch):
    # A temp-write failure surfaces raw as OSError from the helper (D7) — verify
    # must catch it, not crash, and map it to io_error.
    fbk, _snap = _export_from_seed(tmp_path)

    def boom(path, data):
        raise OSError("read-only temp")

    monkeypatch.setattr(BackupService, "_write_owner_only", staticmethod(boom))
    res = _verify_service(tmp_path).verify_backup(fbk, _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "io_error")


def _short_of_memory(monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    """Run out of memory at one point of the read verify and restore share."""
    from finbreak import vault as vault_module

    def exhausted(*_a, **_k):
        if where == "migration":  # SQL inside another statement: only the text tells
            raise sqlcipher3.dbapi2.OperationalError("out of memory")
        raise MemoryError

    if where == "migration":
        monkeypatch.setattr(vault_module, "run_migrations", exhausted)
    else:
        step = "_read_capped" if where == "read" else "_write_owner_only"
        monkeypatch.setattr(BackupService, step, staticmethod(exhausted))


@pytest.mark.parametrize("where", ["read", "temp copy", "migration"])
def test_FIBR0584_a_check_short_of_memory_names_the_memory(
    tmp_path, monkeypatch, where
):
    """It answered "invalid", so the user was told the file is no backup, or
    "wrong_password" (FIBR-0310 P12 stopped the raise)."""
    fbk, _snap = _export_from_seed(tmp_path)
    service = _verify_service(tmp_path)
    _short_of_memory(monkeypatch, where)
    res = service.verify_backup(fbk, _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "no_memory")


@pytest.mark.parametrize("where", ["read", "temp copy", "migration"])
def test_FIBR0584_a_restore_short_of_memory_names_the_memory(
    tmp_path, monkeypatch, where
):
    from finbreak.errors import BackupMemoryError

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    _short_of_memory(monkeypatch, where)
    with pytest.raises(BackupError) as caught:
        BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    assert type(caught.value) is BackupMemoryError, repr(caught.value)
    _assert_unchanged(d, vb, sb)


def test_INV1_verify_leaves_live_vault_untouched(tmp_path):
    # Verify never opens or writes the live vault; its dir is byte-identical and
    # gains no files across every outcome (here: a valid verify over a live vault).
    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    before = sorted(p.name for p in d.iterdir())
    res = BackupService(auth.vault, auth).verify_backup(fbk, _BACKUP_PW)
    assert res.ok is True
    _assert_unchanged(d, vb, sb)
    assert sorted(p.name for p in d.iterdir()) == before, "no new files in vault dir"


def test_INV5_verify_leaves_no_temp(tmp_path, monkeypatch):
    fbk, _snap = _export_from_seed(tmp_path)
    created: list[str] = []
    real = tempfile.TemporaryDirectory

    def spy(*a, **k):
        td = real(*a, **k)
        created.append(td.name)
        return td

    monkeypatch.setattr(tempfile, "TemporaryDirectory", spy)
    _verify_service(tmp_path).verify_backup(fbk, _BACKUP_PW)
    assert created, "verify allocated a temp dir"
    assert not os.path.exists(created[0]), "the temp dir is removed after verify"


def test_INV7_verify_wipes_backup_key_via_on_key_seam(tmp_path):
    fbk, _snap = _export_from_seed(tmp_path)
    captured: list[tuple[str, bytearray]] = []
    _verify_service(tmp_path).verify_backup(
        fbk, _BACKUP_PW, on_key=lambda role, buf: captured.append((role, buf))
    )
    roles = [role for role, _ in captured]
    assert roles == ["backup"], "verify derives only the backup key (no master)"
    _, key_buf = captured[0]
    assert bytes(key_buf) == bytes(len(key_buf)), (
        "the backup key buffer is zeroed after verify returns (INV-7)"
    )


def test_INV13_restore_records_the_cipher_level_it_wrote_at(tmp_path):
    """A restored database is written at an EXPLICIT cipher level, so the
    sidecar has to record it.

    ``export_to`` sets ``PRAGMA backup.cipher_compatibility`` explicitly and the
    restore installs that database, rekeyed. A ``create``d vault takes the
    library default instead. The two agree today and stop agreeing the moment a
    sqlcipher3-wheels bump moves the default -- at which point every restored
    vault is unopenable by the build that restored it, because ``_open_with``
    passes the sidecar's ``cipher_compatibility`` and there was none to pass.

    The migration records the level for exactly this reason (FIBR-0019 § 13.2,
    whose own comment spells it out). Restore wrote no ``cipher_compatibility``
    at all -- the same database provenance, the same hazard, one of the two
    writers covered (FIBR-0307 finding 11).
    """
    fbk, _snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)

    sidecar = read_sidecar_v2(dest.vault.sidecar_path)
    assert sidecar.cipher_compatibility == SQLCIPHER_COMPAT, (
        "the restored sidecar must record the level its database was written "
        "at, so every later open passes it. Without it the vault opens only "
        "while the library default happens to match.\n"
        f"  expected: cipher_compatibility == {SQLCIPHER_COMPAT}\n"
        f"  actual:   {sidecar.cipher_compatibility!r}"
    )

    # Precondition: the recorded level is load-bearing rather than decorative.
    # With the CORRECT key, opening the restored database at a different level
    # fails -- which is what a moved library default would amount to.
    params = sidecar.params_for(SLOT_MASTER)
    kek = derive_key(bytearray(_M2, "utf-8"), params.salt, params)
    dek = unwrap_dek(
        bytes(kek), sidecar.slots[SLOT_MASTER].wrapped, SLOT_MASTER, params
    )
    probe = Vault(dest.vault.vault_path, dest.vault.sidecar_path)
    with pytest.raises(DatabaseError):
        probe.open(bytearray(dek), cipher_compat=SQLCIPHER_COMPAT - 1)


# --------------------------------------------------------------------------- #
# FIBR-0310 P5 — a vault is FOUR files, and the incumbent's WAL moves with it
# --------------------------------------------------------------------------- #
def test_the_incumbent_wal_moves_aside_with_its_database(tmp_path):
    """``_install`` moved ``vault.db`` and the sidecar aside and left the
    incumbent's ``-wal`` / ``-shm`` exactly where they were.

    That cost both halves of what the move-aside is for. The restored database
    was installed BESIDE a WAL belonging to a different database under a
    different key -- the § 6 hazard ``vault_migration`` names and handles twice.
    And the ``.old`` copy, whose whole purpose is being recoverable, was left
    without its journal (FIBR-0310 P5).

    A leftover ``-wal`` means the app did not close cleanly, which is one of
    the reasons someone reaches for a restore in the first place -- so this is
    the state the feature exists for, not an exotic one. The WAL planted here
    is a REAL one, taken from the incumbent before its clean close.
    """
    fbk, _snapshot = _export_from_seed(tmp_path)
    dest = _dest_auth(tmp_path)
    dest.first_run(bytearray(b"the original dest master"), "USD")

    # A genuine WAL for the incumbent: write, capture the -wal bytes, then let
    # the clean close remove it and put those bytes back. That is what a crash
    # would have left.
    dest.vault.connection.execute(
        "INSERT INTO accounts(name, type, created_at) VALUES (?, ?, ?)",
        ("incumbent", "current", "2026-01-01T00:00:00+00:00"),
    )
    dest.vault.connection.commit()
    live_db = dest.vault.vault_path
    live_wal = live_db.with_name(live_db.name + "-wal")
    assert live_wal.exists(), (
        "precondition: the incumbent must be in WAL mode with an outstanding "
        "journal, or there is no sibling for this leg to be about."
    )
    wal_bytes = live_wal.read_bytes()
    dest.lock()
    live_wal.write_bytes(wal_bytes)  # what an unclean shutdown leaves behind

    BackupService(dest.vault, dest).restore_backup(fbk, _BACKUP_PW, _M2)

    assert not live_wal.exists(), (
        "the restored database was installed beside the INCUMBENT's WAL -- a "
        "journal for a different database under a different key.\n"
        f"  expected: no {live_wal.name}\n  actual:   still there"
    )
    moved = live_db.parent.glob(f"{live_db.name}.*.old-wal")
    assert [p for p in moved], (
        "the incumbent's WAL was not moved aside with its database, so the "
        "*.old copy that exists to be recoverable has no journal.\n"
        f"  expected: a {live_db.name}.<stamp>.old-wal\n"
        f"  actual:   {sorted(p.name for p in live_db.parent.iterdir())}"
    )
    assert dest.unlock(bytearray(_M2, "utf-8")) is True, (
        "the restored vault does not open. A foreign WAL beside it is exactly "
        "what stops it."
    )
    dest.lock()


# --------------------------------------------------------------------------- #
# FIBR-0327 — the untrusted numerics on the pre-login `.fbk` surface.
# `params.json` and `manifest.json` are read and acted on BEFORE any
# authentication, so a stranger's file decides how much memory is allocated and
# for how long. `validate_params` is one-sided by design (security-model INV-2),
# so the bound lives at the trust boundary instead.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "bad_params",
    [
        {"memory_kib": 64 * 1024 * 1024},  # 64 GiB — an allocation, not a KDF
        {"time_cost": 0},  # below Argon2id's minimum (validate_params floors it too)
        {"time_cost": 10_000_000},  # no memory needed, still never returns
        {"parallelism": 0},
        {"parallelism": ARGON2_PARALLELISM_CEILING + 1},  # FIBR-0388: the upper edge
    ],
    ids=[
        "memory-ceiling",
        "time-cost-zero",
        "time-cost-ceiling",
        "parallelism-zero",
        "parallelism-ceiling",
    ],
)
def test_FIBR0327_hostile_kdf_cost_refused_before_any_derivation(
    tmp_path, monkeypatch, bad_params
):
    """A crafted cost record fails closed, and fails BEFORE `derive_key` runs —
    which is the whole point: reporting the error after a 64 GiB allocation is
    not a guard."""
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    hostile = tmp_path / "hostile.fbk"
    _rebuild_fbk(fbk, hostile, params=bad_params)

    def _never(*args, **kwargs):
        raise AssertionError("derive_key ran on an unbounded cost record")

    monkeypatch.setattr("finbreak.services.backup.derive_key", _never)

    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(hostile, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_FIBR0327_legitimate_cost_record_still_restores(tmp_path):
    """The bound must not refuse a real backup — including one a future build
    wrote under a raised pin, which is why the ceilings sit well above it."""
    from finbreak.crypto import (
        ARGON2_MEMORY_KIB,
        ARGON2_PARALLELISM_CEILING,
        ARGON2_TIME_COST_CEILING,
        validate_untrusted_params,
    )

    fbk, snap = _export_from_seed(tmp_path)
    auth = _dest_auth(tmp_path)
    BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    assert auth.unlock(bytearray(_M2, "utf-8")) is True
    assert _snapshot_tables(auth.vault.connection) == snap
    auth.lock()

    # A cost schedule several pin-raises beyond today's is still accepted.
    validate_untrusted_params(
        KdfParams(
            format_version=FORMAT_VERSION,
            memory_kib=ARGON2_MEMORY_KIB * 4,
            time_cost=ARGON2_TIME_COST_CEILING,
            parallelism=ARGON2_PARALLELISM_CEILING,
            key_len=32,
            salt_len=16,
            salt=secrets.token_bytes(16),
        )
    )


@pytest.mark.parametrize("bad", [0, -1, "13"], ids=["zero", "negative", "text"])
def test_FIBR0327_manifest_schema_version_below_one_refused(tmp_path, bad):
    """The manifest's schema version was bounded above but not below. Measured:
    with the guard removed a `0` restores silently rather than crashing — the
    manifest is a claim, and the database carries its own version. So this is
    defence in depth; the crash vector is the EMBEDDED version, guarded in
    `migrations.run_migrations`."""
    from finbreak.errors import BackupError

    fbk, _snap = _export_from_seed(tmp_path)
    hostile = tmp_path / "bad-schema.fbk"
    _rebuild_fbk(fbk, hostile, manifest={"schema_version": bad})

    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(hostile, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_FIBR0327_export_works_from_a_path_containing_an_apostrophe(tmp_path):
    """`ATTACH DATABASE '{path}'` interpolated the path, so an `O'Brien` home
    directory was a SQL syntax error — breaking backup export and the § 13
    migration's S1 permanently, for a user who can do nothing about their name.
    Found independently by two review lanes; `bandit` B608 does not match
    ATTACH."""
    home = tmp_path / "O'Brien"
    home.mkdir()
    auth = AuthService(home / "vault.db", home / "vault.kdf.json")
    auth.first_run(bytearray(_M2, "utf-8"), "ZAR")
    dest = home / "backup.db"
    key = bytearray(secrets.token_bytes(32))
    auth.vault.export_to(dest, key)
    assert dest.exists() and dest.stat().st_size > 0
    auth.lock()


def test_FIBR0388_apostrophe_path_backup_exports_and_verifies(tmp_path, monkeypatch):
    """The test above calls `vault.export_to` alone. The CHANGELOG promise is
    about the features a user runs: a backup exported and verified from a
    folder with an apostrophe, and (below) an old vault upgraded there.

    Export stages its copy in the system temp folder, which on Windows sits
    inside the user's home (C:\\Users\\O'Brien\\AppData\\Local\\Temp), so that
    folder carries the apostrophe here too."""
    home = tmp_path / "O'Brien" / "it's here"
    (home / "Temp").mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(home / "Temp"))
    auth = AuthService(home / "vault.db", home / "vault.kdf.json")
    auth.first_run(bytearray(_M2, "utf-8"), "ZAR")
    dest = home / "backup's.fbk"
    service = BackupService(auth.vault, auth)
    service.export_backup(dest, _BACKUP_PW)
    result = service.verify_backup(dest, _BACKUP_PW)
    auth.lock()
    assert result.ok, result.reason


def test_FIBR0388_apostrophe_path_v1_vault_upgrades(tmp_path):
    from conftest import build_v1_vault

    old = tmp_path / "D'Arcy"
    old.mkdir()
    sidecar = old / "vault.kdf.json"
    build_v1_vault(old / "vault.db", sidecar, secrets.token_bytes(16), [])
    assert (
        json.loads(sidecar.read_text(encoding="utf-8")).get("sidecar_version", 1) == 1
    )
    upgraded = AuthService(old / "vault.db", sidecar)
    upgraded.unlock(bytearray(_PW))
    upgraded.lock()
    assert json.loads(sidecar.read_text(encoding="utf-8"))["sidecar_version"] == 2


# --------------------------------------------------------------------------- #
# FIBR-0327 — `SQLCIPHER_COMPAT` was both what an export WRITES and what a
# restore ACCEPTS. Bumping it to write a new level would have made every `.fbk`
# already in the field unrestorable, at the moment the user needs it most.
# --------------------------------------------------------------------------- #
def test_FIBR0327_widening_the_accepted_set_lets_an_older_fbk_restore(
    tmp_path, monkeypatch
):
    """The property the split exists for: a build whose WRITE level has moved on
    still restores a backup written at the older one.

    The backup here is a REAL level-3 database, not a level-4 one with a relabelled
    manifest. That distinction is the test: with a relabelled manifest, opening at
    the recorded level and opening at the module constant do the same thing, so
    the assertion passes either way. Measured — that first version of this test
    survived reverting the fix. A genuine level-3 database fails page-1 if the
    restore opens at 4.
    """
    import finbreak.services.backup as backup_mod
    import finbreak.vault as vault_mod

    # Export at level 3: both the PRAGMA (vault.py) and the manifest (backup.py)
    # read the constant from their own module namespace.
    monkeypatch.setattr(vault_mod, "SQLCIPHER_COMPAT", 3)
    monkeypatch.setattr(backup_mod, "SQLCIPHER_COMPAT", 3)
    fbk, snap = _export_from_seed(tmp_path)
    with zipfile.ZipFile(fbk) as zf:
        assert json.loads(zf.read("manifest.json"))["sqlcipher_compat"] == 3

    # Now restore as a build that WRITES 4 and ACCEPTS both.
    monkeypatch.setattr(vault_mod, "SQLCIPHER_COMPAT", 4)
    monkeypatch.setattr(backup_mod, "SQLCIPHER_COMPAT", 4)
    # The set is imported into each module's own namespace, and BOTH read it:
    # backup guards the manifest, auth._open_with guards the sidecar value on
    # every later unlock. Patching one would leave the restore green and the
    # unlock red.
    import finbreak.services.auth as auth_mod

    monkeypatch.setattr(backup_mod, "SQLCIPHER_COMPAT_ACCEPTED", frozenset({4, 3}))
    monkeypatch.setattr(auth_mod, "SQLCIPHER_COMPAT_ACCEPTED", frozenset({4, 3}))

    auth = _dest_auth(tmp_path, "widened")
    BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    assert auth.unlock(bytearray(_M2, "utf-8")) is True
    assert _snapshot_tables(auth.vault.connection) == snap
    auth.lock()


def test_FIBR0327_restored_sidecar_records_the_backups_level_not_the_constant(
    tmp_path,
):
    """The installed database came from the backup, so its sidecar must record
    the level that database was written at. Recording the module constant is
    correct only while the accepted set has one member."""
    from finbreak.crypto import read_sidecar_v2
    from finbreak.vault import SQLCIPHER_COMPAT

    fbk, _snap = _export_from_seed(tmp_path)
    auth = _dest_auth(tmp_path, "recorded")
    BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    sidecar = read_sidecar_v2(auth.vault.sidecar_path)
    with zipfile.ZipFile(fbk) as zf:
        recorded = json.loads(zf.read("manifest.json"))["sqlcipher_compat"]
    assert sidecar.cipher_compatibility == recorded == SQLCIPHER_COMPAT


def test_a_refused_export_leaves_a_pre_existing_dest_tmp_alone(tmp_path, monkeypatch):
    """FIBR-0313 L5 — the export's failure handler unlinked ``<dest>.tmp``
    unconditionally, including when it raised BEFORE ``_write_fbk`` had created
    anything there. The temp name is derived from the destination the user
    picked, so an unrelated file of that name is one the export destroys on its
    way out of a refusal it never wrote a byte for.

    Since FIBR-0436 the temp is a random ``mkstemp`` name, so no file of the
    user's can share it; this test keeps the bystander case pinned.
    """
    import finbreak.services.backup as backup_mod
    from finbreak.errors import BackupError

    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    try:
        dest = tmp_path / "over.fbk"
        bystander = dest.with_name(dest.name + ".tmp")
        bystander.write_text("someone else's file\n", encoding="utf-8")

        # Refuse before _write_fbk runs: the cap is measured on the
        # intermediate db, which is checked ahead of the zip being assembled.
        monkeypatch.setattr(backup_mod, "MAX_BACKUP_DB_BYTES", 1)
        with pytest.raises(BackupError):
            BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)

        assert bystander.exists(), (
            "a refused export deleted a file at <dest>.tmp that it never "
            "created -- the cleanup fired on a path it had not written to."
        )
        assert bystander.read_text(encoding="utf-8") == "someone else's file\n", (
            "the bystander survived by name but not by content.\n"
            f"  actual:   {bystander.read_text(encoding='utf-8')!r}"
        )
    finally:
        auth.lock()


def test_an_export_that_fails_after_writing_the_temp_still_removes_it(
    tmp_path, monkeypatch
):
    """FIBR-0313 L5, the other side of the guard — once the export has
    created its temp the file IS the export's, and a failure past that
    point must still take it back. Without this leg the guard added for the
    bystander case could disable the cleanup entirely and nothing would say so
    (measured with mutation_probe: dropping the flag survived).
    """
    import finbreak.services.backup as backup_mod

    src = tmp_path / "src"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    try:
        dest = tmp_path / "late-failure.fbk"
        real_replace = backup_mod.os.replace

        def fail_the_rename(a, b, *args, **kwargs):
            if Path(b) == dest:
                raise OSError("the rename into place failed")
            return real_replace(a, b, *args, **kwargs)

        monkeypatch.setattr(backup_mod.os, "replace", fail_the_rename)
        with pytest.raises(OSError):
            BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)

        leftovers = [p.name for p in tmp_path.iterdir() if p != src]
        assert leftovers == [], (
            "the export created <dest>.tmp and then failed, leaving it behind. "
            "A partial .fbk beside the destination is the state the cleanup "
            "exists to prevent.\n"
            f"  actual:   {leftovers}"
        )
        assert not dest.exists(), "a failed export writes no .fbk"
    finally:
        auth.lock()


def test_a_restore_removes_the_migration_artefacts_it_supersedes(tmp_path) -> None:
    """FIBR-0337 M5 — a restore superseded the whole vault and left FIBR-0019's
    on-disk copies of it beside the new one.

    ``_prune_superseded_old_copies`` handles ``*.old`` and nothing else, and
    ``backup.py`` names neither the ``.pre-v2`` pair nor the ``.migrating`` one.
    Both are complete encrypted vaults, and the ``.pre-v2`` pair opens under the
    master password the restore has just replaced — so the data the user
    believes they have moved on from stays readable by anyone holding the old
    one. Same class as the ``*.old`` accumulation INV-17 closed, and as the
    ``reset_vault`` hole security-model INV-12 covers.

    The artefacts here are real byte copies of the live pair, which is what S0
    writes, so the precondition below is the harm rather than a stand-in for it.
    """
    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, _vb, _sb = _dest_with_vault(tmp_path)
    vault_path, sidecar_path = auth.vault.vault_path, auth.vault.sidecar_path

    rollback_db, rollback_sidecar = rollback_copy_paths(vault_path, sidecar_path)
    migrating_db = vault_path.with_name(vault_path.name + MIGRATING_SUFFIX)
    migrating_sidecar = sidecar_path.with_name(sidecar_path.name + MIGRATING_SUFFIX)
    for source, artefact in (
        (vault_path, rollback_db),
        (sidecar_path, rollback_sidecar),
        (vault_path, migrating_db),
        (sidecar_path, migrating_sidecar),
    ):
        shutil.copy2(source, artefact)

    assert AuthService(rollback_db, rollback_sidecar).unlock(
        bytearray(b"the original dest master")
    ), (
        "precondition: the pre-upgrade copy must be a WORKING vault under the "
        "password this restore is about to replace, or the leg is asserting "
        "tidiness rather than the exposure."
    )

    BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)

    survivors = [
        p.name
        for p in (rollback_db, rollback_sidecar, migrating_db, migrating_sidecar)
        if p.exists()
    ]
    assert survivors == [], (
        "the restore left FIBR-0019's migration artefacts beside the new "
        "vault. Each is a complete encrypted copy, and the pre-upgrade pair "
        "opens under the master password the user has just replaced.\n"
        f"  expected: none of them\n  actual:   {survivors}"
    )


def test_start_over_removes_a_crashed_restores_assembly_directory(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIBR-0337 M4 — "start over" left a complete vault in the data directory.

    A restore assembles the new vault in a temp directory inside
    AppDataLocation, so the install rename cannot cross a filesystem. The
    context manager removes it on every ORDINARY exit, a failure included. A
    crash gets no ordinary exit, and what survives is a complete vault that
    opens under the NEW master password — the one the user has just chosen.

    ``reset_vault`` deletes an enumerated list of paths and no directory sweep
    existed, so "start over" told the user everything was erased while that
    copy stayed. security-model INV-12 accepts residual sectors and nothing
    whole.

    The crash is modelled by a stand-in that skips cleanup, with ``_install``
    refusing so the assembly is complete and still in place — the state the
    real crash window leaves.
    """
    fbk, _snap = _export_from_seed(tmp_path)
    auth, _d, _vb, _sb = _dest_with_vault(tmp_path)
    made: list[Path] = []

    from collections.abc import Iterator
    from contextlib import contextmanager

    from finbreak.vault import RESTORE_ASSEMBLY_PREFIX

    @contextmanager
    def _no_cleanup_assembly(parent: Path) -> Iterator[str]:
        """The assembly dir minus its removal — what a crash leaves."""
        path = tempfile.mkdtemp(dir=parent, prefix=RESTORE_ASSEMBLY_PREFIX)
        made.append(Path(path))
        yield path

    monkeypatch.setattr("finbreak.services.backup._assembly_dir", _no_cleanup_assembly)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("injected crash before the install")

    monkeypatch.setattr(BackupService, "_install", refuse)

    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)

    assert len(made) == 1, (
        "precondition: the restore must have made exactly one assembly "
        f"directory.\n  actual:   {made}"
    )
    assembly = made[0]
    assert AuthService(assembly / "vault.db", assembly / "vault.kdf.json").unlock(
        bytearray(_M2, "utf-8")
    ), (
        "precondition: the surviving directory must hold a WORKING vault under "
        "the new master password, or the leg is about tidiness rather than the "
        "copy INV-12 promises is gone."
    )

    auth.reset_vault()

    assert not assembly.exists(), (
        "start over left a crashed restore's assembly directory in the data "
        "location. It holds a complete vault that opens under the master "
        "password the user chose for that restore, so the reset's promise that "
        "no file of the deleted vault remains is false (security-model "
        "INV-12).\n"
        f"  survived: {assembly.name}"
    )


def test_a_restore_moves_an_orphan_wal_aside_with_no_live_vault(tmp_path) -> None:
    """FIBR-0337 L4 — the incumbent's WAL siblings moved aside only when a live
    file existed.

    An orphan ``vault.db-wal`` beside no database is exactly what a reset that
    aborted part-way leaves. The restore then installed its database next to a
    journal written under a DIFFERENT key, which SQLite would try to recover
    into it — the hazard this method's own docstring names and the reason it
    handles the siblings at all.
    """
    fbk, _snap = _export_from_seed(tmp_path)
    d = tmp_path / "orphan-dest"
    d.mkdir()
    auth = AuthService(d / "vault.db", d / "vault.kdf.json")
    orphan = d / "vault.db-wal"
    orphan.write_bytes(b"a journal from a vault that is gone")

    BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)

    assert not orphan.exists() or orphan.read_bytes() != (
        b"a journal from a vault that is gone"
    ), (
        "the restore installed its database beside an orphan write-ahead log "
        "from a differently keyed vault, which SQLite will try to recover into "
        "it.\n"
        f"  still present: {orphan.name}"
    )
    assert auth.unlock(bytearray(_M2, "utf-8")), (
        "the restored vault must open under the new master password."
    )
    auth.lock()


def test_old_copy_sets_looks_for_each_name_in_its_own_directory(tmp_path) -> None:
    """FIBR-0337 L5 — the glob ran over the VAULT's parent for both names.

    ``Vault`` takes the two paths independently, and ``_install`` says so in
    the comment that dedupes its own ``install_dirs``: it refuses to assume the
    pair shares a parent. This helper assumed it, so a sidecar kept elsewhere
    left its ``*.old`` copies invisible to both callers — the restore's prune
    and "start over" — and each is a plaintext record of a vault the user has
    moved on from.
    """
    db_dir = tmp_path / "db"
    sidecar_dir = tmp_path / "sidecar"
    db_dir.mkdir()
    sidecar_dir.mkdir()
    vault_path = db_dir / "vault.db"
    sidecar_path = sidecar_dir / "vault.kdf.json"
    stamp = "20260906T120000000000"
    db_copy = db_dir / f"vault.db.{stamp}.old"
    sidecar_copy = sidecar_dir / f"vault.kdf.json.{stamp}.old"
    db_copy.write_bytes(b"an old database")
    sidecar_copy.write_text("{}", encoding="utf-8")

    found = old_copy_sets(vault_path, sidecar_path)

    assert sorted(p.name for p in found.get(stamp, [])) == sorted(
        (db_copy.name, sidecar_copy.name)
    ), (
        "the sidecar's own directory was never searched, so its *.old copies "
        "are invisible to the restore prune and to start over.\n"
        f"  actual:   { {k: [p.name for p in v] for k, v in found.items()} }"
    )


@pytest.mark.parametrize("target", ["vault.db", "vault.kdf.json"])
def test_export_refuses_a_destination_that_is_the_live_vault(tmp_path, target) -> None:
    """FIBR-0337 L6 — export wrote its ``.fbk`` wherever it was pointed.

    The final step is ``os.replace(tmp_zip, dest)``, so a destination resolving
    to the live ``vault.db`` or its sidecar destroys the vault the export is a
    backup OF — and on POSIX the rename succeeds under the open connection, so
    the app goes on writing to a detached inode and the user notices at the next
    start.

    Restore carries the mirror guard for the same hazard from the other side:
    it refuses to run against an open vault because ``_install`` moves the live
    database with ``os.replace``.
    """
    auth = _seeded_auth((tmp_path / "vault.db", tmp_path / "vault.kdf.json"))
    dest = tmp_path / target
    before = dest.read_bytes()

    with pytest.raises(BackupError):
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)

    assert dest.read_bytes() == before, (
        f"the export overwrote the live vault it was backing up.\n  target:   {target}"
    )
    auth.lock()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_FIBR0404_export_refuses_the_live_vaults_wal_files(tmp_path, suffix) -> None:
    """The live-vault guard compared only vault.db and its sidecar, so a
    destination naming vault.db-wal or vault.db-shm - files the open connection
    owns - was replaced by the final rename under that connection."""
    from finbreak.errors import BackupDestinationError

    auth = _seeded_auth((tmp_path / "vault.db", tmp_path / "vault.kdf.json"))
    dest = tmp_path / f"vault.db{suffix}"
    before = dest.read_bytes() if dest.exists() else None

    with pytest.raises(BackupDestinationError):
        BackupService(auth.vault, auth).export_backup(dest, _BACKUP_PW)

    after = dest.read_bytes() if dest.exists() else None
    assert after == before, f"the export replaced {dest.name}"
    auth.lock()


def test_FIBR0404_export_stages_beside_the_destination(tmp_path, monkeypatch) -> None:
    """Export staged its intermediate copy - up to the 512 MiB restore cap - in
    the system temp dir: RAM on a tmpfs /tmp, and a full one was reported as
    "choose another location". It stages beside the destination now, so an
    unusable system temp dir does not matter."""
    import tempfile

    no_temp = tmp_path / "no-temp"
    no_temp.mkdir()
    no_temp.chmod(0o500)  # the system temp dir is full / unwritable
    monkeypatch.setattr(tempfile, "tempdir", str(no_temp))
    auth = _seeded_auth((tmp_path / "vault.db", tmp_path / "vault.kdf.json"))
    out = tmp_path / "out"
    out.mkdir()
    try:
        BackupService(auth.vault, auth).export_backup(out / "b.fbk", _BACKUP_PW)
    finally:
        no_temp.chmod(0o700)
        auth.lock()
    assert (out / "b.fbk").is_file()
    assert sorted(p.name for p in out.iterdir()) == ["b.fbk"], "no staging left behind"


# --------------------------------------------------------------------------- #
# INV-20 (FIBR-0302) — restore of a .fbk written by an OLDER RELEASE
#
# Every restore test above is same-build: export and restore both run against
# today's BackupService. docs/standards/versioning.md § 2 names "a backup
# taken on any earlier release cannot be restored" as a MAJOR break, and
# nothing before this test crossed a version boundary to prove it still
# works. The two fixtures are real `.fbk` files written by that release's own
# export_backup (see tests/fixtures/backup_restore/README.md for how), not a
# simulation of an old backup by today's code.
# --------------------------------------------------------------------------- #
def _load_old_release_fixture_module():
    """Load ``_generate_fibr0302_fixture.py`` by path (never collected by
    pytest — no ``test_`` functions) so this suite reads the sentinel
    constants from the single place that defines them, the same pattern
    ``tests/features/windows_build/test_windows_build.py`` uses for its own
    fixture module. Named distinctly from that module's own
    ``_generate_fixture.py`` — mypy resolves a file with no ``__init__.py``
    by basename, and two files sharing one would collide as the same module."""
    spec = importlib.util.spec_from_file_location(
        "_fibr0302_old_release_fixture",
        _OLD_RELEASE_FIXTURE_DIR / "_generate_fibr0302_fixture.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_OLD_RELEASE = _load_old_release_fixture_module()
_RESTORED_NEW_MASTER = "fibr0302-restored-new-master-pw"


@pytest.mark.parametrize(
    "fbk_name,tag",
    [
        ("v0.1.22-schema13.fbk", "v0.1.22 (schema 13, pre-key-envelope)"),
        ("v0.1.12-schema8.fbk", "v0.1.12 (schema 8)"),
    ],
    ids=["v0_1_22", "v0_1_12"],
)
def test_INV20_restores_a_backup_from_an_earlier_release(tmp_path, fbk_name, tag):
    fbk = _OLD_RELEASE_FIXTURE_DIR / fbk_name
    assert fbk.exists(), (
        f"missing fixture: {fbk} — see tests/fixtures/backup_restore/README.md "
        "to regenerate"
    )

    dest = _dest_auth(tmp_path)
    BackupService(dest.vault, dest).restore_backup(
        fbk, _OLD_RELEASE.BACKUP_PASSWORD, _RESTORED_NEW_MASTER
    )

    assert dest.unlock(bytearray(_RESTORED_NEW_MASTER, "utf-8")) is True, (
        f"a backup from {tag} must restore and open under the credential "
        "restore just set up (the NEW master password, never the fixture's "
        "own original master)"
    )
    try:
        conn = dest.vault.connection
        schema = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert schema == LATEST_SCHEMA_VERSION, (
            f"a {tag} backup restored but landed on schema {schema}, expected "
            f"it migrated forward to LATEST_SCHEMA_VERSION={LATEST_SCHEMA_VERSION}\n"
            f"  expected: {LATEST_SCHEMA_VERSION}\n  actual:   {schema}"
        )

        rows = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT description, amount_minor FROM transactions"
            ).fetchall()
        }
        assert (
            rows.get(_OLD_RELEASE.SENTINEL_TXN_1_DESCRIPTION)
            == _OLD_RELEASE.SENTINEL_TXN_1_AMOUNT_MINOR
        ), (
            f"the {tag} backup's first synthetic transaction did not survive "
            f"the restore.\n  expected: {_OLD_RELEASE.SENTINEL_TXN_1_DESCRIPTION!r} "
            f"= {_OLD_RELEASE.SENTINEL_TXN_1_AMOUNT_MINOR}\n  actual rows: {rows}"
        )
        assert (
            rows.get(_OLD_RELEASE.SENTINEL_TXN_2_DESCRIPTION)
            == _OLD_RELEASE.SENTINEL_TXN_2_AMOUNT_MINOR
        ), (
            f"the {tag} backup's second synthetic transaction did not survive "
            f"the restore.\n  expected: {_OLD_RELEASE.SENTINEL_TXN_2_DESCRIPTION!r} "
            f"= {_OLD_RELEASE.SENTINEL_TXN_2_AMOUNT_MINOR}\n  actual rows: {rows}"
        )

        # FIBR-0019's half of INV-20: a restore always mints a fresh DEK and
        # writes the v2 slots sidecar, even for a fixture that predates the
        # key envelope entirely (v0.1.12/v0.1.22 never wrote a v2 sidecar
        # themselves) — so what a restored vault LOOKS like has changed under
        # this surface, and this pins that it lands on the NEW shape rather
        # than silently keeping the fixture's own old one.
        got_sidecar_version = sidecar_version(dest.vault.sidecar_path)
        assert got_sidecar_version == SIDECAR_VERSION, (
            f"a restore of the {tag} backup must install a v{SIDECAR_VERSION} "
            f"sidecar (the slots shape FIBR-0019 introduced), not the "
            f"fixture's own original shape.\n"
            f"  expected: {SIDECAR_VERSION}\n  actual:   {got_sidecar_version}"
        )
    finally:
        dest.lock()


# -- FIBR-0441: verify stages beside the vault ----------------------------- #
def test_FIBR0441_verify_stages_beside_the_vault(tmp_path, monkeypatch):
    """Verify copied the backup into the system temp dir, which is RAM on a
    tmpfs host. It now stages in a verify-staging- dir in the vault's own
    directory, with a best-effort cleanup (FIBR-0033 INV-5)."""
    from finbreak.vault import VERIFY_STAGING_PREFIX

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, _vb, _sb = _dest_with_vault(tmp_path)
    calls: list[dict] = []
    real = tempfile.TemporaryDirectory

    def spy(*a, **k):
        calls.append(k)
        return real(*a, **k)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", spy)
    assert BackupService(auth.vault, auth).verify_backup(fbk, _BACKUP_PW).ok
    assert calls == [
        {"dir": d, "prefix": VERIFY_STAGING_PREFIX, "ignore_cleanup_errors": True}
    ]


def test_FIBR0441_the_leftover_of_a_crashed_verify_is_swept(tmp_path):
    """A verify-staging- dir a crashed verify left holds a copy of a backup.
    The next verify removes it before staging, and so does start over."""
    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, _vb, _sb = _dest_with_vault(tmp_path)
    for sweep in (
        lambda: BackupService(auth.vault, auth).verify_backup(fbk, _BACKUP_PW),
        auth.reset_vault,
    ):
        leftover = d / "verify-staging-crashed"
        leftover.mkdir()
        (leftover / "vault.db").write_bytes(b"a backup's ciphertext")
        sweep()
        assert not leftover.exists(), sweep


# --------------------------------------------------------------------------- #
# FIBR-0499 — two crafted-input exceptions _read_fbk did not normalise
# --------------------------------------------------------------------------- #
def _fbk_with_huge_int_manifest(tmp_path: Path) -> Callable[[], Path]:
    """A manifest holding an integer past CPython's 4,300-digit conversion
    limit, where json.loads raises a plain ValueError, not JSONDecodeError."""
    fbk, _snap = _export_from_seed(tmp_path)
    with zipfile.ZipFile(fbk) as zf:
        params, db = zf.read("params.json"), zf.read("vault.db")
    bad = tmp_path / "huge-int.fbk"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("manifest.json", '{"format_version": ' + "9" * 5000 + "}")
        zf.writestr("params.json", params)
        zf.writestr("vault.db", db, compress_type=zipfile.ZIP_STORED)
    return lambda: bad


def _fbk_that_shrinks_while_read(tmp_path: Path, monkeypatch) -> Callable[[], Path]:
    """A ``.fbk`` cut short after its directory was read, as a file on a
    pulled USB drive or one being overwritten is: reading ``vault.db`` then
    meets the end of the file, and ZipExtFile raises EOFError. A crafted size
    cannot get there, since zipfile refuses one that overruns the next entry.

    Each call returns a fresh whole copy, because each read shrinks it."""
    fbk, _snap = _export_from_seed(tmp_path)
    bad = tmp_path / "shrinking.fbk"
    real_open = zipfile.ZipFile.open

    def open_then_shrink(self, name, *args, **kwargs):
        entry = real_open(self, name, *args, **kwargs)
        info = name if isinstance(name, zipfile.ZipInfo) else self.getinfo(name)
        if info.filename == "vault.db":
            os.truncate(bad, info.header_offset + 100)
        return entry

    monkeypatch.setattr(zipfile.ZipFile, "open", open_then_shrink)

    def fresh() -> Path:
        shutil.copyfile(fbk, bad)
        return bad

    return fresh


def test_FIBR0499_a_huge_integer_manifest_is_refused_not_raised(tmp_path):
    _assert_refused_on_both_paths(
        tmp_path, _fbk_with_huge_int_manifest(tmp_path), ValueError
    )


def test_FIBR0499_a_backup_cut_short_while_read_is_refused(tmp_path, monkeypatch):
    _assert_refused_on_both_paths(
        tmp_path, _fbk_that_shrinks_while_read(tmp_path, monkeypatch), EOFError
    )


def _assert_refused_on_both_paths(
    tmp_path: Path, bad: Callable[[], Path], cause: type
) -> None:
    """Restore refuses with ``cause`` as the reason and the disk unchanged,
    and verify answers "invalid" rather than raising out of its Qt slot."""
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError, match="unreadable backup") as excinfo:
        BackupService(auth.vault, auth).restore_backup(bad(), _BACKUP_PW, _M2)
    assert type(excinfo.value.__cause__) is cause, (
        "the refusal must come from the damaged file, not another error.\n"
        f"  expected: __cause__ is exactly {cause.__name__}\n"
        f"  actual:   {excinfo.value.__cause__!r}"
    )
    _assert_unchanged(d, vb, sb)

    res = _verify_service(tmp_path).verify_backup(bad(), _BACKUP_PW)
    assert res == VerifyResult(False, None, None, "invalid"), (
        "verify must answer 'invalid' for a damaged file, not raise.\n"
        f"  actual: {res!r}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0549 — a params.json the sidecar reader did not normalise
# --------------------------------------------------------------------------- #
def test_FIBR0549_a_huge_integer_in_params_is_refused_not_raised(tmp_path):
    """FIBR-0499 closed this hole for manifest.json only. params.json goes
    through the sidecar reader instead, whose malformed-input set lacked the
    plain ValueError json.loads raises for an integer past CPython's
    4,300-digit limit. So restore let it escape unnormalised and verify raised
    it out of its Qt slot, where both owe the answer any unreadable KDF record
    gets."""
    fbk, _snap = _export_from_seed(tmp_path)
    with zipfile.ZipFile(fbk) as zf:
        manifest, db = zf.read("manifest.json"), zf.read("vault.db")
    bad = tmp_path / "huge-int-params.fbk"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("manifest.json", manifest)
        zf.writestr("params.json", '{"format_version": ' + "9" * 5000 + "}")
        zf.writestr("vault.db", db, compress_type=zipfile.ZIP_STORED)

    auth, d, vb, sb = _dest_with_vault(tmp_path)
    raised: BaseException | None = None
    try:
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    except Exception as exc:
        raised = exc
    assert isinstance(raised, BackupError) and isinstance(
        raised.__cause__, KdfPolicyError
    ), (
        "restore must refuse a damaged params.json as a bad KDF record.\n"
        "  expected: BackupError caused by KdfPolicyError\n"
        f"  actual:   {raised!r} (cause {getattr(raised, '__cause__', None)!r})"
    )
    _assert_unchanged(d, vb, sb)

    try:
        res = _verify_service(tmp_path).verify_backup(bad, _BACKUP_PW)
    except Exception as exc:
        res = exc  # type: ignore[assignment]
    assert res == VerifyResult(False, None, None, "bad_kdf_params"), (
        f"verify must answer, not raise, for a damaged params.json.\n  actual: {res!r}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0565 — a KDF record Argon2id cannot allocate
# --------------------------------------------------------------------------- #
def _argon2_out_of_memory(monkeypatch, *, on_call: int) -> None:
    """Make the ``on_call``-th derivation fail as argon2 does when it cannot
    allocate; the earlier ones run for real."""
    from argon2.exceptions import HashingError

    from finbreak.services import backup

    calls = 0

    def fake(password, salt, params):
        nonlocal calls
        calls += 1
        if calls == on_call:
            raise HashingError("Memory allocation error")
        return derive_key(password, salt, params)

    monkeypatch.setattr(backup, "derive_key", fake)


@pytest.mark.parametrize(
    "on_call", [1, 2], ids=["the backup's key", "the new master's key"]
)
def test_FIBR0565_restore_refuses_a_kdf_it_cannot_allocate(
    tmp_path, monkeypatch, on_call
):
    """A params.json may record up to 1 GiB and pass every check, and argon2
    then raises HashingError on a machine without that much free. It is not a
    ValueError, so it left restore unnormalised and escaped the window's slot."""
    from finbreak import errors

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    _argon2_out_of_memory(monkeypatch, on_call=on_call)
    raised: BaseException | None = None
    try:
        BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    except Exception as exc:
        raised = exc
    assert isinstance(raised, BackupError), (
        "restore must refuse, not let argon2's error out.\n"
        f"  expected: BackupError\n  actual:   {raised!r}"
    )
    assert type(raised) is errors.BackupMemoryError, (
        f"the window cannot name memory from a {type(raised).__name__}"
    )
    _assert_unchanged(d, vb, sb)


def test_FIBR0565_verify_answers_when_the_kdf_cannot_be_allocated(
    tmp_path, monkeypatch
):
    fbk, _snap = _export_from_seed(tmp_path)
    service = _verify_service(tmp_path)
    _argon2_out_of_memory(monkeypatch, on_call=1)
    try:
        res = service.verify_backup(fbk, _BACKUP_PW)
    except Exception as exc:
        res = exc  # type: ignore[assignment]
    assert res == VerifyResult(False, None, None, "no_memory"), (
        f"verify must answer, not raise, when memory runs short.\n  actual: {res!r}"
    )


@pytest.mark.parametrize("where", ["the backup's key", "the database copy"])
def test_FIBR0566_export_short_of_memory_raises_backup_memory_error(
    tmp_path, monkeypatch, where
):
    """argon2's HashingError, and the MemoryError sqlite3 raises for
    SQLITE_NOMEM, are neither OSError nor ValueError, so they escaped the
    window's export slot."""
    from finbreak.errors import BackupMemoryError

    auth, d, _vb, _sb = _dest_with_vault(tmp_path)
    assert auth.unlock(bytearray(b"the original dest master"))
    out = tmp_path / "out"
    out.mkdir()
    if where == "the backup's key":
        _argon2_out_of_memory(monkeypatch, on_call=1)
    else:

        def _no_memory(*a, **k):
            raise MemoryError

        monkeypatch.setattr(Vault, "export_to", _no_memory)
    raised: BaseException | None = None
    try:
        BackupService(auth.vault, auth).export_backup(out / "b.fbk", _BACKUP_PW)
    except Exception as exc:
        raised = exc
    finally:
        auth.lock()
    assert type(raised) is BackupMemoryError, repr(raised)
    assert list(out.iterdir()) == [], "a failed export leaves nothing behind"


_EXPORT_WITH_SQLITE_OUT_OF_MEMORY = r"""
import sys
from pathlib import Path
from finbreak.services.auth import AuthService
from finbreak.services.backup import BackupService

base = Path(sys.argv[1])
auth = AuthService(base / "vault.db", base / "vault.kdf.json")
auth.first_run(bytearray(b"a made-up master password"), "ZAR")
conn = auth.vault.connection
conn.executemany(
    "INSERT INTO accounts(name, type, created_at) VALUES (?, 'current', '2026-01-01')",
    [(f"{n}" + "x" * 900,) for n in range(3000)],
)
conn.commit()
auth.lock()  # drops the page cache, or the limit is already exceeded
assert auth.unlock(bytearray(b"a made-up master password"))
auth.vault.connection.execute("PRAGMA hard_heap_limit=2000000").fetchone()
try:
    BackupService(auth.vault, auth).export_backup(base / "out.fbk", "backup-pass-1234")
except Exception as exc:
    print(type(exc).__name__, type(exc.__cause__).__name__, exc)
"""


def test_FIBR0566_sqlite_out_of_memory_during_export_is_named(tmp_path):
    """Real exhaustion inside ``sqlcipher_export``: SQLite reports it as a plain
    ``OperationalError`` under the generic code, so only its text tells it from a
    bad destination. A child process, because the heap limit is process-wide and
    cannot be raised again."""
    result = subprocess.run(
        [sys.executable, "-c", _EXPORT_WITH_SQLITE_OUT_OF_MEMORY, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[3] / "src")},
    )
    assert result.stdout.split()[:2] == ["BackupMemoryError", "OperationalError"], (
        f"stdout: {result.stdout!r}\nstderr: {result.stderr[-2000:]}"
    )
    assert not (tmp_path / "out.fbk").exists()


@pytest.mark.parametrize(
    "helper", ["old_copy_sets", "migration_artefacts"], ids=["old copies", "artefacts"]
)
def test_FIBR0566_a_failed_tidy_does_not_fail_a_finished_restore(
    tmp_path, monkeypatch, helper
):
    """The tidy runs after the vault is replaced. Reported as a failed restore,
    it left the dialog open, and the retry pruned the original's ``.old`` copy."""
    from finbreak.services import backup

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, original, _sb = _dest_with_vault(tmp_path)

    def _fails(*a, **k):
        raise OSError("the folder could not be listed")

    def fail_from_the_install_on(role: str, _buffer: bytearray) -> None:
        if role == "post_move_aside":  # the move-aside lists the copies too
            monkeypatch.setattr(backup, helper, _fails)

    BackupService(auth.vault, auth).restore_backup(
        fbk, _BACKUP_PW, _M2, on_key=fail_from_the_install_on
    )

    assert auth.unlock(bytearray(_M2, "utf-8")), "the restored vault is in place"
    auth.lock()
    assert [p.read_bytes() for p in d.glob("vault.db.*.old")] == [original]


def _backup_with_a_damaged_page(tmp_path, *, schema: bool) -> Path:
    """A ``.fbk`` whose password is right and one of whose pages is damaged: one
    ``count(*)`` never reads, or one the open itself must read."""
    src = tmp_path / "srcbig"
    src.mkdir()
    auth = _seeded_auth((src / "vault.db", src / "vault.kdf.json"))
    conn = auth.vault.connection
    acct = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()[0]
    conn.execute(
        "INSERT INTO transactions"
        "(account_id, occurred_on, amount_minor, description, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (acct, "2026-07-02", -99, "Q" * 60000, "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()
    root = conn.execute(
        "SELECT rootpage FROM sqlite_master WHERE name = 'schema_version'"
    ).fetchone()[0]
    fbk = tmp_path / "whole.fbk"
    BackupService(auth.vault, auth).export_backup(fbk, _BACKUP_PW)
    auth.lock()
    with zipfile.ZipFile(fbk) as zf:
        db = bytearray(zf.read("vault.db"))
    at = (root - 1) * 4096 + 100 if schema else len(db) - 100
    db[at] ^= 0xFF
    bad = tmp_path / "damaged.fbk"
    _write_fbk_with_db(fbk, bad, bytes(db))
    return bad


@pytest.mark.parametrize("schema", [False, True], ids=["rows", "read by the open"])
def test_FIBR0587_a_damaged_backup_is_refused_before_anything_is_replaced(
    tmp_path, schema
):
    """The re-key does not fail on a damaged page. So the restore reported
    success, and the vault it had put in place would not open."""
    from finbreak.errors import BackupDamagedError

    bad = _backup_with_a_damaged_page(tmp_path, schema=schema)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupDamagedError):
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)
    verdict = BackupService(auth.vault, auth).verify_backup(bad, _BACKUP_PW)
    assert verdict == VerifyResult(False, None, None, "corrupt")


def test_FIBR0587_a_wrong_password_is_not_damage(tmp_path):
    """Under a wrong key every page fails its check."""
    from finbreak.errors import BackupDamagedError

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupError) as caught:
        BackupService(auth.vault, auth).restore_backup(fbk, "wrong-pass-1", _M2)
    assert not isinstance(caught.value, BackupDamagedError)
    _assert_unchanged(d, vb, sb)


def test_FIBR0587_a_rekey_that_did_nothing_replaces_nothing(tmp_path, monkeypatch):
    """``PRAGMA rekey`` reports no failure, so the result is opened before it is
    installed."""
    from finbreak.errors import BackupWriteError

    fbk, _snap = _export_from_seed(tmp_path)
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    monkeypatch.setattr(Vault, "rekey", lambda _self, _key: None)
    with pytest.raises(BackupWriteError):
        BackupService(auth.vault, auth).restore_backup(fbk, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)


def test_FIBR0587_a_backup_cut_between_two_pages_is_damaged(tmp_path):
    """Every page left in it is whole, so the page check finds nothing."""
    from finbreak.errors import BackupDamagedError

    fbk, _snap = _export_from_seed(tmp_path)
    with zipfile.ZipFile(fbk) as zf:
        db = zf.read("vault.db")
    bad = tmp_path / "cut.fbk"
    _write_fbk_with_db(fbk, bad, db[:-8192])
    auth, d, vb, sb = _dest_with_vault(tmp_path)
    with pytest.raises(BackupDamagedError):
        BackupService(auth.vault, auth).restore_backup(bad, _BACKUP_PW, _M2)
    _assert_unchanged(d, vb, sb)
    verdict = BackupService(auth.vault, auth).verify_backup(bad, _BACKUP_PW)
    assert verdict == VerifyResult(False, None, None, "corrupt")
