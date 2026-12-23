"""FIBR-0083 — display wiring (D5/D6/D7/INV-1). See spec.md.

The Statements Period/Imported + Home Date cells render through the pure
formatter under a held ``DateTimePrefs``; formatting never mutates stored data;
a Settings Save pushes new prefs to the open tabs live. Vault under ``tmp_path``.
"""

from datetime import date

import pytest
from PySide6.QtCore import QDate, QDateTime, QTime, QTimeZone
from PySide6.QtWidgets import QComboBox

from conftest import _PW, _acct, cell_text
from finbreak.datetime_format import format_date, format_timestamp
from finbreak.services.auth import AuthService
from finbreak.services.categorization import CategorizationService
from finbreak.services.preferences import DateTimePrefs, PreferencesService
from finbreak.services.transactions import TransactionService
from finbreak.ui._datetime_prefs import DATETIME_SYSTEM
from finbreak.ui.alerts_dialog import AlertsDialog
from finbreak.ui.main_window import MainWindow
from finbreak.ui.settings import SettingsDialog
from finbreak.ui.statements import StatementsWidget
from finbreak.ui.transactions import TransactionsView

pytestmark = pytest.mark.features

_IMPORTED_AT = "2026-07-11T06:49:15.506928+00:00"
_JHB = DateTimePrefs("Africa/Johannesburg", "yyyy/MM/dd", "HH:mm")
_STMT_SQL = (
    "SELECT period_start, period_end, imported_at FROM statement_periods WHERE id=?"
)

# 10:30 UTC on 31 March 2026: Kiritimati (UTC+14) is on 1 April, Niue (UTC-11)
# on 30 March.
_FROZEN_UTC = QDateTime(QDate(2026, 3, 31), QTime(10, 30), QTimeZone.utc())


def _freeze_app_clock(monkeypatch: pytest.MonkeyPatch, instant: QDateTime) -> None:
    """Hold ``currentDateTimeUtc`` -- the one source ``today_in`` reads -- at
    ``instant``, so a test reading the clock twice cannot straddle a midnight."""
    import finbreak.datetime_format as dtf

    class _Frozen(QDateTime):
        @staticmethod
        def currentDateTimeUtc() -> QDateTime:  # type: ignore[override]
            return QDateTime(instant)

    monkeypatch.setattr(dtf, "QDateTime", _Frozen)


def _zone_off_the_system_day() -> str:
    """Kiritimati or Niue, whichever is not on the system zone's day now.

    They are always on different days, so one of them always qualifies."""
    from finbreak.datetime_format import today_in

    system_day = today_in(DATETIME_SYSTEM)
    for zone in ("Pacific/Kiritimati", "Pacific/Niue"):
        if today_in(zone) != system_day:
            return zone
    raise AssertionError("Kiritimati and Niue cannot both be on the system's day")


# Statements table columns (mirror ui/statements.py).
_COL_PERIOD = 1
_COL_IMPORTED = 3


@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


def _seed_statement(service) -> int:
    """A statement_periods row with a fixed period + UTC imported_at, so the
    formatted cells are deterministic. Returns the period id."""
    conn = service.vault.connection
    pid = conn.execute(
        "INSERT INTO statement_periods("
        "account_id, period_start, period_end, source_filename, imported_at) "
        "VALUES (?, '2026-06-01', '2026-06-30', 's.csv', ?)",
        (_acct(service), _IMPORTED_AT),
    ).lastrowid
    conn.commit()
    return pid


# ---- D5: Statements Period + Imported --------------------------------------


def test_statements_period_and_imported_use_prefs(qtbot, service):
    _seed_statement(service)
    widget = StatementsWidget(service, _JHB)
    qtbot.addWidget(widget)
    assert cell_text(widget._table, 0, _COL_PERIOD) == "2026/06/01 – 2026/06/30"
    assert cell_text(widget._table, 0, _COL_IMPORTED) == "2026/07/11 08:49"


