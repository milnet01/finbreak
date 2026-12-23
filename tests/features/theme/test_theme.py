"""FIBR-0127 — app-wide theme system (six finance themes + follow-system).

Enforces tests/features/theme/spec.md. Pure legs (registry / palette / stylesheet /
pref / resolution / presentation-only) run headless against ``ui/theme.py``; the
GUI legs (INV-1/6/8/9/10/11) drive ``run()`` / the shell / ``SettingsDialog`` via
``qtbot``. Every theme test runs under ``theme_isolation`` so an applied palette
can't leak into a sibling suite (D12). No network, no real data.
"""

import dataclasses
import re
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from PySide6.QtCharts import QBarSeries, QLineSeries
from PySide6.QtCore import QSettings, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QTableView,
    QWidget,
)

from conftest import _PW
from finbreak import paths
from finbreak.datetime_format import today as app_today
from finbreak.models import RecurringSummary
from finbreak.services.accounts import AccountService
from finbreak.services.auth import AuthService
from finbreak.services.reporting import MODE_CURRENT_MONTH
from finbreak.services.transactions import TransactionService
from finbreak.ui import theme
from finbreak.ui._amount import AMOUNT_ON_DARK, AMOUNT_ON_LIGHT, amount_colours
from finbreak.ui.main_window import MainWindow
from finbreak.ui.settings import SettingsDialog
from finbreak.vault import Vault

pytestmark = pytest.mark.features

_LIGHT = ("ledger", "parchment", "mint")
_DARK = ("midnight", "graphite", "emerald")
_ALL_IDS = {"system", *_LIGHT, *_DARK}


# --------------------------------------------------------------------------- #
# Fixtures + helpers
# --------------------------------------------------------------------------- #
def _app() -> QApplication:
    """The shared Qt application, failing if there is none."""
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    return app


@pytest.fixture
def theme_isolation():
    """Snapshot & restore the shared qapp's palette / style / stylesheet (D12), so
    an applied theme can't leak into a sibling test. Restore the style by NAME
    (``style()`` is a borrowed pointer ``setStyle`` deletes) — style first (a
    ``setStyle`` re-polish can reset the palette), then palette, then stylesheet.

    A ``ThemeController`` the test built is retired too. Each is parented to the
    shared app and listens for OS scheme changes, so one left in "system" mode
    re-themes whatever test is running when the scheme next flips."""
    app = _app()
    style_name = app.style().objectName()
    palette = QPalette(app.palette())
    stylesheet = app.styleSheet()
    controllers = set(app.findChildren(theme.ThemeController))
    yield
    for controller in set(app.findChildren(theme.ThemeController)) - controllers:
        app.styleHints().colorSchemeChanged.disconnect(
            controller._on_color_scheme_changed
        )
        controller.setParent(None)
        controller.deleteLater()
    if style_name:
        app.setStyle(style_name)
    app.setPalette(palette)
    app.setStyleSheet(stylesheet)


@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")  # first-run migrates straight to latest
    yield svc
    svc.lock()


def _window_lightness(app: QApplication) -> float:
    return app.palette().color(QPalette.ColorRole.Window).lightnessF()


_SYNTH_BASE = theme.ThemeTokens(
    window=QColor("#202020"),
    base=QColor("#181818"),
    alt_base=QColor("#242424"),
    text=QColor("#e0e0e0"),
    muted_text=QColor("#808080"),
    accent=QColor("#3366cc"),
    accent_soft=QColor("#5588ee"),
    attention=QColor("#e0654f"),
    border=QColor("#333333"),
    is_dark=True,
)


def _synthetic_tokens(**overrides) -> theme.ThemeTokens:
    return dataclasses.replace(_SYNTH_BASE, **overrides)


class _Sentinel(Exception):
    """Raised by the INV-1 recorder so run() never reaches show()/exec()."""


