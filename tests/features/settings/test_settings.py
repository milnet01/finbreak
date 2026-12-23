"""FIBR-0055 — Settings screen (configurable auto-lock timeout).

Enforces tests/features/settings/spec.md. Service-level legs (INV-1..5, INV-7
defence-in-depth, D6) run headless against ``AuthService`` + ``SettingsRepository``;
the UI legs (INV-6..9) drive the shell + ``SettingsDialog`` via ``qtbot``. Every
vault lives under ``tmp_path``; no network, no real data.
"""

from dataclasses import FrozenInstanceError

import pytest
import shiboken6
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
)

from conftest import _PW
from finbreak.errors import VaultLockedError
from finbreak.repositories.settings import SettingsRepository
from finbreak.services.auth import (
    ALLOWED_AUTO_LOCK_MINUTES,
    DEFAULT_AUTO_LOCK_MINUTES,
    AuthService,
)
from finbreak.services.preferences import AmountPrefs, DateTimePrefs, PreferencesService
from finbreak.services.transactions import TransactionService
from finbreak.ui.main_window import MainWindow
from finbreak.ui.settings import SettingsDialog

pytestmark = pytest.mark.features


# --------------------------------------------------------------------------- #
# Fixtures + helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")  # first-run migrates straight to latest
    yield svc
    svc.lock()


def _shell(qtbot, service) -> MainWindow:
    """An unlocked MainWindow driven past routing, as a real unlock success does."""
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._enter_unlocked()
    return window


def _combo(dialog: SettingsDialog) -> QComboBox:
    # Pinned to the auto-lock combo by objectName — the dialog now holds several
    # combos (FIBR-0083 added timezone/date/time), so a bare findChild is ambiguous.
    combo = dialog.findChild(QComboBox, "settings_auto_lock")
    assert combo is not None
    return combo


def _settings_dialog(window) -> SettingsDialog:
    """The shell's open Settings dialog, failing if none is open."""
    dialog = window._dialog
    assert isinstance(dialog, SettingsDialog)
    return dialog


def _home_amount_prefs(window):
    """The Home tab's amount prefs, failing if the shell has no Home tab."""
    assert window._home_tab is not None
    return window._home_tab._amount_prefs


def _click_save(dialog: SettingsDialog) -> None:
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    box.button(QDialogButtonBox.StandardButton.Ok).click()


def _click_cancel(dialog: SettingsDialog) -> None:
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    box.button(QDialogButtonBox.StandardButton.Cancel).click()


# --------------------------------------------------------------------------- #
# INV-1 — auto_lock_minutes() reads the vault with a guarded default
# --------------------------------------------------------------------------- #
def test_INV1_default_when_absent(service):
    assert service.auto_lock_minutes() == DEFAULT_AUTO_LOCK_MINUTES == 10


def test_INV1_reads_stored_valid(service):
    SettingsRepository(service.vault.connection).set("auto_lock_minutes", "5")
    assert service.auto_lock_minutes() == 5


def test_INV1_non_integer_falls_back(service):
    SettingsRepository(service.vault.connection).set("auto_lock_minutes", "abc")
    assert service.auto_lock_minutes() == 10


def test_INV1_out_of_set_falls_back(service):
    # 7 parses as an int but is not an offered choice -> secure default.
    SettingsRepository(service.vault.connection).set("auto_lock_minutes", "7")
    assert service.auto_lock_minutes() == 10


# --------------------------------------------------------------------------- #
# INV-2 — set_auto_lock_minutes validates, persists, re-arms (in that order)
# --------------------------------------------------------------------------- #
def test_INV2_invalid_rejected(service, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "_arm_timer", lambda: calls.append(1))
    before = service.auto_lock_minutes()
    with pytest.raises(ValueError):
        service.set_auto_lock_minutes(7)  # 7 not in ALLOWED
    assert service.auto_lock_minutes() == before, "no write on a rejected value"
    assert calls == [], "the timer is not re-armed on rejection"