# ---- D6: Transactions-tab Date (moved off Home when it became the dashboard) --


def test_transactions_date_uses_prefs(qtbot, service):
    TransactionService(service.vault).add_transaction(
        _acct(service), "2026-06-19", "-1.00", "coffee"
    )
    view = TransactionsView(
        TransactionService(service.vault),
        CategorizationService(service.vault),
        DateTimePrefs("system", "yyyy/MM/dd", "system"),
    )
    qtbot.addWidget(view)
    assert cell_text(view._table, 0, 0) == "2026/06/19"


# ---- INV-1: display-only, stored rows unchanged -----------------------------


def test_render_does_not_mutate_stored_rows(qtbot, service):
    pid = _seed_statement(service)
    TransactionService(service.vault).add_transaction(
        _acct(service), "2026-06-19", "-1.00", "coffee"
    )
    conn = service.vault.connection
    stmt_before = conn.execute(_STMT_SQL, (pid,)).fetchone()
    txn_before = conn.execute("SELECT occurred_on FROM transactions").fetchone()

    sw = StatementsWidget(service, _JHB)
    qtbot.addWidget(sw)
    tv = TransactionsView(
        TransactionService(service.vault),
        CategorizationService(service.vault),
        _JHB,
    )
    qtbot.addWidget(tv)

    assert (
        conn.execute(_STMT_SQL, (pid,)).fetchone()
        == stmt_before
        == ("2026-06-01", "2026-06-30", _IMPORTED_AT)
    )
    assert conn.execute("SELECT occurred_on FROM transactions").fetchone() == txn_before


# ---- D7 (widget): set_datetime_prefs re-renders -----------------------------


def test_widget_set_datetime_prefs_rerenders(qtbot, service):
    _seed_statement(service)
    widget = StatementsWidget(service, _JHB)
    qtbot.addWidget(widget)
    widget.set_datetime_prefs(DateTimePrefs("UTC", "yyyy-MM-dd", "HH:mm"))
    # Same instant, now in UTC with a dashed date.
    assert (
        cell_text(widget._table, 0, _COL_IMPORTED)
        == format_timestamp(_IMPORTED_AT, "UTC", "yyyy-MM-dd", "HH:mm")
        == "2026-07-11 06:49"
    )


# ---- D7 (shell): a Settings Save pushes new prefs to the open tabs ----------


def test_settings_save_pushes_prefs_to_open_tabs(qtbot, service):
    _seed_statement(service)
    TransactionService(service.vault).add_transaction(
        _acct(service), "2026-06-19", "-1.00", "coffee"
    )
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()

    # Fresh vault -> the shell holds all-"system" prefs; change the date format.
    window._action_settings.trigger()
    dialog = window._dialog
    assert isinstance(dialog, SettingsDialog)
    date_combo = dialog.findChild(QComboBox, "settings_date_format")
    assert date_combo is not None
    date_combo.setCurrentIndex(date_combo.findData("yyyy/MM/dd"))
    dialog._on_save()  # emits saved -> _on_settings_saved re-reads + pushes

    assert window._prefs.date_format == "yyyy/MM/dd"
    # The Date column lives on the Transactions tab now (Home is the dashboard).
    transactions_tab = window._transactions_tab
    statements_tab = window._statements_tab
    assert transactions_tab is not None and statements_tab is not None
    assert (
        cell_text(transactions_tab._table, 0, 0)
        == format_date("2026-06-19", "yyyy/MM/dd")
        == "2026/06/19"
    )
    assert cell_text(statements_tab._table, 0, _COL_PERIOD) == (
        "2026/06/01 – 2026/06/30"
    )