# --------------------------------------------------------------------------- #
# INV-1 — the theme is applied before MainWindow (the locked first window is themed)
# --------------------------------------------------------------------------- #
def test_INV1_theme_applied_before_window(
    qtbot, monkeypatch, theme_isolation, app_run_isolation
):
    from finbreak import app as app_mod

    theme.save_theme_pref("midnight")  # pinned -> a deterministic expected palette
    recorded: dict[str, object] = {}

    class _Recorder:
        def __init__(self, *a, **k):
            app = _app()
            recorded["palette"] = QPalette(app.palette())
            recorded["stylesheet"] = app.styleSheet()
            raise _Sentinel

    monkeypatch.setattr(app_mod, "MainWindow", _Recorder)
    stub_service = MagicMock()
    monkeypatch.setattr(app_mod, "AuthService", lambda *a, **k: stub_service)
    # `run()` probes the FIBR-0189 single-instance guard before it builds the
    # window, and the socket name carries the uid — so a real finbreak open on
    # the developer's desktop makes `run()` return 0 and this test fail with
    # "DID NOT RAISE". Stub the probe like MainWindow and AuthService above:
    # this leg's subject is theme-before-window, and the guard has its own suite
    # (tests/features/single_instance/). FIBR-0207.
    monkeypatch.setattr(
        app_mod.single_instance, "another_instance_is_running", lambda _name: False
    )

    with pytest.raises(_Sentinel):
        app_mod.run([])
    # run() connected the stub to aboutToQuit before the window raised.
    _app().aboutToQuit.disconnect(stub_service.on_about_to_quit)

    expected = theme.build_palette(theme.THEMES["midnight"].tokens)
    got = recorded["palette"]
    assert isinstance(got, QPalette)
    assert got.color(QPalette.ColorRole.Window) == expected.color(
        QPalette.ColorRole.Window
    )
    assert got.color(QPalette.ColorRole.Highlight) == expected.color(
        QPalette.ColorRole.Highlight
    )
    assert recorded["stylesheet"] != "", "the window is built after the theme applies"


# --------------------------------------------------------------------------- #
# INV-2 — the pref lives in the non-vault INI, read with a guarded fallback
# --------------------------------------------------------------------------- #
def test_INV2_absent_returns_system():
    assert theme.load_theme_pref() == "system"


def test_INV2_known_id_round_trips():
    theme.save_theme_pref("emerald")
    assert theme.load_theme_pref() == "emerald"


def test_INV2_unknown_value_returns_system():
    settings = QSettings(str(paths.window_settings_path()), QSettings.Format.IniFormat)
    settings.setValue(theme.THEME_PREF_KEY, "nonsense")
    settings.sync()
    assert theme.load_theme_pref() == "system"


def test_INV2_save_load_round_trip():
    theme.save_theme_pref("graphite")
    assert theme.load_theme_pref() == "graphite"


def test_INV2_system_is_a_valid_stored_value():
    theme.save_theme_pref("system")
    assert theme.load_theme_pref() == "system"


# --------------------------------------------------------------------------- #
# INV-3 — a theme is fully defined by its tokens (registry integrity)
# --------------------------------------------------------------------------- #
def test_INV3_exactly_the_six_ids():
    assert set(theme.THEMES) == {*_LIGHT, *_DARK}


def test_INV3_every_token_is_a_valid_colour():
    fields = (
        "window",
        "base",
        "alt_base",
        "text",
        "muted_text",
        "accent",
        "accent_soft",
        "attention",
        "border",
    )
    for tid, tdef in theme.THEMES.items():
        for field in fields:
            colour = getattr(tdef.tokens, field)
            assert isinstance(colour, QColor) and colour.isValid(), f"{tid}.{field}"
        assert isinstance(tdef.tokens.is_dark, bool)


def test_INV3_attention_contrasts_the_window():
    """FIBR-0185 — every theme carries an attention colour that reads AGAINST its
    window: dark on the three light themes, light on the three dark ones. Pins the
    'no hard-coded red' contract — the Alerts button's fill is a theme token."""
    for tid in _LIGHT:
        assert theme.THEMES[tid].tokens.attention.lightnessF() < 0.5, tid
    for tid in _DARK:
        assert theme.THEMES[tid].tokens.attention.lightnessF() >= 0.5, tid


def test_INV3_is_dark_agrees_with_window_lightness():
    for tid in _LIGHT:
        tokens = theme.THEMES[tid].tokens
        assert tokens.is_dark is False
        assert tokens.window.lightnessF() >= 0.5, tid
    for tid in _DARK:
        tokens = theme.THEMES[tid].tokens
        assert tokens.is_dark is True
        assert tokens.window.lightnessF() < 0.5, tid


def test_INV3_defaults_are_in_the_registry():
    assert theme.DEFAULT_LIGHT == "ledger"
    assert theme.DEFAULT_DARK == "midnight"
    assert theme.THEMES[theme.DEFAULT_LIGHT].tokens.is_dark is False
    assert theme.THEMES[theme.DEFAULT_DARK].tokens.is_dark is True


