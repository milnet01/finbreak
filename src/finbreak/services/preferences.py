"""How the app shows and copies things: the user's display preferences, read from
and written to the vault's ``settings`` table.

Apart from ``services.auth``, which guards the vault, so a display setting changes
no security code. The auto-lock timeout is not here: it is a lock, not a display.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlcipher3.dbapi2 import Connection

from finbreak.models import NegativeStyle
from finbreak.repositories.settings import SettingsRepository
from finbreak.services.reporting import (
    MODE_CURRENT_MONTH,
    MODE_PREVIOUS_MONTH,
    MODE_SPECIFIC_MONTH,
    MODE_SPECIFIC_YEAR,
    MODE_YEAR_TO_DATE,
    ReportPrefs,
)
from finbreak.vault import Vault

# Clipboard auto-clear timeout in seconds (FIBR-0032): how long a copied amount /
# description lingers before ClipboardAutoClear wipes it (if the clipboard still
# holds our value). Read fresh per copy; DEFAULT applies on an absent / non-int /
# out-of-set stored value. 0 == "Never" (copy without auto-clear). The single home
# for both constants — the UI imports them, never redefining.
ALLOWED_CLIPBOARD_CLEAR_SECONDS = (10, 30, 60, 0)
DEFAULT_CLIPBOARD_CLEAR_SECONDS = 30

# The datetime display prefs (FIBR-0083) share one sentinel: "system" means
# resolve dynamically at display time (follow the OS); a concrete value pins it.
DATETIME_SYSTEM = "system"

# Amount display prefs (FIBR-0105) — how the Home Amount column renders negatives.
# Two independent, defaulted keys in the vault ``settings`` table (no schema
# change). Defaults (absent key) are the friendly non-accountant choice.
# Derived from the NegativeStyle StrEnum rather than restated, so the allowed set
# and the enum cannot drift (FIBR-0216).
ALLOWED_NEGATIVE_STYLES = tuple(s.value for s in NegativeStyle)
DEFAULT_NEGATIVE_STYLE = NegativeStyle.MINUS.value
DEFAULT_AMOUNT_COLOUR = True

# The five valid dashboard period modes (FIBR-0012 D2). A stored mode outside this
# set falls back to previous-month in ``report_prefs`` — a corrupt / hand-edited
# value must not crash the dashboard (INV-2).
_REPORT_MODES = frozenset(
    {
        MODE_PREVIOUS_MONTH,
        MODE_CURRENT_MONTH,
        MODE_SPECIFIC_MONTH,
        MODE_YEAR_TO_DATE,
        MODE_SPECIFIC_YEAR,
    }
)


def _parse_optional_int(raw: str | None) -> int | None:
    """An ``int`` from a stored settings string, or ``None`` for an empty / absent
    / non-integer value (the year/month keys are empty strings for relative modes)."""
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


@dataclass(frozen=True)
class DateTimePrefs:
    """The user's display prefs — each a stored string (an IANA zone id / a Qt
    format token, or the ``"system"`` sentinel). Frozen: display formatting reads
    but never mutates them (FIBR-0083 INV-1)."""

    timezone: str
    date_format: str
    time_format: str


# What a screen uses until it is given the vault's stored prefs.
SYSTEM_DATETIME_PREFS = DateTimePrefs(DATETIME_SYSTEM, DATETIME_SYSTEM, DATETIME_SYSTEM)


@dataclass(frozen=True)
class AmountPrefs:
    """How the Home Amount column renders negatives (FIBR-0105). ``negative_style``
    is ``"minus"`` or ``"brackets"``; ``colour`` toggles red/green direction tint.
    Frozen: the display layer reads but never mutates these (INV-1)."""

    negative_style: str
    colour: bool


# The stored form of each group. The setters here and ``AuthService.save_settings``
# share them, so one Save cannot store a value differently from the other.
def clipboard_clear_values(seconds: int) -> dict[str, str]:
    if seconds not in ALLOWED_CLIPBOARD_CLEAR_SECONDS:
        raise ValueError(
            f"clipboard clear timeout must be one of {ALLOWED_CLIPBOARD_CLEAR_SECONDS}"
        )
    return {"clipboard_clear_seconds": str(seconds)}


def datetime_values(prefs: DateTimePrefs) -> dict[str, str]:
    return {
        "timezone": prefs.timezone,
        "date_format": prefs.date_format,
        "time_format": prefs.time_format,
    }


def amount_values(prefs: AmountPrefs) -> dict[str, str]:
    return {
        "amount_negative_style": prefs.negative_style,
        "amount_colour": "true" if prefs.colour else "false",
    }


# The reads, with their fallbacks. Module functions, so the PDF export reads the
# same prefs from a connection without a ``PreferencesService``.
def read_datetime_prefs(conn: Connection) -> DateTimePrefs:
    """The three display prefs from the vault settings, each defaulting to
    ``"system"`` when absent (a fresh / pre-FIBR-0083 vault). The ``"system"``
    sentinel is kept verbatim — expanded to a concrete zone/locale only at
    display time (D4)."""
    repo = SettingsRepository(conn)
    return DateTimePrefs(
        timezone=repo.get("timezone") or DATETIME_SYSTEM,
        date_format=repo.get("date_format") or DATETIME_SYSTEM,
        time_format=repo.get("time_format") or DATETIME_SYSTEM,
    )


def read_amount_prefs(conn: Connection) -> AmountPrefs:
    """The two amount-display prefs from the vault settings. Each falls back to
    its default independently (INV-5): an ``amount_negative_style`` outside
    ``ALLOWED_NEGATIVE_STYLES`` resolves to ``"minus"``; an ``amount_colour`` that
    isn't exactly ``"true"`` / ``"false"`` resolves to ON — a bad/absent stored
    value never crashes the display."""
    repo = SettingsRepository(conn)
    style = repo.get("amount_negative_style")
    if style not in ALLOWED_NEGATIVE_STYLES:
        style = DEFAULT_NEGATIVE_STYLE
    stored_colour = repo.get("amount_colour")
    if stored_colour in ("true", "false"):
        colour = stored_colour == "true"
    else:
        colour = DEFAULT_AMOUNT_COLOUR
    return AmountPrefs(negative_style=style, colour=colour)


class PreferencesService:
    """Each reader falls back to its default on an absent or unusable stored value;
    each setter raises ``VaultLockedError`` on a locked vault."""

    def __init__(self, vault: Vault):
        self._vault = vault

    # --- clipboard auto-clear config (FIBR-0032) --------------------------- #
    def clipboard_clear_seconds(self) -> int:
        """The configured clipboard auto-clear timeout in seconds, read from the
        vault settings. Falls back to ``DEFAULT_CLIPBOARD_CLEAR_SECONDS`` for an
        absent key, a non-integer stored value, or a value outside
        ``ALLOWED_CLIPBOARD_CLEAR_SECONDS`` (INV-5)."""
        raw = SettingsRepository(self._vault.connection).get("clipboard_clear_seconds")
        if raw is None:
            return DEFAULT_CLIPBOARD_CLEAR_SECONDS
        try:
            seconds = int(raw)
        except ValueError:
            return DEFAULT_CLIPBOARD_CLEAR_SECONDS
        return (
            seconds
            if seconds in ALLOWED_CLIPBOARD_CLEAR_SECONDS
            else DEFAULT_CLIPBOARD_CLEAR_SECONDS
        )

    def set_clipboard_clear_seconds(self, seconds: int) -> None:
        """Validate then persist the clipboard auto-clear timeout. Rejects a value
        outside ``ALLOWED_CLIPBOARD_CLEAR_SECONDS`` before any write (INV-5); a locked
        vault raises ``VaultLockedError`` from ``Vault.connection``, guarded
        dialog-side like auto-lock. Unlike the auto-lock timeout there is no live
        timer to re-arm — the timeout is read fresh per copy (D3)."""
        values = clipboard_clear_values(seconds)
        SettingsRepository(self._vault.connection).set_many(values)

    # --- datetime display prefs config (FIBR-0083) ------------------------- #
    def datetime_prefs(self) -> DateTimePrefs:
        """The display prefs, with ``read_datetime_prefs``' fallbacks."""
        return read_datetime_prefs(self._vault.connection)

    def set_datetime_prefs(self, prefs: DateTimePrefs) -> None:
        """Persist the three display prefs. A
        locked vault raises ``VaultLockedError`` from ``Vault.connection`` — the
        write is guarded dialog-side, like auto-lock (INV-5 defence in depth)."""
        SettingsRepository(self._vault.connection).set_many(datetime_values(prefs))

    # --- amount display prefs config (FIBR-0105) --------------------------- #
    def amount_prefs(self) -> AmountPrefs:
        """The amount prefs, with ``read_amount_prefs``' fallbacks."""
        return read_amount_prefs(self._vault.connection)

    def set_amount_prefs(self, prefs: AmountPrefs) -> None:
        """Persist both amount-display prefs (mirrors ``set_datetime_prefs``); the
        bool ``colour`` is stored as the ``"true"`` / ``"false"`` token. A locked
        vault raises ``VaultLockedError`` from ``Vault.connection`` — guarded
        dialog-side, like auto-lock (INV-2 defence in depth)."""
        SettingsRepository(self._vault.connection).set_many(amount_values(prefs))

    # --- dashboard period prefs config (FIBR-0012) ------------------------- #
    def report_prefs(self) -> ReportPrefs:
        """Read the persisted dashboard period from the vault settings, mirroring
        ``amount_prefs`` / ``datetime_prefs`` — each of the three keys parsed
        defensively (INV-2). An unknown ``report_period_mode`` → previous-month;
        an empty / absent / non-int ``year`` / ``month`` → ``None``; a year outside
        1–9999 or a month outside 1–12 → ``None`` (either would make
        ``resolve_period``'s ``date(...)`` raise). A **specific** mode read back with
        its required field missing / unparseable / out-of-range downgrades to
        previous-month, so ``resolve_period`` never sees a specific mode with a
        ``None`` field (D2)."""
        repo = SettingsRepository(self._vault.connection)
        mode = repo.get("report_period_mode")
        if mode not in _REPORT_MODES:
            return ReportPrefs(MODE_PREVIOUS_MONTH)
        # Bound BOTH fields to date-constructible ranges (year 1–9999, month 1–12):
        # an out-of-range year (0 / negative / >9999) parses as an int but would make
        # resolve_period's date(...) raise, so it must downgrade like a missing field
        # (INV-2 "never an error"), not just a bad month.
        raw_year = _parse_optional_int(repo.get("report_period_year"))
        year = raw_year if raw_year is not None and 1 <= raw_year <= 9999 else None
        raw_month = _parse_optional_int(repo.get("report_period_month"))
        month = raw_month if raw_month is not None and 1 <= raw_month <= 12 else None
        if mode == MODE_SPECIFIC_MONTH and (year is None or month is None):
            return ReportPrefs(MODE_PREVIOUS_MONTH)
        if mode == MODE_SPECIFIC_YEAR and year is None:
            return ReportPrefs(MODE_PREVIOUS_MONTH)
        return ReportPrefs(mode=mode, year=year, month=month)

    def set_report_prefs(self, prefs: ReportPrefs) -> None:
        """Persist the dashboard period across the three ``settings`` keys (mirrors
        ``set_amount_prefs``). ``year`` / ``month`` are written as **empty strings**
        for a mode that carries neither (the three relative modes), so the
        round-trip is total (INV-2). A locked vault raises ``VaultLockedError`` from
        ``Vault.connection`` — guarded dialog-side, like auto-lock."""
        SettingsRepository(self._vault.connection).set_many(
            {
                "report_period_mode": prefs.mode,
                "report_period_year": "" if prefs.year is None else str(prefs.year),
                "report_period_month": "" if prefs.month is None else str(prefs.month),
            }
        )