# --------------------------------------------------------------------------- #
# FIBR-0204 — a pinned timezone survives a Save even if the combo can't offer it
# --------------------------------------------------------------------------- #
def test_FIBR0204_unofferable_timezone_is_preserved_not_downgraded(qtbot, monkeypatch):
    """A stored timezone the combo cannot offer must round-trip, not silently
    become "system".

    `populate_datetime_combos` fills the combo from `QTimeZone.availableTimeZoneIds()`
    and preselects with `select_combo_data`, whose contract is to leave the
    selection UNCHANGED when `findData` misses — so the combo rests on item 0,
    `system`. `read_datetime_prefs` is unguarded and `SettingsDialog._on_save`
    writes it on EVERY save, touched or not. So opening Settings to change the
    auto-lock timeout and pressing Save silently repoints every timestamp at the
    machine's local zone: a wrong-day render for any transaction near midnight.

    The list follows the host's tzdata, and a vault is portable (backup/restore,
    or the same account on two machines). Zone ids really are renamed between
    releases — `Europe/Kiev` to `Europe/Kyiv`, `Asia/Rangoon` to `Asia/Yangon` —
    so a pref set on one machine can be unofferable on another. The monkeypatch
    below stands in for exactly that difference; the guard is what matters, not
    which id happens to be missing on today's box.
    """
    from finbreak.ui import _datetime_prefs

    pinned = "Africa/Johannesburg"
    assert QTimeZone(pinned.encode()).isValid(), "fixture must use a real zone"

    # Simulate a host whose tzdata does not enumerate the stored id.
    monkeypatch.setattr(
        _datetime_prefs,
        "_available_zone_ids",
        lambda: ["Europe/London", "America/New_York"],
    )

    tz, date, time = QComboBox(), QComboBox(), QComboBox()
    for combo in (tz, date, time):
        qtbot.addWidget(combo)
    _datetime_prefs.populate_datetime_combos(
        tz,
        date,
        time,
        system_tz_label="System",
        system_date_label="System",
        system_time_label="System",
        current=DateTimePrefs(
            timezone=pinned, date_format=DATETIME_SYSTEM, time_format=DATETIME_SYSTEM
        ),
    )

    read_back = _datetime_prefs.read_datetime_prefs(tz, date, time)
    assert read_back.timezone == pinned, (
        "an unrelated Save must not downgrade a pinned timezone to 'system' just "
        "because this host's tzdata does not enumerate it"
    )


# --------------------------------------------------------------------------- #
# FIBR-0327 — the pinned zone decides what "today" is, not just how a timestamp
# is displayed. Reporting, alerts and the forecast ran off `date.today()` (the
# machine's zone) while the Settings pin was display-only, so at a month
# boundary a whole month of totals moved with the traveller rather than with
# the vault.
# --------------------------------------------------------------------------- #
def test_FIBR0327_app_clock_follows_the_pinned_zone(monkeypatch):
    """Two zones 25 hours apart disagree about the calendar day, at a month
    boundary here, which is where the totals move.

    The clock is frozen: read live, a midnight passing between the reads below
    failed the test for a reason that is not the app's."""
    from finbreak.datetime_format import set_app_timezone, today, today_in

    _freeze_app_clock(monkeypatch, _FROZEN_UTC)
    east = today_in("Pacific/Kiritimati")  # UTC+14
    west = today_in("Pacific/Niue")  # UTC-11
    assert (east, west) == (date(2026, 4, 1), date(2026, 3, 30)), (
        "precondition: the frozen instant puts the two zones on different days, "
        "or the legs below prove nothing about which clock the app reads.\n"
        f"  actual:   {east} vs {west}"
    )

    try:
        set_app_timezone("Pacific/Kiritimati")
        assert today() == east
        set_app_timezone("Pacific/Niue")
        assert today() == west
    finally:
        set_app_timezone(DATETIME_SYSTEM)


