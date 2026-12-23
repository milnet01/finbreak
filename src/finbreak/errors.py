"""finbreak exception taxonomy (coding.md § 2 — specific exceptions over generic).

Named types so every FIBR-0004 invariant failure-leg asserts the *right*
exception, not a bare ``Exception``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

log = logging.getLogger(__name__)


# Qt's own name, because lupdate extracts the call by it.
def QT_TRANSLATE_NOOP(context: str, text: str) -> str:
    """Mark ``text`` for the catalog under ``context``, without Qt (FIBR-0425)."""
    return text


@dataclass(frozen=True, init=False)
class UserMessage:
    """A refusal the user reads: an English template with ``{name}`` placeholders
    and the values that fill them. ``str()`` is the English sentence;
    ``ui/user_text.py`` translates the template first and substitutes after
    (FIBR-0425 § 4.1)."""

    template: str
    values: Mapping[str, str | int]

    def __init__(self, template: str, /, **values: str | int) -> None:
        object.__setattr__(self, "template", template)
        # Read-only: module constants such as the batch reasons are shared.
        object.__setattr__(self, "values", MappingProxyType(values))

    def __hash__(self) -> int:
        return hash((self.template, tuple(sorted(self.values.items()))))

    def __str__(self) -> str:
        return self.template.format(**self.values)


_READ_FAILED = UserMessage(QT_TRANSLATE_NOOP("Refusal", "couldn't read this file"))
_UNEXPECTED = UserMessage(
    QT_TRANSLATE_NOOP("Refusal", "something unexpected went wrong")
)


def message_of(exc: BaseException) -> UserMessage:
    """The exception's own message, or a fixed one where it carries none
    (FIBR-0425 § 4.2)."""
    if exc.args and isinstance(exc.args[0], UserMessage):
        return exc.args[0]
    # The TYPE only: the text can carry a path or the statement's own words
    # (security-model INV-9, FIBR-0425 INV-8).
    log.warning("a refusal carried no message of its own (%s)", type(exc).__name__)
    return _READ_FAILED if isinstance(exc, OSError) else _UNEXPECTED


class FinbreakError(Exception):
    """Base for finbreak's own errors."""


class KdfPolicyError(FinbreakError):
    """A recorded KDF record is unacceptable — below the strength floor, wrong
    field lengths, or a malformed / missing-field sidecar (FIBR-0004 INV-2b/2c)."""


class KeyUnwrapError(FinbreakError):
    """A wrapped DEK slot failed to authenticate — a wrong credential OR a
    tampered slot (FIBR-0019 § 4.2 / INV-3). Deliberately ONE type for both: the
    caller cannot act differently on them, and an error that distinguishes them
    is an oracle."""


class PasswordEmptyError(FinbreakError, ValueError):
    """A new master password was empty. A ``ValueError`` too, so a caller that
    treats every form refusal alike still catches it; a named type so a dialog
    can say it in translated words (FIBR-0395)."""


class PasswordMismatchError(FinbreakError, ValueError):
    """A new master password and its confirmation differ (FIBR-0395)."""


class VaultStateError(FinbreakError):
    """The vault on disk is not in a state the operation can use: one file of the
    vault/sidecar pair without the other (FIBR-0004 INV-5), a pair that does not
    belong together, or the case a subclass names. Catch a subclass first where its
    answer differs."""


class InterruptedRestoreError(VaultStateError):
    """A restore was interrupted and its ``*.old`` copies of the previous vault
    could not be moved back (full audit 2026-09-27 row 37). The copies are intact
    in ``directory``; a retry once it is writable recovers them. A subclass so a
    handler that does not know it still fails closed on the mixed pair."""

    def __init__(self, directory: object) -> None:
        super().__init__(f"interrupted restore could not be undone in {directory}")
        self.directory = directory


class NoRecoveryKeyError(VaultStateError):
    """The vault has no recovery slot, so the recovery route does not apply
    (FIBR-0019 § 6). Not a failed attempt: nothing was tried against a key, so
    the unlock throttle must not count it."""

    def __init__(self) -> None:
        super().__init__("this vault has no recovery key")