def test_INV2_valid_persists_and_rearms(service, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "_arm_timer", lambda: calls.append(1))
    service.set_auto_lock_minutes(5)
    assert service.auto_lock_minutes() == 5
    assert calls == [1], "a valid change re-arms the timer once"


# --------------------------------------------------------------------------- #
# INV-3 — the persisted value drives the live idle timer
# --------------------------------------------------------------------------- #
def test_INV3_arm_timer_uses_value(qtbot, service):
    # qtbot guarantees a live QApplication, so _arm_timer actually starts a QTimer.
    service.set_auto_lock_minutes(1)
    assert service._timer is not None
    assert service._timer.interval() == 1 * 60 * 1000


# --------------------------------------------------------------------------- #
# FIBR-0135 — "Never" (0) disables the idle timer; lock-on-exit + manual lock hold
# --------------------------------------------------------------------------- #
def test_never_is_offered_but_last_so_the_fallback_stays_aggressive():
    # 0 == Never is a valid choice, but it must be LAST so a select_combo_data miss
    # safe-fails to index 0 (the most-aggressive lock), never to "Never".
    assert 0 in ALLOWED_AUTO_LOCK_MINUTES
    assert ALLOWED_AUTO_LOCK_MINUTES[0] == 1
    assert ALLOWED_AUTO_LOCK_MINUTES[-1] == 0


def test_never_stops_the_idle_timer(qtbot, service):
    service.set_auto_lock_minutes(0)
    assert service.auto_lock_minutes() == 0
    assert service._timer is not None
    assert not service._timer.isActive()  # armed to "Never" => the timer is stopped


def test_activity_does_not_rearm_when_never(qtbot, service):
    # User interaction must NOT silently re-enable idle-lock once "Never" is chosen.
    service.set_auto_lock_minutes(0)
    service.notify_activity()
    assert not service._timer.isActive()


def test_switching_from_never_back_to_a_timeout_rearms(qtbot, service):
    service.set_auto_lock_minutes(0)
    assert not service._timer.isActive()
    service.set_auto_lock_minutes(5)
    assert service._timer.isActive()
    assert service._timer.interval() == 5 * 60 * 1000


