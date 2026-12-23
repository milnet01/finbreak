"""SettingsDialog — app preferences (FIBR-0055).

A modal ``QDialog`` opened by the **File → Settings…** action. Its priority
control is the **auto-lock timeout**: a combo of the offered choices
(``ALLOWED_AUTO_LOCK_MINUTES``), preselected to the current value. On **Save** it
calls ``AuthService.save_settings`` (which persists every value in the vault
``settings`` table at once and re-arms the running idle timer) and emits ``saved`` — the
shell owns the close, mirroring ``ManualEntryDialog``. The base currency is shown
**read-only** (its value is passed in by the shell; the dialog holds no vault
reference). Shown non-blocking (``setModal(True)`` + ``show()``) and tracked by the
shell so an idle auto-lock closes it before the vault shuts (INV-7).
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QLocale, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from sqlcipher3.dbapi2 import DatabaseError

from finbreak import paths
from finbreak.datetime_format import system_timezone_id
from finbreak.errors import FinbreakError, VaultLockedError
from finbreak.log_file import log_file_path
from finbreak.models import NegativeStyle
from finbreak.services.auth import ALLOWED_AUTO_LOCK_MINUTES, AuthService
from finbreak.services.preferences import (
    ALLOWED_CLIPBOARD_CLEAR_SECONDS,
    AmountPrefs,
    PreferencesService,
)
from finbreak.ui import language, theme
from finbreak.ui._datetime_prefs import (
    populate_datetime_combos,
    read_datetime_prefs,
    system_date_sample_label,
    system_time_sample_label,
    timezone_field_names_a_zone,
)
from finbreak.ui._widgets import select_combo_data

log = logging.getLogger(__name__)


class SettingsDialog(QDialog):
    saved = Signal()
    # "Export backup…" was clicked; the shell owns the password dialog + the
    # synchronous export (FIBR-0014 D3 — export lives only in Settings, INV-8).
    export_backup_requested = Signal()
    # "Verify backup…" was clicked; the shell owns the verify dialog + the
    # synchronous, read-only verify (FIBR-0033 D5 — post-login, next to Export).
    verify_backup_requested = Signal()
    # "Set password hint…" was clicked; the shell owns the SetHintDialog + the
    # verify → validate → write work (FIBR-0029 § 3.2 — mirrors Export backup, so
    # Settings holds no AuthService-hint reference).
    set_hint_requested = Signal()
    # "Set up / Replace recovery code…" and "Remove recovery code" were clicked
    # (FIBR-0019 § 4.7). Like the hint, Settings only signals intent: the shell
    # owns the master-password gate and the re-wrap, so Settings holds no key
    # material and no AuthService-recovery reference.
    recovery_key_change_requested = Signal()
    recovery_key_remove_requested = Signal()

    def __init__(
        self,
        service: AuthService,
        base_currency: str,
        parent: QWidget | None = None,
        *,
        update_enabled: bool = False,
        update_supported: bool = False,
        library_enabled: bool = True,
        theme_controller: theme.ThemeController | None = None,
        language_controller: language.LanguageController | None = None,
    ):
        super().__init__(parent)
        self._service = service
        self._preferences = PreferencesService(service.vault)
        self._theme_controller = theme_controller
        self.setWindowTitle(self.tr("Settings"))

        self._build_timeout_combos()
        self._build_datetime_combos()
        self._build_amount_controls()

        # Read-only display of the vault's base currency (a plain QLabel).
        self._currency = QLabel(base_currency)
        self._currency.setObjectName("settings_currency")

        self._build_checkboxes(update_enabled, update_supported, library_enabled)
        self._theme_combo = (
            None if theme_controller is None else self._build_theme_combo()
        )
        self._language_combo = (
            None if language_controller is None else self._build_language_combo()
        )

        form = self._build_form()
        buttons = self._build_buttons()
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _build_timeout_combos(self) -> None:
        # Per-value tr() literals — never self.tr(variable), which lupdate cannot
        # extract (FIBR-0051 D8/INV-10). Keyed by minutes; each ALLOWED value has one.
        labels = {
            1: self.tr("1 minute"),
            5: self.tr("5 minutes"),
            10: self.tr("10 minutes"),
            15: self.tr("15 minutes"),
            30: self.tr("30 minutes"),
            0: self.tr("Never"),  # FIBR-0135 — idle auto-lock off (manual lock holds)
        }
        self._combo = QComboBox()
        self._combo.setObjectName("settings_auto_lock")
        for minutes in ALLOWED_AUTO_LOCK_MINUTES:
            self._combo.addItem(labels[minutes], minutes)  # userData is the int
        # auto_lock_minutes() always returns a member of ALLOWED (INV-1 normalises
        # absent/garbage/out-of-set to DEFAULT, which D6 pins in ALLOWED), so findData
        # resolves. A miss would leave index 0 selected (the most-aggressive lock),
        # never a weaker one.
        select_combo_data(self._combo, self._service.auto_lock_minutes())

        # The FIBR-0032 clipboard auto-clear timeout. Per-value tr() literals — never
        # self.tr(variable), which lupdate cannot extract (mirrors the auto-lock combo).
        clipboard_labels = {
            10: self.tr("10 seconds"),
            30: self.tr("30 seconds"),
            60: self.tr("1 minute"),
            0: self.tr("Never"),
        }
        self._clipboard_combo = QComboBox()
        self._clipboard_combo.setObjectName("settings_clipboard_clear")
        for seconds in ALLOWED_CLIPBOARD_CLEAR_SECONDS:
            self._clipboard_combo.addItem(clipboard_labels[seconds], seconds)
        select_combo_data(
            self._clipboard_combo, self._preferences.clipboard_clear_seconds()
        )

    def _build_datetime_combos(self) -> None:
        # The FIBR-0083 timezone / date / time controls. The System-default label
        # is the only tr()-wrapped text (the detected value interpolated via a
        # placeholder, never self.tr(variable) — INV-7); every other item is data.
        self._timezone = QComboBox()
        self._timezone.setObjectName("settings_timezone")
        self._date_format = QComboBox()
        self._date_format.setObjectName("settings_date_format")
        self._time_format = QComboBox()
        self._time_format.setObjectName("settings_time_format")
        populate_datetime_combos(
            self._timezone,
            self._date_format,
            self._time_format,
            system_tz_label=self.tr("System default ({detected})").format(
                detected=system_timezone_id()
            ),
            system_date_label=self.tr("System default ({detected})").format(
                detected=system_date_sample_label()
            ),
            system_time_label=self.tr("System default ({detected})").format(
                detected=system_time_sample_label()
            ),
            current=self._preferences.datetime_prefs(),
        )

    def _build_amount_controls(self) -> None:
        # The FIBR-0105 amount-display controls: a 2-item combo for the negative
        # sign style (userData = the stored token, preselected to the current pref)
        # and a colour checkbox. The combo labels use the ASCII hyphen-minus, the
        # same glyph the formatter emits, so the advert matches the cell (D4).
        amount = self._preferences.amount_prefs()
        self._amount_negative = QComboBox()
        self._amount_negative.setObjectName("settings_amount_negative")
        self._amount_negative.addItem(self.tr("Minus (-)"), NegativeStyle.MINUS)
        self._amount_negative.addItem(self.tr("Brackets ( )"), NegativeStyle.BRACKETS)
        select_combo_data(self._amount_negative, amount.negative_style)
        self._amount_colour = QCheckBox(self.tr("Colour amounts red/green"))
        self._amount_colour.setObjectName("settings_amount_colour")
        self._amount_colour.setChecked(amount.colour)

    def _build_checkboxes(
        self, update_enabled: bool, update_supported: bool, library_enabled: bool
    ) -> None:
        # The opt-in update check (FIBR-0054 D5). Disabled + explained off an
        # AppImage, where self-update can't run (INV-7). The dialog holds NO
        # UpdateService reference — it only reports the checkbox state on Save.
        self._update_checkbox = QCheckBox(self.tr("Check for updates on startup"))
        self._update_checkbox.setObjectName("settings_check_updates")
        self._update_checkbox.setChecked(update_enabled)
        if not update_supported:
            self._update_checkbox.setEnabled(False)
            self._update_checkbox.setToolTip(
                self.tr(
                    "Automatic updates are available only in the packaged "
                    "app (the Linux AppImage or the Windows build)."
                )
            )

        # The FIBR-0139 built-in category-library toggle (D6), saved
        # with the rest by ``_on_save``. The shell reads the stored value.
        self._library_checkbox = QCheckBox(
            self.tr("Guess categories for new transactions")
        )
        self._library_checkbox.setObjectName("settings_category_library")
        self._library_checkbox.setChecked(library_enabled)

    def _build_theme_combo(self) -> QComboBox:
        # The FIBR-0127 theme picker — an immediate-apply control (not Save/Cancel
        # data, D4): "Follow system" then the six themes grouped Light-then-Dark by
        # is_dark (INV-9), preselected to the current pref. Present only when the
        # shell handed us a controller (D10). The theme names are data (INV-13).
        combo = QComboBox()
        combo.setObjectName("settings_theme")
        combo.addItem(self.tr("Follow system"), "system")
        lights = [t for t in theme.THEMES.items() if not t[1].tokens.is_dark]
        darks = [t for t in theme.THEMES.items() if t[1].tokens.is_dark]
        for theme_id, theme_def in (*lights, *darks):
            combo.addItem(theme_def.name, theme_id)
        select_combo_data(combo, theme.load_theme_pref())
        # Connect AFTER populate + preselect: the index moves above would else
        # fire set_theme and clobber the pinned pref just by opening (INV-8).
        combo.currentIndexChanged.connect(self._on_theme_changed)
        return combo

    def _build_language_combo(self) -> QComboBox:
        # The FIBR-0129 language picker. Unlike the theme it applies on Save, and
        # only when the choice changed: a switch rebuilds the main window, which
        # costs the user their place in it (FIBR-0017 INV-8). Each language is
        # listed under its own name, which is data, not tr()-wrapped; only the
        # "(machine-translated)" label on an unreviewed catalog is translated.
        combo = QComboBox()
        combo.setObjectName("settings_language")
        detected = language.resolve_language(language.LANGUAGE_SYSTEM, QLocale.system())
        combo.addItem(
            self.tr("System default ({detected})").format(
                detected=language.language_name(detected)
            ),
            language.LANGUAGE_SYSTEM,
        )
        for lang in language.available_languages():
            name = language.language_name(lang)
            if lang != language.SOURCE_LANGUAGE and lang not in language.REVIEWED:
                name = self.tr("{language} (machine-translated)").format(language=name)
            combo.addItem(name, lang)
        select_combo_data(combo, language.load_language_pref())
        return combo

    def _build_form(self) -> QFormLayout:
        form = QFormLayout()
        if self._theme_combo is not None:
            form.addRow(self.tr("Theme"), self._theme_combo)
        if self._language_combo is not None:
            form.addRow(self.tr("Language"), self._language_combo)
        form.addRow(self.tr("Auto-lock after"), self._combo)
        form.addRow(self.tr("Clear copied values after"), self._clipboard_combo)
        form.addRow(self.tr("Time zone"), self._timezone)
        form.addRow(self.tr("Date format"), self._date_format)
        form.addRow(self.tr("Time format"), self._time_format)
        form.addRow(self.tr("Negative amounts"), self._amount_negative)
        form.addRow("", self._amount_colour)
        form.addRow(self.tr("Base currency"), self._currency)
        form.addRow("", self._update_checkbox)
        form.addRow("", self._library_checkbox)
        self._add_support_rows(form)
        self._add_recovery_rows(form)
        return form

    def _add_support_rows(self, form: QFormLayout) -> None:
        """Backup export and check, the log file, and the password hint."""
        # Encrypted backup export (FIBR-0014 D3). The button only signals intent;
        # the shell collects the backup password and runs the export, so Settings
        # keeps no BackupService reference.
        self._export_backup = QPushButton(self.tr("Export backup…"))
        self._export_backup.setObjectName("settings_export_backup")
        self._export_backup.clicked.connect(self.export_backup_requested)
        form.addRow(self.tr("Encrypted backup"), self._export_backup)

        # design.md § Observability: the log path is shown so a user can find it
        # for support (FIBR-0410). Selectable, so it can be copied.
        self._log_path = QLabel()
        self._log_path.setTextFormat(Qt.TextFormat.PlainText)
        self._log_path.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self._log_path.setWordWrap(True)
        try:
            self._log_path.setText(str(log_file_path(paths.data_dir())))
        except FinbreakError:
            self._log_path.setText(self.tr("No data folder could be found."))
        form.addRow(self.tr("Log file"), self._log_path)

        # Proactive, read-only "does my backup open?" check (FIBR-0033 D5). Like
        # Export the button only signals intent; the shell owns the verify dialog +
        # the synchronous verify, so Settings keeps no BackupService reference.
        self._verify_backup = QPushButton(self.tr("Verify backup…"))
        self._verify_backup.setObjectName("settings_verify_backup")
        self._verify_backup.clicked.connect(self.verify_backup_requested)
        form.addRow("", self._verify_backup)

        # Optional plaintext password hint (FIBR-0029 § 3.2). Like Export the button
        # only signals intent; the shell opens the SetHintDialog behind a
        # current-password confirm, so Settings keeps no AuthService-hint reference.
        self._set_hint = QPushButton(self.tr("Set password hint…"))
        self._set_hint.setObjectName("settings_set_hint")
        self._set_hint.clicked.connect(self.set_hint_requested)
        form.addRow(self.tr("Password hint"), self._set_hint)

    def _add_recovery_rows(self, form: QFormLayout) -> None:
        # The recovery key (FIBR-0019 § 4.7). All three actions are re-wraps of
        # 32 bytes — the database is never touched — so this row is cheap
        # whatever the vault's size. Remove is offered only where there is one to
        # remove, so the control set states the vault's actual condition.
        has_key = self._service.has_recovery_key()
        self._recovery_status = QLabel(
            self.tr("A recovery code is set.")
            if has_key
            else self.tr("No recovery code is set for this vault.")
        )
        self._recovery_status.setObjectName("settings_recovery_status")
        self._recovery_status.setWordWrap(True)
        self._change_recovery = QPushButton(
            self.tr("Replace recovery code…")
            if has_key
            else self.tr("Set up a recovery code…")
        )
        self._change_recovery.setObjectName("settings_change_recovery")
        self._change_recovery.clicked.connect(self.recovery_key_change_requested)
        self._remove_recovery = QPushButton(self.tr("Remove recovery code"))
        self._remove_recovery.setObjectName("settings_remove_recovery")
        self._remove_recovery.setVisible(has_key)
        self._remove_recovery.clicked.connect(self.recovery_key_remove_requested)
        form.addRow(self.tr("Recovery code"), self._recovery_status)
        form.addRow("", self._change_recovery)
        form.addRow("", self._remove_recovery)

    def _build_buttons(self) -> QDialogButtonBox:
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(self.tr("Save"))
        # Ok drives _on_save (which emits saved; the shell owns the close), NOT
        # accept() — mirrors the ManualEntryDialog pattern.
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        return buttons

    def update_enabled(self) -> bool:
        """The checkbox state — read by the shell on Save to persist the opt-in
        flag via ``UpdateService.set_enabled`` (D5). The dialog itself writes
        nothing networked."""
        return self._update_checkbox.isChecked()

    def language(self) -> str | None:
        """The chosen language token, read by the shell on Save; ``None`` when
        the dialog shows no picker."""
        if self._language_combo is None:
            return None
        return str(self._language_combo.currentData())

    @Slot(int)
    def _on_theme_changed(self, _index: int) -> None:
        # Immediate apply + persist via the controller (D4), independent of
        # Save/Cancel. currentData() is the selected theme id (or "system").
        if self._theme_controller is None or self._theme_combo is None:
            return
        self._theme_controller.set_theme(self._theme_combo.currentData())

    @Slot()
    def _on_save(self) -> None:
        # Before any write, so a refusal saves nothing (INV-10, FIBR-0435).
        if not timezone_field_names_a_zone(self._timezone):
            QMessageBox.warning(
                self,
                self.tr("Settings"),
                self.tr(
                    "That time zone isn't one finbreak recognises. "
                    "Choose one from the time zone list."
                ),
            )
            self._timezone.setFocus()
            return
        try:
            self._service.save_settings(
                auto_lock_minutes=self._combo.currentData(),
                clipboard_clear_seconds=self._clipboard_combo.currentData(),
                datetime_prefs=read_datetime_prefs(
                    self._timezone, self._date_format, self._time_format
                ),
                amount_prefs=AmountPrefs(
                    self._amount_negative.currentData(),
                    self._amount_colour.isChecked(),
                ),
                library_enabled=self._library_checkbox.isChecked(),
            )
        except VaultLockedError:
            # An idle auto-lock can fire while this non-modal dialog is open; a
            # settings write then reads a locked vault. Return silently (the shell
            # tears the dialog down), matching every other handler instead of
            # crashing the slot. (indie-review UI-dialogs H1; FIBR-0083 D3)
            return
        except (DatabaseError, MemoryError):
            # A write SQLCipher refused — a full disk, an I/O error, no memory.
            # Nothing was saved: save_settings is one transaction. Say so in
            # translated words and stay open to retry; the raw text is English, so
            # it goes to the log (FIBR-0395).
            log.warning("saving settings failed", exc_info=True)
            QMessageBox.warning(
                self,
                self.tr("Settings"),
                self.tr("Your settings could not be saved. Please try again."),
            )
            return
        self.saved.emit()