# --------------------------------------------------------------------------- #
# INV-4 — build_palette maps every token to a role; HighlightedText is computed
# --------------------------------------------------------------------------- #
def test_INV4_full_role_map_light_and_dark():
    R = QPalette.ColorRole
    G = QPalette.ColorGroup
    for tid in ("ledger", "midnight"):
        t = theme.THEMES[tid].tokens
        p = theme.build_palette(t)
        assert p.color(R.Window) == t.window
        assert p.color(R.Button) == t.window
        for role in (R.WindowText, R.Text, R.ButtonText, R.ToolTipText):
            assert p.color(role) == t.text, (tid, role)
        assert p.color(R.Base) == t.base
        assert p.color(R.ToolTipBase) == t.base
        assert p.color(R.AlternateBase) == t.alt_base
        assert p.color(R.PlaceholderText) == t.muted_text
        assert p.color(G.Disabled, R.Text) == t.muted_text
        assert p.color(G.Disabled, R.WindowText) == t.muted_text
        assert p.color(R.Highlight) == t.accent
        # accent, not accent_soft, since FIBR-0214 — see INV-4b. accent_soft stays
        # a live token (the button gradient + border in build_stylesheet), so the
        # "no set-but-unused token" half of this invariant still holds.
        assert p.color(R.Link) == t.accent
        assert p.color(R.Mid) == t.border
        assert p.color(R.Dark) == t.border


def test_INV4_highlighted_text_computed_both_branches():
    # The branch turns on ACCENT lightness, not theme light/dark — force both.
    dark_accent = _synthetic_tokens(accent=QColor("#0d0d0d"))  # L < 0.5
    light_accent = _synthetic_tokens(accent=QColor("#f2f2f2"))  # L >= 0.5
    hi_on_dark = theme.build_palette(dark_accent).color(
        QPalette.ColorRole.HighlightedText
    )
    hi_on_light = theme.build_palette(light_accent).color(
        QPalette.ColorRole.HighlightedText
    )
    assert hi_on_dark.lightnessF() > 0.5, "dark accent -> near-white text"
    assert hi_on_light.lightnessF() < 0.5, "light accent -> near-black text"


def _wcag_contrast(a: QColor, b: QColor) -> float:
    """WCAG 2.2 contrast ratio — the real formula, not an HSL approximation.

    sRGB channels are linearised, combined by the luminance coefficients, and the
    lighter of the pair goes on top. This is the arithmetic the accessibility
    criterion is defined in; `QColor.lightnessF()` is HSL lightness, a different
    quantity that ranks saturated mid-hues quite differently.
    """

    def lum(c: QColor) -> float:
        def chan(v: int) -> float:
            f = v / 255.0
            return f / 12.92 if f <= 0.03928 else ((f + 0.055) / 1.055) ** 2.4

        return (
            0.2126 * chan(c.red()) + 0.7152 * chan(c.green()) + 0.0722 * chan(c.blue())
        )

    la, lb = lum(a), lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_INV4a_selected_row_text_meets_wcag_on_every_theme():
    """The selected transaction row is the most-read string in the app, so its
    text must clear WCAG 2.2 SC 1.4.3 (4.5:1) against the accent it sits on.

    The rule used to branch on `accent.lightnessF() < 0.5`. HSL lightness is not
    luminance: a saturated mid-hue accent scores under 0.5 and so was classed
    "dark", taking near-white text that it does not actually contrast. Measured
    on the shipped palettes, four of six themes failed — emerald worst at
    2.63:1 — while the *other* candidate the same function already returns
    passed on all six. Picking by contrast rather than lightness fixes every
    failing theme and changes nothing on the two that passed.
    """
    failures = []
    for tid, spec in theme.THEMES.items():
        accent = spec.tokens.accent
        hi = theme.build_palette(spec.tokens).color(QPalette.ColorRole.HighlightedText)
        ratio = _wcag_contrast(hi, accent)
        if ratio < 4.5:
            failures.append(f"{tid}: {hi.name()} on {accent.name()} = {ratio:.2f}:1")
    assert not failures, "selected-row text below WCAG 4.5:1 — " + "; ".join(failures)