def test_settings_combo_offers_never(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    combo = _combo(dialog)
    data = [combo.itemData(i) for i in range(combo.count())]
    assert 0 in data, "the auto-lock combo must offer a 'Never' choice"


# --------------------------------------------------------------------------- #
# INV-4 — the setting persists across a lock/unlock cycle and a real restart
# --------------------------------------------------------------------------- #
def test_INV4_persists_across_lock_unlock(service):
    service.set_auto_lock_minutes(15)
    service.lock()
    assert service.unlock(bytearray(_PW)) is True
    assert service.auto_lock_minutes() == 15


def test_INV4_persists_across_fresh_authservice(service, paths):
    service.set_auto_lock_minutes(30)
    service.lock()
    fresh = AuthService(*paths)  # a real restart: new service over the same files
    assert fresh.unlock(bytearray(_PW)) is True
    try:
        assert fresh.auto_lock_minutes() == 30
    finally:
        fresh.lock()


# --------------------------------------------------------------------------- #
# INV-5 — a fresh first_run vault has no row and reports the default
# --------------------------------------------------------------------------- #
def test_INV5_fresh_first_run_reports_default(service):
    row = service.vault.connection.execute(
        "SELECT value FROM settings WHERE key = 'auto_lock_minutes'"
    ).fetchone()
    assert row is None, "no auto_lock_minutes row until the user changes it"
    assert service.auto_lock_minutes() == 10


# --------------------------------------------------------------------------- #
# INV-7 (defence in depth) — set on a locked vault raises
# --------------------------------------------------------------------------- #
def test_INV7_set_on_locked_raises(service):
    service.lock()
    with pytest.raises(VaultLockedError):
        service.set_auto_lock_minutes(5)  # valid n, so the closed conn is reached


# --------------------------------------------------------------------------- #
# D6 — the default is itself an offered choice
# --------------------------------------------------------------------------- #
def test_D6_default_in_allowed():
    assert DEFAULT_AUTO_LOCK_MINUTES in ALLOWED_AUTO_LOCK_MINUTES


# --------------------------------------------------------------------------- #
# INV-6 — the Settings action is vault-dependent chrome
# --------------------------------------------------------------------------- #
def test_INV6_settings_action_vault_dependent(qtbot, service):
    window = _shell(qtbot, service)
    assert window._action_settings in window._menu_file.actions()
    assert window._action_settings.isEnabled(), "Settings enabled while unlocked"
    window._action_lock.trigger()
    # Asserted on the ACTION, not the menu (FIBR-0216): File is no longer disabled
    # wholesale, because Quit lives in it and a greyed-out menu cannot be opened at
    # all — which left the locked screen, the app's default startup surface, with no
    # menu route to exit. The vault-dependent items are disabled individually, which
    # is the property this invariant was always about.
    assert not window._action_settings.isEnabled(), "Settings disabled on lock"
    assert window._menu_file.isEnabled(), "but File itself stays openable, for Quit"
    assert window._action_quit.isEnabled(), "and Quit needs no vault"


# --------------------------------------------------------------------------- #
# INV-7 — an idle auto-lock tears down an open Settings dialog
# --------------------------------------------------------------------------- #
def test_INV7_autolock_tears_down_settings(qtbot, service):
    window = _shell(qtbot, service)
    window._action_settings.trigger()
    dialog = _settings_dialog(window)
    assert isinstance(dialog, SettingsDialog)
    service._on_idle_timeout()  # the real auto-lock path (invokes on_auto_lock=_lock)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    # The Settings dialog is destroyed on lock; the lock then re-opens an
    # UnlockDialog into _dialog, so the check is on the captured Settings ref.
    assert not shiboken6.isValid(dialog), "the Settings dialog was destroyed on lock"
    assert not isinstance(window._dialog, SettingsDialog)


# --------------------------------------------------------------------------- #
# INV-8 — the dialog reflects current values, offers only allowed choices
# --------------------------------------------------------------------------- #
def test_INV8_preselect_and_readonly_currency(qtbot, service):
    service.set_auto_lock_minutes(15)
    window = _shell(qtbot, service)
    window._action_settings.trigger()
    dialog = _settings_dialog(window)

    combo = _combo(dialog)
    assert combo.currentData() == 15
    assert [combo.itemData(i) for i in range(combo.count())] == list(
        ALLOWED_AUTO_LOCK_MINUTES
    )

    currency = dialog.findChild(QLabel, "settings_currency")
    assert currency is not None and "ZAR" in currency.text()
    # Currency stays a read-only QLabel; the only edit field in the dialog is the
    # FIBR-0083 editable timezone combo's internal search box (type-to-search).
    timezone = dialog.findChild(QComboBox, "settings_timezone")
    assert timezone is not None
    assert dialog.findChildren(QLineEdit) == [timezone.lineEdit()], (
        "currency is read-only, no edit field of its own"
    )


def test_INV8_out_of_set_preselects_default(qtbot, service):
    SettingsRepository(service.vault.connection).set("auto_lock_minutes", "7")
    window = _shell(qtbot, service)
    window._action_settings.trigger()
    assert _combo(_settings_dialog(window)).currentData() == 10


# --------------------------------------------------------------------------- #
# INV-9 — Save applies + closes via the service; Cancel changes nothing
# --------------------------------------------------------------------------- #
def test_INV9_save_persists_and_closes(qtbot, service):
    window = _shell(qtbot, service)
    window._action_settings.trigger()
    dialog = _settings_dialog(window)
    combo = _combo(dialog)
    combo.setCurrentIndex(combo.findData(30))
    with qtbot.waitSignal(dialog.saved):
        _click_save(dialog)
    assert service.auto_lock_minutes() == 30
    assert window._dialog is None, "the shell tears the dialog down on save"


def test_INV9_cancel_changes_nothing(qtbot, service):
    service.set_auto_lock_minutes(5)
    window = _shell(qtbot, service)
    window._action_settings.trigger()
    dialog = _settings_dialog(window)
    fired = []
    dialog.saved.connect(lambda: fired.append(1))
    combo = _combo(dialog)
    combo.setCurrentIndex(combo.findData(30))
    _click_cancel(dialog)  # drive the real Cancel button (its rejected->reject wiring)
    assert service.auto_lock_minutes() == 5, "cancel writes nothing"
    assert fired == [], "cancel does not emit saved"
    assert window._dialog is None, "cancel tears the dialog down"


def test_INV9_shell_passes_real_currency(qtbot, service):
    # The shell reads TransactionService.base_currency() and hands it to the dialog.
    assert TransactionService(service.vault).base_currency() == "ZAR"
    window = _shell(qtbot, service)
    window._action_settings.trigger()
    currency = _settings_dialog(window).findChild(QLabel, "settings_currency")
    assert currency is not None
    assert "ZAR" in currency.text()


def test_on_save_swallows_vault_locked_silently(qtbot, service, monkeypatch):
    """An auto-lock while Settings is open must not crash Save. (UI-dialogs H1)"""
    from finbreak.errors import VaultLockedError
    from finbreak.ui.settings import SettingsDialog

    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    saved = []
    dialog.saved.connect(lambda: saved.append(True))

    def locked(*a, **k):
        raise VaultLockedError("the vault is locked")

    monkeypatch.setattr(dialog._service, "save_settings", locked)
    dialog._on_save()  # must not raise
    assert saved == [], "saved is not emitted on a locked vault"


# --------------------------------------------------------------------------- #
# FIBR-0083 — datetime prefs round-trip (INV-5): timezone/date_format/time_format
# --------------------------------------------------------------------------- #
def test_datetime_prefs_default_to_system_when_absent(service):
    assert PreferencesService(service.vault).datetime_prefs() == DateTimePrefs(
        "system", "system", "system"
    )


def test_datetime_prefs_round_trip(service):
    prefs = DateTimePrefs("Africa/Johannesburg", "yyyy/MM/dd", "HH:mm")
    PreferencesService(service.vault).set_datetime_prefs(prefs)
    assert PreferencesService(service.vault).datetime_prefs() == prefs


def test_datetime_prefs_each_key_defaults_independently(service):
    # Only the timezone key present -> the other two still resolve to "system".
    SettingsRepository(service.vault.connection).set("timezone", "Europe/Paris")
    assert PreferencesService(service.vault).datetime_prefs() == DateTimePrefs(
        "Europe/Paris", "system", "system"
    )


def test_set_datetime_prefs_writes_the_three_named_keys(service):
    PreferencesService(service.vault).set_datetime_prefs(
        DateTimePrefs("UTC", "dd/MM/yyyy", "h:mm AP")
    )
    repo = SettingsRepository(service.vault.connection)
    assert repo.get("timezone") == "UTC"
    assert repo.get("date_format") == "dd/MM/yyyy"
    assert repo.get("time_format") == "h:mm AP"


def test_datetime_prefs_is_frozen(service):
    prefs = PreferencesService(service.vault).datetime_prefs()
    with pytest.raises(FrozenInstanceError):
        prefs.timezone = "UTC"  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# FIBR-0105 — amount display prefs round-trip (INV-2/5): sign style + colour
# --------------------------------------------------------------------------- #
def test_amount_prefs_default_when_absent(service):
    # Fresh / pre-FIBR-0105 vault -> friendly default: minus + colour ON.
    assert PreferencesService(service.vault).amount_prefs() == AmountPrefs(
        "minus", True
    )


def test_amount_prefs_round_trip(service):
    prefs = AmountPrefs("brackets", False)
    PreferencesService(service.vault).set_amount_prefs(prefs)
    assert PreferencesService(service.vault).amount_prefs() == prefs


def test_set_amount_prefs_writes_the_named_keys(service):
    PreferencesService(service.vault).set_amount_prefs(AmountPrefs("brackets", False))
    repo = SettingsRepository(service.vault.connection)
    assert repo.get("amount_negative_style") == "brackets"
    assert repo.get("amount_colour") == "false"  # bool -> "true"/"false" token


def test_amount_prefs_bad_negative_style_falls_back_to_minus(service):
    # INV-5: an unknown stored sign style resolves to the default, never crashes.
    SettingsRepository(service.vault.connection).set(
        "amount_negative_style", "octagons"
    )
    assert PreferencesService(service.vault).amount_prefs().negative_style == "minus"


def test_amount_prefs_bad_colour_falls_back_to_true(service):
    # INV-5: an unknown stored colour token resolves to ON (True), independently.
    SettingsRepository(service.vault.connection).set("amount_colour", "maybe")
    assert PreferencesService(service.vault).amount_prefs().colour is True


def test_amount_prefs_is_frozen(service):
    prefs = PreferencesService(service.vault).amount_prefs()
    with pytest.raises(FrozenInstanceError):
        prefs.colour = False  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# FIBR-0105 — the Settings amount sign combo + colour checkbox (qtbot)
# --------------------------------------------------------------------------- #
def _amount_controls(dialog):
    return (
        dialog.findChild(QComboBox, "settings_amount_negative"),
        dialog.findChild(QCheckBox, "settings_amount_colour"),
    )


def test_amount_controls_present_and_default(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    negative, colour = _amount_controls(dialog)
    assert negative is not None and colour is not None
    # Fresh vault -> the friendly default: minus preselected, colour ON.
    assert negative.currentData() == "minus"
    assert colour.isChecked()
    # Both styles are offered as data-carrying items.
    assert {negative.itemData(i) for i in range(negative.count())} == {
        "minus",
        "brackets",
    }


def test_amount_controls_preselect_current_prefs(qtbot, service):
    PreferencesService(service.vault).set_amount_prefs(AmountPrefs("brackets", False))
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    negative, colour = _amount_controls(dialog)
    assert negative.currentData() == "brackets"
    assert not colour.isChecked()


def test_FIBR0395_a_storage_error_on_save_is_shown_not_raised(
    qtbot, service, monkeypatch
):
    """A write that fails in SQLCipher (a full disk, an I/O error) escaped the
    Save slot, which caught only VaultLockedError. It must be told to the user,
    in translated words, with Settings left open to try again."""
    from PySide6.QtWidgets import QMessageBox
    from sqlcipher3.dbapi2 import OperationalError

    from finbreak.ui.settings import SettingsDialog

    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    saved: list[bool] = []
    dialog.saved.connect(lambda: saved.append(True))
    warned: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda _parent, _title, text, *a, **k: warned.append(text)),
    )

    def _io_error(**_settings):
        raise OperationalError("RAW disk I/O error")

    monkeypatch.setattr(dialog._service, "save_settings", _io_error)
    dialog._on_save()  # must not raise

    assert saved == [], "saved is not emitted when the write failed"
    assert len(warned) == 1 and "could not be saved" in warned[0]
    assert "RAW" not in warned[0]


