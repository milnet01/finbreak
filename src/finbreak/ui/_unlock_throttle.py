"""``QSettings`` adapter for the failed-unlock backoff state (FIBR-0095).

Persists the two throttle facts in the plaintext ``window.ini`` — the same
pre-unlock store ``ui/_table_state.py`` / ``theme.py`` use — under
``unlock/fail_count`` (int) and ``unlock/last_fail`` (ISO-8601 UTC string).
Persisting (rather than an in-memory counter) is what stops the trivial
"just close and reopen the app" bypass: a relaunch reads the same file and still
owes the remaining delay.

Values are coerced **defensively in our own code** (not by trusting QSettings'
type-coercion): a missing/non-integer ``fail_count`` → ``0``, and a missing or
malformed ``last_fail`` (e.g. truncated by an interrupted write) → ``None``. Both
default fail-safe — the pure core turns a positive count with an unknown
``last_fail`` into the full delay. ``.sync()`` after every write so a same-process
read-back sees it (matching the existing ``ui/_table_state.py`` usage).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from argon2.exceptions import HashingError
from PySide6.QtCore import QCoreApplication, QSettings

from finbreak import paths
from finbreak.errors import KdfPolicyError
from finbreak.services.unlock_throttle import ThrottleState, remaining_lockout_seconds
from finbreak.ui._amount import format_count

_FAIL_COUNT_KEY = "unlock/fail_count"
_LAST_FAIL_KEY = "unlock/last_fail"


@dataclass(frozen=True)
class CheckResult:
    """One in-session password check. ``refused_for`` is the whole seconds still
    owed when the check was refused WITHOUT trying the password; ``0`` means the
    password was tried, and ``passed`` says whether it was right."""

    passed: bool
    refused_for: int = 0


class UnlockThrottle:
    """Reads/writes the backoff state in ``window.ini``. Stateless beyond the file:
    every method opens a fresh ``QSettings`` on the current
    ``paths.window_settings_path()`` (monkeypatched in tests), so a new instance —
    i.e. a relaunched app — always sees the latest persisted state."""

    @staticmethod
    def _settings() -> QSettings:
        return QSettings(str(paths.window_settings_path()), QSettings.Format.IniFormat)

    def load(self) -> ThrottleState:
        settings = self._settings()
        try:
            fail_count = int(settings.value(_FAIL_COUNT_KEY))
        except (TypeError, ValueError):
            fail_count = 0  # missing or non-integer → fail-safe 0
        try:
            parsed = datetime.fromisoformat(settings.value(_LAST_FAIL_KEY))
            # An offset-less ISO string (e.g. a write truncated before its
            # trailing "+00:00") parses without error but tz-NAIVE. The gate
            # subtracts it from a tz-aware `now`, which would raise TypeError and
            # crash the unlock dialog — so treat a naive value as malformed too
            # (fail-safe → None / full delay), never a crash. (FIBR-0095 INV-3.)
            last_fail: datetime | None = parsed if parsed.tzinfo is not None else None
        except (TypeError, ValueError):
            last_fail = None  # missing or malformed → fail-safe None (full delay)
        return ThrottleState(fail_count=fail_count, last_fail=last_fail)

    def remaining(self, now: datetime) -> float:
        """Seconds still owed before the next attempt is accepted, recomputed from
        persisted wall-clock state (the authoritative gate — spec D4).

        A stamp that is missing, malformed or in the future is re-stamped to
        ``now`` (spec D5, FIBR-0371). Every submit re-reads it, and a refused
        submit never reaches ``record_failure`` or ``reset``, so left alone such
        a stamp refused the owner until the clock caught up — or for ever."""
        state = self.load()
        last_fail = state.last_fail
        if state.fail_count > 0 and (last_fail is None or last_fail > now):
            settings = self._settings()
            settings.setValue(_LAST_FAIL_KEY, now.isoformat())
            settings.sync()
            last_fail = now
        return remaining_lockout_seconds(state.fail_count, last_fail, now)

    def record_failure(self, now: datetime) -> None:
        """Increment ``fail_count`` by one and stamp ``last_fail = now``."""
        state = self.load()
        settings = self._settings()
        settings.setValue(_FAIL_COUNT_KEY, state.fail_count + 1)
        settings.setValue(_LAST_FAIL_KEY, now.isoformat())
        settings.sync()

    def reset(self) -> None:
        """Clear both keys — called on a successful unlock, so a correct password
        never leaves the owner locked out (spec INV-5)."""
        settings = self._settings()
        settings.remove(_FAIL_COUNT_KEY)
        settings.remove(_LAST_FAIL_KEY)
        settings.sync()

    def check(
        self, verify: Callable[[], bool], clock: Callable[[], datetime]
    ) -> CheckResult:
        """Run one in-session master-password check under the unlock backoff.

        A check made after unlock (changing the recovery code, setting a hint)
        tests the same password the unlock dialog does, so it shares the same
        counter; unthrottled, it was a way around it (FIBR-0497). An exception
        from ``verify`` propagates and records nothing.

        ``clock`` is read again after ``verify``, whose Argon2id run takes
        real time: stamped with the time before it, a failure owed less than
        its delay (FIBR-0551)."""
        remaining = self.remaining(clock())
        if remaining > 0:
            return CheckResult(passed=False, refused_for=math.ceil(remaining))
        if verify():
            self.reset()
            return CheckResult(passed=True)
        self.record_failure(clock())
        return CheckResult(passed=False)


def refused_message(seconds: int) -> str:
    """What an in-session check says while the backoff refuses it."""
    return QCoreApplication.translate(
        "UnlockThrottle", "Too many wrong tries. Try again in {seconds}s."
    ).format(seconds=format_count(seconds))


# What stops an in-session check before it can answer: a security-settings file
# it cannot read, or too little memory for Argon2id (FIBR-0582).
CHECK_FAULTS = (KdfPolicyError, HashingError, MemoryError)


def check_fault_message(fault: BaseException) -> str:
    """What an in-session check says when one of ``CHECK_FAULTS`` stopped it."""
    # The sidecar reader reports a shortage of memory as a file it cannot read.
    short_of_memory = isinstance(fault.__cause__, MemoryError)
    if isinstance(fault, KdfPolicyError) and not short_of_memory:
        return QCoreApplication.translate(
            "UnlockThrottle",
            "finbreak can't read this vault's security-settings file (it's "
            "missing, damaged or on a failing disk), so it could not check your "
            "password. Your vault is still open: export a backup now, before you "
            "close finbreak.",
        )
    return derivation_failed_message()


def derivation_failed_message() -> str:
    """Argon2id itself failed, which says nothing about what was typed. The one
    copy: the unlock screen renders the same words."""
    return QCoreApplication.translate(
        "UnlockDialog",
        "finbreak could not check what you entered, because the "
        "security check itself failed — the computer may be short of "
        "memory. Close other programs and try again.",
    )