def test_INV4c_shaded_row_text_meets_wcag_across_the_whole_gradient(qapp):
    """A hovered or selected row is shaded between two colours, and only the
    token's end was held to 4.5:1 (FIBR-0599). Read from the stylesheet itself, so
    the pair measured is the pair drawn."""
    failures = []
    for tid, spec in theme.THEMES.items():
        qss = theme.build_stylesheet(spec.tokens)
        for state in ("hover", "selected"):
            rule = qss.split(f"QAbstractItemView::item:{state} {{", 1)[1].split("}")[0]
            stops = re.findall(r"stop:[01] (#[0-9a-f]{6})", rule)
            (text,) = re.findall(r"\bcolor: (#[0-9a-f]{6})", rule)
            assert len(set(stops)) == 2, f"{tid} {state}: not a gradient"
            for stop in stops:
                ratio = _wcag_contrast(QColor(text), QColor(stop))
                if ratio < 4.5:
                    failures.append(f"{tid} {state}: {text} on {stop} = {ratio:.2f}")
    assert not failures, "shaded-row text below WCAG 4.5:1 — " + "; ".join(failures)


def test_INV4b_amount_colours_meet_wcag_on_every_theme(qapp, theme_isolation):
    """Every figure in the app is drawn in these (FIBR-0596). The one fixed pair
    scored 1.46-2.76 on the three light themes. Checked on each background an
    amount can sit on: the window, a table row and a striped row."""
    controller = theme.ThemeController(_app())
    failures = []
    for tid, spec in theme.THEMES.items():
        controller.set_theme(tid, persist=False)
        for direction, colour in amount_colours()._asdict().items():
            for place in ("window", "base", "alt_base"):
                ratio = _wcag_contrast(colour, getattr(spec.tokens, place))
                if ratio < 4.5:
                    failures.append(f"{tid} {direction} on {place} = {ratio:.2f}:1")
    assert not failures, "amounts below WCAG 4.5:1 — " + "; ".join(failures)


def test_INV4b_live_muted_text_meets_wcag_on_every_theme():
    """FIBR-0214 — `muted_text` is BOTH the Disabled group's text (exempt from SC
    1.4.3) and the live `QHeaderView::section` / unselected `QTabBar::tab` colour,
    which is not exempt. Measured before the fix: ledger 4.39, parchment 3.36,
    mint 4.30 against their windows."""
    failures = []
    for tid, spec in theme.THEMES.items():
        ratio = _wcag_contrast(spec.tokens.muted_text, spec.tokens.window)
        if ratio < 4.5:
            failures.append(f"{tid}: {spec.tokens.muted_text.name()} = {ratio:.2f}:1")
    assert not failures, "live muted text below WCAG 4.5:1 — " + "; ".join(failures)


def test_INV4b_focus_ring_meets_non_text_contrast_on_every_theme():
    """FIBR-0214 — the accent is the focus ring and the selected-tab underline: the
    only thing marking which control has keyboard focus, so SC 1.4.11 wants 3:1
    against the window. Five themes passed (3.22-8.25); ledger's gold was 2.87."""
    failures = []
    for tid, spec in theme.THEMES.items():
        ratio = _wcag_contrast(spec.tokens.accent, spec.tokens.window)
        if ratio < 3.0:
            failures.append(f"{tid}: {spec.tokens.accent.name()} = {ratio:.2f}:1")
    assert not failures, "focus ring below WCAG 3:1 — " + "; ".join(failures)


def test_INV4b_link_colour_beats_the_soft_accent_it_replaced(qapp):
    """FIBR-0214 — `Link` was `accent_soft`, which scored 1.36-2.86 against `base`.
    Links do render (the update dialog's release-notes browser), so that is a live
    SC 1.4.3 surface. `accent` is the strongest token that is still recognisably
    "a link" rather than body text: 3.16-8.83.

    The bar here is deliberately NOT 4.5 — reaching it on the three light themes
    would mean a link colour indistinguishable from `text`, and the only links in
    the app are non-clickable by design (`setOpenLinks(False)`, INV-12). Asserted
    as strictly better than what it replaced, and recorded in the spec as a
    knowingly-unmet criterion rather than a silently-ignored one."""
    for tid, spec in theme.THEMES.items():
        link = theme.build_palette(spec.tokens).color(QPalette.ColorRole.Link)
        assert link == spec.tokens.accent, tid
        soft = _wcag_contrast(spec.tokens.accent_soft, spec.tokens.base)
        assert _wcag_contrast(link, spec.tokens.base) > soft, tid


# --------------------------------------------------------------------------- #
# INV-5 — build_stylesheet is parameterised by the tokens
# --------------------------------------------------------------------------- #
def test_INV5_stylesheet_contains_token_hex():
    t = theme.THEMES["ledger"].tokens
    ss = theme.build_stylesheet(t)
    assert isinstance(ss, str) and ss.strip()
    assert t.accent.name() in ss
    assert t.accent_soft.name() in ss
    assert t.alt_base.name() in ss