def test_FIBR0505_a_save_short_of_memory_is_reported(qtbot, service, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    saved: list[bool] = []
    dialog.saved.connect(lambda: saved.append(True))
    told: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda _p, _t, text: told.append(text))
    )

    def exhausted(**_settings):
        raise MemoryError

    monkeypatch.setattr(service, "save_settings", exhausted)
    dialog._on_save()  # must not raise
    assert len(told) == 1 and "could not be saved" in told[0], told
    assert saved == [], "the shell closes Settings on this signal"


def test_FIBR0505_a_save_that_fails_part_way_changes_nothing(
    qtbot, service, monkeypatch
):
    """Save wrote four settings one after another, so a failure in the last
    kept the first three while the message said nothing was saved."""
    from PySide6.QtWidgets import QMessageBox

    service.set_auto_lock_minutes(5)
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    told: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda _p, _t, text: told.append(text))
    )
    before = (
        service.auto_lock_minutes(),
        PreferencesService(service.vault).clipboard_clear_seconds(),
        PreferencesService(service.vault).datetime_prefs(),
        PreferencesService(service.vault).amount_prefs(),
    )
    service.vault.connection.execute(
        "CREATE TEMP TRIGGER refuse BEFORE INSERT ON main.settings "
        "WHEN NEW.key = 'auto_category_library' "  # the last one written
        "BEGIN SELECT RAISE(ABORT, 'no room'); END"
    )
    _combo(dialog).setCurrentIndex(_combo(dialog).findData(30))
    dialog._clipboard_combo.setCurrentIndex(dialog._clipboard_combo.findData(60))
    dialog._time_format.setCurrentIndex(1)

    dialog._on_save()
    assert len(told) == 1 and "could not be saved" in told[0], told
    service.vault.connection.commit()  # as the next write anywhere would

    assert before == (
        service.auto_lock_minutes(),
        PreferencesService(service.vault).clipboard_clear_seconds(),
        PreferencesService(service.vault).datetime_prefs(),
        PreferencesService(service.vault).amount_prefs(),
    )
    assert service._timer.interval() == 5 * 60 * 1000, "the lock timer kept its time"


