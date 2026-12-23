"""FIBR-0318 — the advisory master-password strength nudge.

`docs/security-model.md` T2 says strength is surfaced at first-run, advisory and
not an enforced INV. Nothing implemented it: `validate_first_run`'s only
password rule was non-empty, so a one-character master password was accepted on
the vault's primary credential while the threat model credited the app with a
control it did not have.

These legs pin the two properties that matter: it never blocks, and length is
what it rewards.
"""

import pytest

from finbreak.services.password_strength import Strength, assess

pytestmark = pytest.mark.features


def test_length_drives_the_band():
    assert assess("short").strength is Strength.WEAK
    assert assess("mediumlength1").strength is Strength.FAIR
    assert assess("correct horse battery staple").strength is Strength.STRONG


def test_a_single_repeated_character_is_never_promoted_by_length():
    """ "aaaa...aaa" is long and worthless -- a handful of guesses whatever its
    length -- so the length bands must not carry it."""
    long_but_trivial = "a" * 40
    assert len(long_but_trivial) > len("correct horse battery staple")
    assert assess(long_but_trivial).strength is Strength.WEAK
    assert "repeated" in str(assess(long_but_trivial).advice)


def test_a_strong_password_gets_no_nagging_advice():
    """A permanent nag reads as an unmet requirement, on a control that is
    explicitly advisory."""
    assert assess("correct horse battery staple").advice is None


def test_empty_is_weak_with_no_advice():
    """The dialog's own "enter a password" handling owns that case; two
    complaints for one mistake is worse than one."""
    result = assess("")
    assert result.strength is Strength.WEAK
    assert result.advice is None


def test_it_is_advisory_only_and_never_blocks(paths):
    """The whole point of T2's "advisory, not an enforced INV": validate_first_run
    is unchanged, so a weak password is still accepted. An enforced minimum
    would also lock out anyone whose vault predates the rule."""
    from finbreak.services.auth import AuthService

    service = AuthService(*paths)
    # A password assess() calls WEAK. Raises nothing -- non-empty and matching
    # is still the whole rule, which is what "advisory" means.
    assert assess("x").strength is Strength.WEAK
    service.validate_first_run(bytearray(b"x"), bytearray(b"x"), "ZAR")


@pytest.mark.parametrize("password", ["aaaa", "short", "twelve chars"])
@pytest.mark.parametrize("language", ["ar", "es", "fr", "hi", "zh_CN"])
def test_FIBR0505_the_advice_is_translated(qtbot, qapp, language, password):
    from importlib.resources import files

    from PySide6.QtCore import QTranslator
    from PySide6.QtWidgets import QLineEdit

    from finbreak.ui._widgets import PasswordStrengthLabel

    advice = assess(password).advice
    assert advice, "precondition: this password gets advice"
    translator = QTranslator()
    catalog = files("finbreak") / "data" / "i18n" / f"finbreak_{language}.qm"
    assert translator.load(str(catalog))
    translated = translator.translate("Refusal", str(advice))
    assert translated

    field = QLineEdit()
    label = PasswordStrengthLabel(field, "advice")
    qtbot.addWidget(field)
    qtbot.addWidget(label)
    qapp.installTranslator(translator)
    try:
        field.setText(password)
        assert label.text() == translated
    finally:
        qapp.removeTranslator(translator)


# --------------------------------------------------------------------------- #
# INV-5 — every dialog that chooses a master password shows it (FIBR-0505)
# --------------------------------------------------------------------------- #
def _first_run(service):
    from finbreak.ui.first_run import FirstRunDialog

    dialog = FirstRunDialog(service)
    return dialog, dialog._password, "first_run_password_strength"


def _recovery_reset(service):
    from finbreak.ui.recovery_key import NewMasterPasswordDialog

    dialog = NewMasterPasswordDialog(service)
    return dialog, dialog._password, "new_master_password_strength"


def _restore(_service):
    from finbreak.ui.backup_restore import BackupRestoreDialog

    dialog = BackupRestoreDialog()
    return dialog, dialog._new_master, "backup_restore_new_master_strength"


@pytest.mark.parametrize("build", [_first_run, _recovery_reset, _restore])
def test_INV5_advice_follows_the_typed_password(qtbot, paths, build):
    from PySide6.QtWidgets import QLabel

    from finbreak.services.auth import AuthService

    dialog, field, name = build(AuthService(*paths))
    qtbot.addWidget(dialog)
    label = dialog.findChild(QLabel, name)
    assert label is not None, name
    assert label.text() == ""

    qtbot.keyClicks(field, "short")
    assert label.text() == str(assess("short").advice)
    assert label.property("strength") == "weak"

    field.setText("correct horse battery staple")
    assert label.text() == ""