def test_FIBR0327_unknown_or_empty_zone_falls_back_to_the_system_day(monkeypatch):
    """A stored pref can be a zone this build does not know (an OS update, a
    vault from another machine). It must not crash or return a wrong day.

    One reading of the clock could not tell the system zone from a fixed one --
    UTC, say -- whenever the two share a day. So the fallback's zone is checked
    by id, and its day is checked at every hour of a frozen day."""
    from finbreak.datetime_format import (
        _resolve_zone,
        set_app_timezone,
        today,
        today_in,
    )

    assert _resolve_zone("Not/AZone").id() == QTimeZone.systemTimeZoneId(), (
        "an unknown zone must fall back to the system zone, not a fixed one.\n"
        f"  expected: {QTimeZone.systemTimeZoneId()!r}\n"
        f"  actual:   {_resolve_zone('Not/AZone').id()!r}"
    )
    try:
        set_app_timezone("")
        for hour in range(24):
            _freeze_app_clock(monkeypatch, _FROZEN_UTC.addSecs(hour * 3600))
            system_day = today_in(DATETIME_SYSTEM)
            assert today_in("Not/AZone") == system_day, f"unknown zone, +{hour} h"
            assert today() == system_day, f"empty pref, +{hour} h"
    finally:
        set_app_timezone(DATETIME_SYSTEM)


def test_FIBR0327_main_window_pushes_the_stored_pin_into_the_app_clock(
    qtbot, tmp_path, monkeypatch
):
    """The outcome, not the mechanism: after a Settings save the app clock is on
    the stored zone, so the next Home refresh computes its month there.

    The pinned zone must be on a different day from the system zone, or a save
    that never reached the app clock would pass."""
    import finbreak.datetime_format as dtf
    from finbreak.datetime_format import today_in

    _freeze_app_clock(monkeypatch, _FROZEN_UTC)
    zone = _zone_off_the_system_day()
    auth = AuthService(tmp_path / "vault.db", tmp_path / "vault.kdf.json")
    auth.first_run(bytearray(_PW), "ZAR")
    try:
        window = MainWindow(auth)
        qtbot.addWidget(window)
        PreferencesService(auth.vault).set_datetime_prefs(
            DateTimePrefs(zone, DATETIME_SYSTEM, DATETIME_SYSTEM)
        )
        window._on_settings_saved()
        assert dtf.today() == today_in(zone), (
            f"the saved pin ({zone}) did not reach the app clock.\n"
            f"  expected: {today_in(zone)}\n"
            f"  actual:   {dtf.today()} (the system day is "
            f"{today_in(DATETIME_SYSTEM)})"
        )
    finally:
        dtf.set_app_timezone(DATETIME_SYSTEM)
        auth.lock()