def test_amount_controls_persist_on_save(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    negative, colour = _amount_controls(dialog)
    negative.setCurrentIndex(negative.findData("brackets"))
    colour.setChecked(False)
    dialog._on_save()
    assert PreferencesService(service.vault).amount_prefs() == AmountPrefs(
        "brackets", False
    )


def test_shell_passes_stored_amount_prefs_to_home(qtbot, service):
    # Build-time read: the shell reads amount_prefs once post-unlock and hands it
    # to the Home tab (beside the FIBR-0083 datetime read).
    PreferencesService(service.vault).set_amount_prefs(AmountPrefs("brackets", False))
    window = _shell(qtbot, service)
    assert _home_amount_prefs(window) == AmountPrefs("brackets", False)


def test_shell_repushes_amount_prefs_to_home_on_save(qtbot, service):
    # Live push: changing the pref + Save updates the open Home tab without a
    # relaunch (mirrors the datetime live push).
    window = _shell(qtbot, service)
    assert _home_amount_prefs(window) == AmountPrefs("minus", True)  # default
    PreferencesService(service.vault).set_amount_prefs(AmountPrefs("brackets", False))
    window._on_settings_saved()
    assert _home_amount_prefs(window) == AmountPrefs("brackets", False)


# --------------------------------------------------------------------------- #
# FIBR-0083 — the Settings timezone/date/time combos (qtbot)
# --------------------------------------------------------------------------- #
def _dt_combos(dialog):
    return (
        dialog.findChild(QComboBox, "settings_timezone"),
        dialog.findChild(QComboBox, "settings_date_format"),
        dialog.findChild(QComboBox, "settings_time_format"),
    )


def test_datetime_combos_present_and_default_to_system(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    tz, date, time = _dt_combos(dialog)
    assert tz is not None and date is not None and time is not None
    # each combo's first item is the System sentinel, preselected on a fresh vault
    for combo in (tz, date, time):
        assert combo.itemData(0) == "system"
        assert combo.currentData() == "system"
    # only the timezone combo is editable (type-to-search over 643 ids)
    assert tz.isEditable()
    assert not date.isEditable() and not time.isEditable()


def test_datetime_combos_preselect_current_prefs(qtbot, service):
    PreferencesService(service.vault).set_datetime_prefs(
        DateTimePrefs("Africa/Johannesburg", "yyyy/MM/dd", "HH:mm")
    )
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    tz, date, time = _dt_combos(dialog)
    assert tz.currentData() == "Africa/Johannesburg"
    assert date.currentData() == "yyyy/MM/dd"
    assert time.currentData() == "HH:mm"


def test_datetime_combos_persist_selection_on_save(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    tz, date, time = _dt_combos(dialog)
    tz.setCurrentIndex(tz.findData("Africa/Johannesburg"))
    date.setCurrentIndex(date.findData("yyyy/MM/dd"))
    time.setCurrentIndex(time.findData("HH:mm"))
    dialog._on_save()
    assert PreferencesService(service.vault).datetime_prefs() == DateTimePrefs(
        "Africa/Johannesburg", "yyyy/MM/dd", "HH:mm"
    )


def test_datetime_freetyped_valid_zone_recovered_on_save(qtbot, service):
    # A real id typed into the editable combo without clicking the list (D4
    # "override to pin") leaves currentData() non-str -> recover via currentText().
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    tz, _date, _time = _dt_combos(dialog)
    tz.setCurrentIndex(-1)
    tz.setEditText("Europe/Paris")
    dialog._on_save()
    assert PreferencesService(service.vault).datetime_prefs().timezone == "Europe/Paris"


def test_datetime_freetyped_garbage_zone_is_refused(qtbot, service, monkeypatch):
    """With no item selected (index -1), typed text naming no zone used to save
    as "system"; FIBR-0083 INV-10 refuses the Save instead (FIBR-0435)."""
    import finbreak.ui.settings as settings_module

    monkeypatch.setattr(settings_module.QMessageBox, "warning", lambda *a: None)
    PreferencesService(service.vault).set_datetime_prefs(
        DateTimePrefs("Africa/Johannesburg", "system", "system")
    )
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    tz, _date, _time = _dt_combos(dialog)
    tz.setCurrentIndex(-1)
    tz.setEditText("Not A Zone")
    dialog._on_save()
    assert (
        PreferencesService(service.vault).datetime_prefs().timezone
        == "Africa/Johannesburg"
    )


# --------------------------------------------------------------------------- #
# FIBR-0012 INV-2 — report_prefs round-trip + defensive fallback
# --------------------------------------------------------------------------- #
def test_report_prefs_default_previous_month_when_absent(service):
    from finbreak.services.reporting import MODE_PREVIOUS_MONTH, ReportPrefs

    assert PreferencesService(service.vault).report_prefs() == ReportPrefs(
        MODE_PREVIOUS_MONTH
    )


def test_report_prefs_round_trip_specific_year(service):
    from finbreak.services.reporting import MODE_SPECIFIC_YEAR, ReportPrefs

    PreferencesService(service.vault).set_report_prefs(
        ReportPrefs(MODE_SPECIFIC_YEAR, year=2025)
    )
    assert PreferencesService(service.vault).report_prefs() == ReportPrefs(
        MODE_SPECIFIC_YEAR, year=2025, month=None
    )


def test_report_prefs_round_trip_specific_month(service):
    from finbreak.services.reporting import MODE_SPECIFIC_MONTH, ReportPrefs

    PreferencesService(service.vault).set_report_prefs(
        ReportPrefs(MODE_SPECIFIC_MONTH, year=2024, month=2)
    )
    assert PreferencesService(service.vault).report_prefs() == ReportPrefs(
        MODE_SPECIFIC_MONTH, year=2024, month=2
    )


def test_report_prefs_persists_across_fresh_authservice(service, paths):
    from finbreak.services.auth import AuthService
    from finbreak.services.reporting import MODE_YEAR_TO_DATE, ReportPrefs

    PreferencesService(service.vault).set_report_prefs(ReportPrefs(MODE_YEAR_TO_DATE))
    service.lock()
    fresh = AuthService(*paths)  # a real restart over the same vault files
    assert fresh.unlock(bytearray(_PW)) is True
    try:
        assert PreferencesService(fresh.vault).report_prefs() == ReportPrefs(
            MODE_YEAR_TO_DATE
        )
    finally:
        fresh.lock()


def test_report_prefs_garbage_mode_falls_back_to_previous_month(service):
    from finbreak.services.reporting import MODE_PREVIOUS_MONTH, ReportPrefs

    SettingsRepository(service.vault.connection).set("report_period_mode", "nonsense")
    assert PreferencesService(service.vault).report_prefs() == ReportPrefs(
        MODE_PREVIOUS_MONTH
    )


def test_report_prefs_specific_month_missing_field_downgrades(service):
    """A persisted specific-month with no month (corrupt) downgrades to
    previous-month, so resolve_period never sees a specific mode with a None field."""
    from finbreak.services.reporting import MODE_PREVIOUS_MONTH, ReportPrefs

    repo = SettingsRepository(service.vault.connection)
    repo.set("report_period_mode", "specific_month")
    repo.set("report_period_year", "2025")
    repo.set("report_period_month", "")  # missing required field
    assert PreferencesService(service.vault).report_prefs() == ReportPrefs(
        MODE_PREVIOUS_MONTH
    )


def test_report_prefs_out_of_range_month_downgrades(service):
    from finbreak.services.reporting import MODE_PREVIOUS_MONTH, ReportPrefs

    repo = SettingsRepository(service.vault.connection)
    repo.set("report_period_mode", "specific_month")
    repo.set("report_period_year", "2025")
    repo.set("report_period_month", "13")  # out of 1..12 -> None -> downgrade
    assert PreferencesService(service.vault).report_prefs() == ReportPrefs(
        MODE_PREVIOUS_MONTH
    )


def test_set_report_prefs_writes_empty_year_month_for_relative_mode(service):
    from finbreak.services.reporting import MODE_CURRENT_MONTH, ReportPrefs

    PreferencesService(service.vault).set_report_prefs(ReportPrefs(MODE_CURRENT_MONTH))
    repo = SettingsRepository(service.vault.connection)
    assert repo.get("report_period_mode") == "current_month"
    assert repo.get("report_period_year") == ""
    assert repo.get("report_period_month") == ""


def test_set_report_prefs_on_locked_raises(service):
    from finbreak.services.reporting import MODE_CURRENT_MONTH, ReportPrefs

    service.lock()
    with pytest.raises(VaultLockedError):
        PreferencesService(service.vault).set_report_prefs(
            ReportPrefs(MODE_CURRENT_MONTH)
        )


def test_report_prefs_out_of_range_year_downgrades(service):
    """A stored year outside 1..9999 parses as an int but would make date(...) raise;
    it must downgrade to previous-month, not crash the dashboard (INV-2)."""
    from finbreak.services.reporting import MODE_PREVIOUS_MONTH, ReportPrefs

    repo = SettingsRepository(service.vault.connection)
    for bad_year in ("0", "-5", "10000"):
        repo.set("report_period_mode", "specific_year")
        repo.set("report_period_year", bad_year)
        repo.set("report_period_month", "")
        assert PreferencesService(service.vault).report_prefs() == ReportPrefs(
            MODE_PREVIOUS_MONTH
        ), bad_year


def test_INV10_settings_refuses_a_typed_zone_that_names_no_zone(
    qtbot, service, monkeypatch
):
    """FIBR-0435 — typed time-zone text naming no zone was saved as "system"
    without a word, moving every timestamp and possibly "today". Save now
    refuses with a message naming the field, writes nothing — not even the
    auto-lock choice that comes first — and keeps the dialog open (FIBR-0083
    INV-10)."""
    import finbreak.ui.settings as settings_module

    before = (
        service.auto_lock_minutes(),
        PreferencesService(service.vault).datetime_prefs(),
    )
    dialog = SettingsDialog(service, "ZAR")
    qtbot.addWidget(dialog)
    auto_lock = _combo(dialog)
    auto_lock.setCurrentIndex((auto_lock.currentIndex() + 1) % auto_lock.count())
    tz = dialog.findChild(QComboBox, "settings_timezone")
    assert tz is not None
    tz.setCurrentText("Not/AZone")
    shown: list[str] = []
    monkeypatch.setattr(
        settings_module.QMessageBox,
        "warning",
        lambda _parent, _title, text: shown.append(text),
    )
    saved: list[bool] = []
    dialog.saved.connect(lambda: saved.append(True))

    dialog._on_save()

    assert len(shown) == 1 and "time zone" in shown[0].lower(), shown
    assert saved == [], "a refused Save must not report success"
    assert (
        service.auto_lock_minutes(),
        PreferencesService(service.vault).datetime_prefs(),
    ) == before