def test_INV5_alerts_button_is_filled_from_the_attention_token():
    """FIBR-0185 — the Alerts button's fill comes from the theme, and its disabled
    state is styled separately (so 'no alerts' sits quietly rather than shouting)."""
    for tid, tdef in theme.THEMES.items():
        ss = theme.build_stylesheet(tdef.tokens)
        assert "QPushButton#alerts_button" in ss, tid
        assert "QPushButton#alerts_button:disabled" in ss, tid
        assert tdef.tokens.attention.name() in ss, tid


def test_INV5_different_themes_differ():
    a = theme.build_stylesheet(theme.THEMES["ledger"].tokens)
    b = theme.build_stylesheet(theme.THEMES["emerald"].tokens)
    assert a != b


# --------------------------------------------------------------------------- #
# INV-6 — applying installs Fusion + palette + stylesheet and announces the change
# --------------------------------------------------------------------------- #
def test_INV6_apply_installs_everything_and_emits(qtbot, monkeypatch, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    fired: list[int] = []
    controller.themeChanged.connect(lambda: fired.append(1))

    names: list[object] = []
    orig = app.setStyle

    def _recording_set_style(n):
        names.append(n)
        return orig(n)

    monkeypatch.setattr(app, "setStyle", _recording_set_style)

    controller.set_theme("ledger")
    assert _window_lightness(app) > 0.5, "ledger is light"
    assert app.styleSheet() != ""
    assert fired == [1], "themeChanged fired once"
    assert any(str(n).lower() == "fusion" for n in names), "Fusion requested"

    controller.set_theme("midnight")
    assert _window_lightness(app) < 0.5, "midnight flips the palette dark"


# --------------------------------------------------------------------------- #
# INV-7 — Follow system resolves + follows OS flips live; a pinned theme does not
# --------------------------------------------------------------------------- #
def test_INV7_system_resolves_by_scheme(qtbot, monkeypatch, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)

    monkeypatch.setattr(controller, "_current_scheme", lambda: Qt.ColorScheme.Dark)
    controller.set_theme("system")
    assert _window_lightness(app) < 0.5, "system + Dark -> Midnight"
    assert controller.current_mode() == "system"

    monkeypatch.setattr(controller, "_current_scheme", lambda: Qt.ColorScheme.Light)
    controller.set_theme("system")
    assert _window_lightness(app) > 0.5, "system + Light -> Ledger"


def test_INV7_unknown_scheme_defaults_dark(qtbot, monkeypatch, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    monkeypatch.setattr(controller, "_current_scheme", lambda: Qt.ColorScheme.Unknown)
    controller.set_theme("system")
    assert _window_lightness(app) < 0.5, "Unknown -> dark default"


def test_INV7_live_follow_flips_and_keeps_system_mode(
    qtbot, monkeypatch, theme_isolation
):
    app = _app()
    controller = theme.ThemeController(app)
    scheme = {"v": Qt.ColorScheme.Dark}
    monkeypatch.setattr(controller, "_current_scheme", lambda: scheme["v"])

    controller.set_theme("system")
    assert _window_lightness(app) < 0.5
    assert controller.current_mode() == "system"

    # OS flips to light -> the slot re-applies, WITHOUT leaving system mode.
    scheme["v"] = Qt.ColorScheme.Light
    controller._on_color_scheme_changed()
    assert _window_lightness(app) > 0.5, "live follow tracked the flip"
    assert controller.current_mode() == "system", "mode stays system (live-follow on)"

    # A second flip proves tracking continues (not a one-shot).
    scheme["v"] = Qt.ColorScheme.Dark
    controller._on_color_scheme_changed()
    assert _window_lightness(app) < 0.5
    assert controller.current_mode() == "system"


def test_INV7_pinned_theme_slot_is_a_noop(qtbot, monkeypatch, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    monkeypatch.setattr(controller, "_current_scheme", lambda: Qt.ColorScheme.Dark)
    controller.set_theme("emerald")  # a pinned dark theme
    pinned = app.palette().color(QPalette.ColorRole.Window)

    monkeypatch.setattr(controller, "_current_scheme", lambda: Qt.ColorScheme.Light)
    controller._on_color_scheme_changed()  # a no-op while a theme is pinned
    assert app.palette().color(QPalette.ColorRole.Window) == pinned
    assert controller.current_mode() == "emerald"


# --------------------------------------------------------------------------- #
# D3 — an unknown id normalises the MODE to system
# --------------------------------------------------------------------------- #
def test_D3_unknown_id_normalises_mode_to_system(qtbot, monkeypatch, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    monkeypatch.setattr(controller, "_current_scheme", lambda: Qt.ColorScheme.Dark)
    controller.set_theme("bogus-theme")
    assert controller.current_mode() == "system"
    assert _window_lightness(app) < 0.5, "resolved via system (Dark)"


# --------------------------------------------------------------------------- #
# D4 — a failing persist leaves the theme applied and does not raise
# --------------------------------------------------------------------------- #
def test_D4_failed_persist_still_applies(qtbot, monkeypatch, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)

    def boom(_id):
        raise OSError("read-only INI")

    monkeypatch.setattr(theme, "save_theme_pref", boom)
    controller.set_theme("mint")  # must not raise
    assert _window_lightness(app) > 0.5, "mint applied despite the persist failure"


# --------------------------------------------------------------------------- #
# INV-12 — the theme system is presentation-only (no vault state)
# --------------------------------------------------------------------------- #
def test_INV12_no_vault_reference(qtbot, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    controller.set_theme("graphite")  # no AuthService / Vault anywhere in scope
    assert app.styleSheet() != ""
    # Every attribute, not two guessed names: `_vault` or `_auth` would pass those.
    held = [
        name
        for name, value in vars(controller).items()
        if isinstance(value, (AuthService, Vault))
    ]
    assert held == [], (
        "INV-12: the theme controller holds vault state.\n"
        f"  expected: no AuthService or Vault attribute\n  actual:   {held}"
    )


# --------------------------------------------------------------------------- #
# INV-8 — the Settings picker is immediate-apply; opening it changes nothing
# --------------------------------------------------------------------------- #
def test_INV8_open_with_pinned_pref_makes_zero_saves(
    qtbot, service, monkeypatch, theme_isolation
):
    app = _app()
    controller = theme.ThemeController(app)
    theme.save_theme_pref("emerald")
    controller.set_theme("emerald")
    before = app.palette().color(QPalette.ColorRole.Window)

    writes: list[str] = []
    monkeypatch.setattr(theme, "save_theme_pref", lambda i: writes.append(i))

    dialog = SettingsDialog(service, "ZAR", theme_controller=controller)
    qtbot.addWidget(dialog)

    assert writes == [], "opening Settings must not persist a theme"
    assert app.palette().color(QPalette.ColorRole.Window) == before


def test_INV8_selecting_applies_and_persists_live(qtbot, service, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    theme.save_theme_pref("ledger")
    controller.set_theme("ledger")

    dialog = SettingsDialog(service, "ZAR", theme_controller=controller)
    qtbot.addWidget(dialog)
    combo = dialog.findChild(QComboBox, "settings_theme")
    assert combo is not None

    combo.setCurrentIndex(combo.findData("midnight"))
    assert _window_lightness(app) < 0.5, "selection applied live, no Save click"
    assert theme.load_theme_pref() == "midnight", "selection persisted immediately"


# --------------------------------------------------------------------------- #
# INV-9 — the picker offers Follow-system + six themes, grouped, preselected
# --------------------------------------------------------------------------- #
def test_INV9_picker_contents_and_grouping(qtbot, service, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    theme.save_theme_pref("graphite")
    controller.set_theme("graphite")

    dialog = SettingsDialog(service, "ZAR", theme_controller=controller)
    qtbot.addWidget(dialog)
    combo = dialog.findChild(QComboBox, "settings_theme")
    assert combo is not None

    datas = [combo.itemData(i) for i in range(combo.count())]
    assert set(datas) == _ALL_IDS
    assert datas[0] == "system", "Follow system leads the list"
    light_positions = [datas.index(x) for x in _LIGHT]
    dark_positions = [datas.index(x) for x in _DARK]
    assert max(light_positions) < min(dark_positions), "light group before dark"
    assert combo.currentData() == "graphite", "preselected to the current pref"


def test_INV9_no_picker_without_controller(qtbot, service):
    dialog = SettingsDialog(service, "ZAR")  # no controller -> no theme row
    qtbot.addWidget(dialog)
    assert dialog.findChild(QComboBox, "settings_theme") is None


# --------------------------------------------------------------------------- #
# INV-10 — toolbar glyphs re-tint on a theme change
# --------------------------------------------------------------------------- #
def test_INV10_toolbar_icons_retint_on_theme_change(qtbot, service, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    controller.set_theme("ledger")  # light

    window = MainWindow(service, theme_controller=controller)
    qtbot.addWidget(window)
    window._enter_unlocked()

    assert "home" in window._icon_actions, "icon-bearing actions are recorded"
    action = window._icon_actions["home"]
    # Compare the rendered PIXMAP CONTENT, not the QIcon cacheKey: toolbar_icon
    # builds a fresh QIcon every call, so a cacheKey change proves only that
    # setIcon re-ran — a re-tint that applied the *wrong* (light) tint under the
    # dark theme would still change the cacheKey. The image bytes differ only if
    # the glyph genuinely re-tinted to suit the new palette (INV-10).
    glyph_light = action.icon().pixmap(QSize(24, 24)).toImage()

    controller.set_theme("midnight")  # dark -> a live re-tint
    glyph_dark = action.icon().pixmap(QSize(24, 24)).toImage()
    assert glyph_light != glyph_dark, "the glyph pixmap genuinely re-tinted light->dark"


def test_INV10_EVERY_toolbar_glyph_retints_not_just_home(
    qtbot, service, theme_isolation
):
    """FIBR-0215 — the leg above proves the mechanism on `home`, so it stayed green
    while `transactions`, `statements` and `export` were missing from `_ICON_HUES`
    entirely. `toolbar_icon` returns a plain `icon(name)` for an unmapped glyph: no
    Active/Selected pixmap, so no hover-brighten, and `_retint_toolbar_icons`
    re-installs an identical icon on a theme change. Three of the thirteen toolbar
    buttons behaved differently from the other ten.

    This asserts the property for the whole set, so a future toolbar action that
    forgets its hue is caught the day it lands."""
    from finbreak.ui import icons

    app = _app()
    controller = theme.ThemeController(app)
    controller.set_theme("ledger")  # light

    window = MainWindow(service, theme_controller=controller)
    qtbot.addWidget(window)
    window._enter_unlocked()

    unmapped = sorted(set(window._icon_actions) - set(icons._ICON_HUES))
    assert not unmapped, f"toolbar glyphs with no mapped hue: {unmapped}"

    before = {
        name: action.icon().pixmap(QSize(24, 24)).toImage()
        for name, action in window._icon_actions.items()
    }
    controller.set_theme("midnight")  # dark -> a live re-tint
    stale = [
        name
        for name, action in window._icon_actions.items()
        if action.icon().pixmap(QSize(24, 24)).toImage() == before[name]
    ]
    assert not stale, f"glyphs that did not re-tint light->dark: {stale}"


def test_INV10_hover_state_differs_for_every_toolbar_glyph(qapp, theme_isolation):
    """The other half of FIBR-0215: an unmapped glyph gets no `Active` pixmap, so
    `QIcon` falls back to the `Normal` one and the docstring's "vibrant one on
    hover" silently does not happen. Asserted per glyph rather than for one."""
    from finbreak.ui import icons

    for name in sorted(icons._ICON_HUES):
        built = icons.toolbar_icon(name)
        normal = built.pixmap(QSize(24, 24), QIcon.Mode.Normal).toImage()
        active = built.pixmap(QSize(24, 24), QIcon.Mode.Active).toImage()
        assert normal != active, f"{name}: hover state is identical to rest"


# --------------------------------------------------------------------------- #
# INV-11 — grid views show row highlighting (striping + hover/selection QSS)
# --------------------------------------------------------------------------- #
def test_INV11_polish_enables_alternating_rows(qtbot, service, theme_isolation):
    app = _app()
    controller = theme.ThemeController(app)
    controller.set_theme("ledger")

    window = MainWindow(service, theme_controller=controller)
    qtbot.addWidget(window)
    window._enter_unlocked()

    assert window._workspace is not None
    tables = window._workspace.findChildren(QTableView)
    assert tables, "the workspace has table views"
    assert all(tv.alternatingRowColors() for tv in tables), "all views striped"


def test_INV11_polish_item_views_is_a_noop_without_views(qtbot, theme_isolation):
    root = QWidget()
    qtbot.addWidget(root)
    theme.polish_item_views(root)  # no item-view descendants -> defined no-op


def test_INV11_stylesheet_has_row_highlight_selectors():
    ss = theme.build_stylesheet(theme.THEMES["midnight"].tokens)
    assert "::item:hover" in ss
    assert "::item:selected" in ss
    assert theme.THEMES["midnight"].tokens.accent_soft.name() in ss


def test_FIBR0573_charts_follow_a_live_theme_switch(qtbot, service, theme_isolation):
    """A chart takes its label colour as it is drawn, so a switch from dark to
    light left the labels nearly invisible. Charts on a hidden tab change too, and
    a list the user has opened stays open."""
    account = AccountService(service.vault).list_accounts()[0]
    TransactionService(service.vault).add_transaction(
        account.id, app_today().replace(day=1).isoformat(), "-10.00", "x"
    )
    controller = theme.ThemeController(_app())
    controller.set_theme("midnight")
    window = MainWindow(service, theme_controller=controller)
    qtbot.addWidget(window)
    window._enter_unlocked()
    home, forecast = window._home_tab, window._forecast_tab
    assert home is not None and forecast is not None
    home._period_selector.setCurrentIndex(
        home._period_selector.findData(MODE_CURRENT_MONTH)
    )
    forecast.refresh()
    opened = home._columns["expenditure"].tree.topLevelItem(0)
    assert opened is not None
    opened.setExpanded(True)

    def label_colours() -> set[str]:
        trend, future = home._trend_chart.chart(), forecast._chart_view.chart()
        pie = home._columns["expenditure"].pie.chart()
        legends = [chart.legend().labelColor() for chart in (trend, pie)]
        axes = [axis.labelsColor() for axis in (*trend.axes(), *future.axes())]
        assert len(axes) == 4
        return {colour.name() for colour in (*legends, *axes)}

    before = label_colours()
    controller.set_theme("ledger")
    after = home.palette().text().color().name()
    assert label_colours() == {after}
    assert before != {after}
    assert opened.isExpanded()


def test_FIBR0596_amounts_follow_a_live_theme_switch(qtbot, service, theme_isolation):
    """Labels, list rows and chart shapes take their amount colour as they are
    drawn, so a switch must recolour each one, and leave an opened list open."""
    account = AccountService(service.vault).list_accounts()[0]
    first = app_today().replace(day=1).isoformat()
    for amount in ("-10.00", "25.00"):
        TransactionService(service.vault).add_transaction(
            account.id, first, amount, "x"
        )
    controller = theme.ThemeController(_app())
    controller.set_theme("midnight", persist=False)
    window = MainWindow(service, theme_controller=controller)
    qtbot.addWidget(window)
    window._enter_unlocked()
    home, forecast = window._home_tab, window._forecast_tab
    assert home is not None and forecast is not None
    home._period_selector.setCurrentIndex(
        home._period_selector.findData(MODE_CURRENT_MONTH)
    )
    forecast.refresh()
    # Drawn directly: a confirmed recurring item needs months of history.
    home._render_recurring(
        RecurringSummary(Decimal("25"), Decimal("10"), Decimal("15")), "ZAR"
    )

    def leaf(key: str):
        """The deepest row, so a recolour that stops at the top level fails."""
        item = home._columns[key].tree.topLevelItem(0)
        assert item is not None
        while (child := item.child(0)) is not None:
            item.setExpanded(True)
            item = child
        return item

    leaves = {key: leaf(key) for key in ("income", "expenditure")}

    def drawn() -> dict[str, set[str]]:
        def style(name: str) -> str:
            label = home.findChild(QLabel, name)
            assert label is not None
            return label.styleSheet().removeprefix("color: ")

        bars = home._trend_chart.chart().series()[0]
        line = forecast._chart_view.chart().series()[0]
        assert isinstance(bars, QBarSeries) and isinstance(line, QLineSeries)
        income, spending = bars.barSets()
        return {
            "positive": {
                *(style(f"dashboard_{part}_income") for part in ("heading", "total")),
                *(style(f"dashboard_{part}") for part in ("net", "recurring_in")),
                leaves["income"].foreground(1).color().name(),
                income.color().name(),
                line.pen().color().name(),
            },
            "negative": {
                *(
                    style(f"dashboard_{part}_expenditure")
                    for part in ("heading", "total")
                ),
                style("dashboard_recurring_out"),
                leaves["expenditure"].foreground(1).color().name(),
                spending.color().name(),
            },
        }

    def expected(pair) -> dict[str, set[str]]:
        return {name: {colour.name()} for name, colour in pair._asdict().items()}

    assert drawn() == expected(AMOUNT_ON_DARK)
    controller.set_theme("ledger", persist=False)
    assert drawn() == expected(AMOUNT_ON_LIGHT)
    assert all(item.parent().isExpanded() for item in leaves.values())