class RollbackAvailableError(VaultStateError):
    """§ 13.3's terminal branch, with D8's pre-upgrade copy verified beside it.

    Every route was exhausted **and** the password was right — and a ``.pre-v2``
    pair is on disk that opens with the very key the user just typed. § 13.3
    calls making that offer "the whole return on D8": the branch stops being
    terminal.

    A SUBCLASS of :class:`VaultStateError` on purpose. Every existing handler
    already fails closed on it with § 6's broken-pairing message, which is the
    correct fallback; a caller that can actually make the offer catches this one
    FIRST (FIBR-0019 § 13.3, FIBR-0307 finding 7).

    ``taken_at`` is when the copy was taken, as an ISO UTC string, or ``None``
    where its file time could not be read. The copy can sit beside a working
    vault for weeks, so the offer has to say how old it is (FIBR-0019 INV-15).
    """

    def __init__(self, message: str, *, taken_at: str | None = None) -> None:
        super().__init__(message)
        self.taken_at = taken_at


class VaultLockedError(FinbreakError):
    """An operation needing the vault was attempted while it is locked
    (FIBR-0004 INV-3)."""


VAULT_LOCKED = UserMessage(QT_TRANSLATE_NOOP("Refusal", "the vault is locked"))


class AccountInUseError(FinbreakError):
    """Deleting an account that still holds >= 1 transaction (FIBR-0005 INV-6)."""


class MixedCurrencyError(FinbreakError):
    """A figure was asked for over accounts in two or more currencies
    (FIBR-0087 INV-6). No figure finbreak computes adds them together."""


class CurrencyMismatchError(FinbreakError):
    """Moving a statement into an account of another currency (FIBR-0087
    INV-17). The move would relabel its amounts, so it is refused."""


class LastAccountError(FinbreakError):
    """Deleting the only remaining account (FIBR-0005 INV-6/D7); at least one
    account must always exist."""


class SchemaVersionError(FinbreakError):
    """The on-disk vault's schema version is newer than this build supports,
    or its version record is damaged (not a usable version) — a distinct
    condition from ``VaultStateError``'s presence mismatch (FIBR-0005 INV-4)."""


class ProtectedCategoryError(FinbreakError):
    """Editing or deleting a Type root (Income / Expenditure) is refused — the
    two roots are structural and permanent (FIBR-0006 INV-5/INV-6)."""


class CategoryHasChildrenError(FinbreakError):
    """Deleting a category that still has sub-categories (FIBR-0006 INV-6);
    remove the children first."""


class BackupError(FinbreakError):
    """A backup restore failed — a wrong backup password, a corrupt / truncated /
    entry-missing / traversal / oversized `.fbk`, an unknown container
    ``format_version``, a below-floor KDF params record, or a newer embedded
    schema. Restore normalises the underlying ``KdfPolicyError`` /
    ``SchemaVersionError`` / ``DatabaseError`` / ``zipfile.BadZipFile`` to this one
    type, and changes nothing on disk (FIBR-0014 INV-4/11/12)."""


class BackupDestinationError(BackupError):
    """An export was pointed at the live vault (or a file beside it that the
    open connection owns), which the final rename would replace. Its own type so
    the window can say so, rather than the size refusal's words (FIBR-0404)."""


class BackupStorageError(BackupError):
    """A restore failed for lack of disk — SQLite's SQLITE_FULL, or a write the OS
    refused for no space. Its own type so the window can name
    the disk rather than send the user to retype a password that was right
    (FIBR-0436). Still a ``BackupError``: nothing on disk changed."""


class BackupWriteError(BackupError):
    """A restore could not write to finbreak's data folder, for a reason other
    than space: an I/O or permission error, from the OS or SQLite. Its own type
    so the window can name the folder rather than a file and password that may
    both be right (FIBR-0575). Nothing on disk changed."""


class BackupMemoryError(BackupError):
    """A restore, a check of a backup or an export ran out of memory (FIBR-0565,
    FIBR-0566, FIBR-0584). Its own type so the window can name the
    memory rather than a file and password that may both be right (FIBR-0565).
    Nothing on disk changed."""


class BackupDamagedError(BackupError):
    """The password opens the backup and a page of it is damaged. Restored, it
    would leave a vault that does not open (FIBR-0587). Nothing on disk changed."""


class UpdateError(FinbreakError):
    """A recoverable auto-update failure surfaced to the user on an explicit
    **Update now** — an oversize/timed-out/dropped download or a disk error at
    swap (FIBR-0054 INV-10/INV-11). The session stays on the current version."""


class UpdateDownloadError(UpdateError):
    """The update's bytes never fully arrived — a dropped or stalled connection,
    a body shorter than advertised, or one over the size cap (FIBR-0054 INV-10/
    INV-11). Told apart from a bad signature so the user hears "try again", not
    a tamper alarm (full audit 2026-09-27 row 38)."""


class UpdateVerificationError(UpdateError):
    """A downloaded AppImage failed its Ed25519 signature check — the *core*
    integrity gate (FIBR-0054 INV-4). Nothing is installed; the temp is deleted."""