def test_FIBR0327_no_ui_module_reads_the_os_clock_directly():
    """FIBR-0327 replaced `date.today()` with the pinned-zone app clock at every
    UI site. Nothing stops the next one.

    A guard rather than a CLAUDE.md paragraph, because the failure is silent:
    one `date.today()` in a refresh path puts that widget on the machine's day
    while every sibling is on the user's, and at a month boundary the two
    disagree about which month's totals to show. There is no lint rule for it.

    Services are deliberately OUT of scope. `reporting.py` and `pdf_export.py`
    require `today` from their caller (FIBR-0391), and importing
    `datetime_format` there would pull QtCore into the Qt-free service layer.
    """
    import re
    from pathlib import Path

    ui_dir = Path(__file__).resolve().parents[3] / "src" / "finbreak" / "ui"
    # Every spelling of "what day is it on this machine", not just one: the
    # Qt-idiomatic QDate.currentDate() slipped past a date.today()-only pattern at
    # three sites (full audit 2026-09-27, row 11). A timezone-aware
    # datetime.now(UTC) is legitimate -- the unlock throttle keys on it -- so only
    # the naive forms are banned.
    pattern = re.compile(
        r"\bdate\.today\(\)"
        r"|\bQDate\.currentDate\(\)"
        r"|\bQDateTime\.currentDateTime\(\)"
        r"|\bdatetime\.today\(\)"
        r"|\bdatetime\.now\(\)"
    )
    offenders = [
        f"{path.name}:{n}"
        for path in sorted(ui_dir.glob("*.py"))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert offenders == [], (
        "these UI sites read the OS clock instead of the pinned-zone app clock; "
        "use `from finbreak.datetime_format import today as app_today`:\n  "
        + "\n  ".join(offenders)
    )


def test_manual_entry_defaults_to_the_pinned_zones_day(qtbot, service, monkeypatch):
    """Full audit 2026-09-27, row 11: the Add-transaction dialog opened on the
    machine's day, not the user's. Freezes the clock, so no midnight can fall
    between the dialog's read and the expected day, and pins a zone that is on
    another day than the system's."""
    import finbreak.datetime_format as dtf
    from finbreak.datetime_format import today_in
    from finbreak.ui.manual_entry import ManualEntryDialog

    _freeze_app_clock(monkeypatch, _FROZEN_UTC)
    zone = _zone_off_the_system_day()
    expected = today_in(zone)
    dtf.set_app_timezone(zone)
    try:
        dialog = ManualEntryDialog(service)
        qtbot.addWidget(dialog)
        shown = dialog._date.date()
        assert (shown.year(), shown.month(), shown.day()) == (
            expected.year,
            expected.month,
            expected.day,
        ), f"the dialog opened on {shown.toString()}, not {zone}'s day"
    finally:
        dtf.set_app_timezone(DATETIME_SYSTEM)


def test_FIBR0327_a_free_typed_zone_is_what_gets_saved(qtbot, monkeypatch):
    """FIBR-0327 — the timezone combo is editable so a zone this host does not
    enumerate can still be pinned, and the guard for that could never fire.

    Typing text that matches no item leaves ``currentIndex`` — and so
    ``currentData()`` — on the PREVIOUS item, while the field shows what was
    typed. Measured: select Africa/Johannesburg, type Europe/Kyiv, and
    ``currentData()`` still reads Africa/Johannesburg. The old guard keyed on
    ``currentData()`` not being a ``str``, so it was dead code, and Save quietly
    wrote back the zone the user had just replaced.

    Since FIBR-0327 the pinned zone also decides what "today" is, so this is a
    wrong-day render from a preference the user believes they changed.
    """
    from finbreak.ui import _datetime_prefs

    typed = "Europe/Kyiv"
    assert QTimeZone(typed.encode()).isValid(), "fixture must use a real zone"

    # A host whose list offers neither the starting zone nor the typed one.
    monkeypatch.setattr(
        _datetime_prefs,
        "_available_zone_ids",
        lambda: ["Africa/Johannesburg", "Europe/London"],
    )
    tz, date, time = QComboBox(), QComboBox(), QComboBox()
    for combo in (tz, date, time):
        qtbot.addWidget(combo)
    _datetime_prefs.populate_datetime_combos(
        tz,
        date,
        time,
        system_tz_label="System",
        system_date_label="System",
        system_time_label="System",
        current=DateTimePrefs(
            timezone="Africa/Johannesburg",
            date_format=DATETIME_SYSTEM,
            time_format=DATETIME_SYSTEM,
        ),
    )

    tz.setCurrentText(typed)  # what free-typing into the field does

    assert tz.currentData() == "Africa/Johannesburg", (
        "precondition: the selected ITEM is still the old zone — that is the "
        "whole trap, and without it this test proves nothing"
    )
    read_back = _datetime_prefs.read_datetime_prefs(tz, date, time)
    assert read_back.timezone == typed, (
        "FIBR-0327: Save must write the zone the field is showing.\n"
        f"  expected: {typed}\n  actual:   {read_back.timezone}"
    )


def test_FIBR0327_free_typed_nonsense_still_degrades_to_system(qtbot):
    """Text that names no zone at all is not a pin — it degrades, so the field
    never persists something no clock can read."""
    from finbreak.ui import _datetime_prefs

    tz, date, time = QComboBox(), QComboBox(), QComboBox()
    for combo in (tz, date, time):
        qtbot.addWidget(combo)
    _datetime_prefs.populate_datetime_combos(
        tz,
        date,
        time,
        system_tz_label="System",
        system_date_label="System",
        system_time_label="System",
        current=DateTimePrefs(
            timezone=DATETIME_SYSTEM,
            date_format=DATETIME_SYSTEM,
            time_format=DATETIME_SYSTEM,
        ),
    )

    tz.setCurrentText("Narnia/Cair_Paravel")

    assert _datetime_prefs.read_datetime_prefs(tz, date, time).timezone == (
        DATETIME_SYSTEM
    )


def test_FIBR0327_selecting_the_system_item_still_reads_as_system(qtbot):
    """The System item's LABEL is translated prose and its data is the sentinel,
    so the text-decides rule must not mistake a plain selection for free text."""
    from finbreak.ui import _datetime_prefs

    tz, date, time = QComboBox(), QComboBox(), QComboBox()
    for combo in (tz, date, time):
        qtbot.addWidget(combo)
    _datetime_prefs.populate_datetime_combos(
        tz,
        date,
        time,
        system_tz_label="Use this computer's time zone",
        system_date_label="System",
        system_time_label="System",
        current=DateTimePrefs(
            timezone="Africa/Johannesburg",
            date_format=DATETIME_SYSTEM,
            time_format=DATETIME_SYSTEM,
        ),
    )
    tz.setCurrentIndex(0)

    assert _datetime_prefs.read_datetime_prefs(tz, date, time).timezone == (
        DATETIME_SYSTEM
    )


def test_FIBR0328_settings_save_reaches_the_transfers_recurring_forecast_tabs(
    qtbot, service
):
    """The three tabs that showed raw ISO dates are wired into the shell's prefs
    — at construction and on a Settings Save (2026-08-31 audit, LOW/INFO).

    They rendered raw ISO, so there was nothing for a preference to change, and
    they were in neither the construction site nor the live-refresh block. Fixing
    the rendering without this leaves a preference that reaches four tabs and not
    the other three, which is worse than one that reaches none.

    This locks the WIRING. What each tab does with the prefs once it has them is
    locked by its own suite — the Date column in tests/features/transfers/, Next
    due in tests/features/recurring/, and the headline, provenance and events
    table in tests/features/forecast/.
    """
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()

    tabs = {
        "transfers": window._transfers_tab,
        "recurring": window._recurring_tab,
        "forecast": window._forecast_tab,
    }
    for name, tab in tabs.items():
        assert tab is not None, f"the {name} tab was not built"
        assert tab._prefs is window._prefs, (
            f"the {name} tab was constructed without the shell's prefs, so it "
            "renders in the system format until the first Settings Save"
        )

    window._action_settings.trigger()
    dialog = window._dialog
    assert isinstance(dialog, SettingsDialog)
    date_combo = dialog.findChild(QComboBox, "settings_date_format")
    assert date_combo is not None
    date_combo.setCurrentIndex(date_combo.findData("yyyy/MM/dd"))
    dialog._on_save()

    assert window._prefs.date_format == "yyyy/MM/dd"
    for name, tab in tabs.items():
        assert tab is not None
        assert tab._prefs.date_format == "yyyy/MM/dd", (
            f"a Settings Save did not reach the {name} tab, so its dates stay "
            "in the old format until the app is relaunched"
        )

    # The alerts dialog is rebuilt on every open, so it needs no setter — but it
    # does need the prefs handed to it at that point. Checked here rather than in
    # the alerts suite, which constructs the dialog itself and so cannot see
    # whether the shell passes them.
    window._open_alerts()
    alerts = window._dialog
    assert isinstance(alerts, AlertsDialog)
    assert alerts._prefs.date_format == "yyyy/MM/dd", (
        "the shell opened the alerts dialog without its date prefs, so a missed "
        "payment's due date reads in the system format"
    )
