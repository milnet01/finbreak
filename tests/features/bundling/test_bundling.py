"""FIBR-0003 INV-1/INV-6 (+ INV-2/INV-3) — bundling smoke-test.

Enforces docs/specs/FIBR-0003.md. The fast guards run the real
`python -m finbreak` CLI in a subprocess (offscreen Qt) and unit-test the
`_selftest` FAIL path; the integration test drives `scripts/build-smoke.sh`
and is opt-in so the everyday gate never blocks on a multi-minute build.
See tests/features/bundling/spec.md.
"""

import io
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from conftest import REPO_LOCATING_GIT, posix_only

# Anchored to this file, not the cwd: pytest run from another directory must
# still test THIS project.
_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Run `python -m finbreak <args>` from the project root, offscreen Qt."""
    env = {
        **os.environ,
        "PYTHONPATH": str(_PROJECT_ROOT / "src"),
        "QT_QPA_PLATFORM": "offscreen",
    }
    return subprocess.run(
        [sys.executable, "-m", "finbreak", *args],
        cwd=_PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        # Fail fast if the self-test subprocess hangs (e.g. a regression spins up
        # a real event loop instead of exiting) — far sooner than the suite-wide
        # 300s pytest-timeout limit would.
        timeout=60,
    )


@pytest.mark.features
def test_INV1_selftest_ok_all_stacks():
    """--self-test loads Qt + SQLCipher + qpdf + Argon2 → exact OK line, exit 0."""
    result = _run_cli("--self-test")
    assert result.returncode == 0, (
        f"--self-test exited {result.returncode}; stderr:\n{result.stderr}"
    )
    assert "FINBREAK_SELFTEST_OK" in result.stdout.splitlines(), (
        f"missing exact FINBREAK_SELFTEST_OK line; stdout:\n{result.stdout}"
    )


@pytest.mark.features
@pytest.mark.skipif(
    sys.platform in ("win32", "darwin"),
    reason="Windows/macOS always have a window server; the headless default is "
    "deliberately Linux/BSD-only (a frozen bundle there may not carry the "
    "offscreen plugin)",
)
def test_FIBR0261_selftest_runs_headless_with_no_display_and_no_platform_var(tmp_path):
    """--self-test must run on a machine with no display, not abort on it.

    Every other caller exports ``QT_QPA_PLATFORM=offscreen`` for it —
    ``tests/conftest.py``, ``build-smoke.sh``, ``finbreak.spec``,
    ``debian/rules`` — so no other test can see this. The one caller that does
    not is the human following CLAUDE.md's documented ``python -m finbreak
    --self-test``, and FIBR-0003 INV-1 calls that a **permanent** diagnostic for
    a broken install on a user's machine: a headless server over SSH is exactly
    where it is needed, and exactly where Qt used to abort (SIGABRT, "no Qt
    platform plugin could be initialized") before the first check ran.

    Strips all three variables so the child is genuinely headless — with
    ``QT_QPA_PLATFORM`` left in place (conftest sets it) the test would be
    vacuous. ``XDG_RUNTIME_DIR`` is repointed at an empty directory as well,
    because dropping ``WAYLAND_DISPLAY`` alone is NOT enough on a Wayland
    desktop: libwayland falls back to the socket named ``wayland-0`` inside
    that directory, so the child would still find the developer's compositor
    and pass without the fix.
    """
    stripped = ("QT_QPA_PLATFORM", "DISPLAY", "WAYLAND_DISPLAY")
    env = {k: v for k, v in os.environ.items() if k not in stripped}
    env["PYTHONPATH"] = str(_PROJECT_ROOT / "src")
    env["XDG_RUNTIME_DIR"] = str(tmp_path)  # exists, holds no compositor socket
    assert not set(stripped) & env.keys(), (
        "precondition: the child must inherit no display and no platform "
        "override, or this test proves nothing"
    )
    assert not list(tmp_path.iterdir()), (
        "precondition: the stand-in XDG_RUNTIME_DIR must be empty, or Qt may "
        "still reach a display"
    )

    result = subprocess.run(
        [sys.executable, "-m", "finbreak", "--self-test"],
        cwd=_PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, (
        f"--self-test exited {result.returncode} with no display "
        f"(negative = killed by a signal); stderr:\n{result.stderr}"
    )
    assert "FINBREAK_SELFTEST_OK" in result.stdout.splitlines(), (
        f"missing exact FINBREAK_SELFTEST_OK line; stdout:\n{result.stdout}"
    )


@pytest.mark.features
def test_INV1_noargs_routes_to_gui(monkeypatch) -> None:
    """No args now launches the GUI (FIBR-0004), not the retired NOT_BUILT stub.

    Asserts routing without spinning a real event loop: ``main([])`` must call
    ``finbreak.app.run``. The GUI screens themselves are covered by the qtbot
    tests in tests/features/vault/.
    """
    import finbreak.app
    from finbreak import __main__ as entry

    called: dict[str, bool] = {}

    def fake_run(argv=None) -> int:
        called["ran"] = True
        return 0

    monkeypatch.setattr(finbreak.app, "run", fake_run)
    assert entry.main([]) == 0
    assert called.get("ran") is True, "no-args must route to the GUI launcher"


# FIBR-0325 — every leg below that drives `run_self_test` takes `qapp`.
#
# They stub `_check_qt` to a no-op, and `run_self_test` then reaches
# `_check_icons`, which renders a QPixmap. With no QApplication in the process
# Qt does not raise, it ABORTS — `Fatal Python error: Aborted`, taking the whole
# pytest run with it. Inside the full suite an earlier test has already made
# one, so the suite passed there and died when run on its own: exactly the
# situation someone debugging a bundling failure would be in.
#
# `qapp` (pytest-qt) guarantees the application regardless of what ran before,
# which is what makes this file runnable in isolation. The stub stays: it is
# what proves `run_self_test` resolves its checks at call time.
@pytest.mark.features
def test_FIBR0259_selftest_fail_names_qtnetwork(qapp, monkeypatch):
    """A missing Qt6Network must FAIL the self-test, naming `qtnetwork`.

    This is the leg whose ABSENCE shipped a Flatpak that could not start.
    `libQt6Network.so.6` links against `libgssapi_krb5.so.2`, which the
    freedesktop runtime does not provide, so `app.py`'s first import died —
    while the self-test printed its OK sentinel, because its check list covered
    QtWidgets, QtCharts, QtGui, QtCore, SQLCipher and pikepdf but never
    QtNetwork. Every automated gate passed; a human launching the app found it
    immediately.

    Guards both halves: that `qtnetwork` is IN the ordered check list at all
    (a check that is never run cannot fail), and that its failure is reported
    under that name.
    """
    from finbreak import _selftest

    assert "qtnetwork" in _selftest.CHECK_NAMES, (
        "qtnetwork must be in the self-test's check list — it is the import "
        "that a runtime without krb5 breaks, and the one omission that let a "
        "non-starting bundle report success"
    )

    monkeypatch.setattr(_selftest, "_check_qt", lambda: None)

    def _boom() -> None:
        raise ImportError("libgssapi_krb5.so.2: cannot open shared object file")

    monkeypatch.setattr(_selftest, "_check_qtnetwork", _boom)

    out = io.StringIO()
    rc = _selftest.run_self_test(out)

    assert rc != 0, "a missing Qt6Network must exit non-zero"
    assert out.getvalue().splitlines() == ["FINBREAK_SELFTEST_FAIL: qtnetwork"], (
        f"expected the qtnetwork FAIL line only; got:\n{out.getvalue()}"
    )


@pytest.mark.features
def test_INV1_selftest_fail_names_the_broken_stack(qapp, monkeypatch):
    """A failing stack → 'FINBREAK_SELFTEST_FAIL: <stack>' + non-zero.

    Unit-tests the FAIL contract independent of installed native deps:
    Qt is patched to pass, SQLCipher to raise, so the ordered token is
    `sqlcipher`.
    """
    from finbreak import _selftest

    monkeypatch.setattr(_selftest, "_check_qt", lambda: None)

    def _boom() -> None:
        raise RuntimeError("simulated SQLCipher load failure")

    monkeypatch.setattr(_selftest, "_check_sqlcipher", _boom)

    out = io.StringIO()
    rc = _selftest.run_self_test(out)

    assert rc != 0, "a failing stack must exit non-zero"
    assert out.getvalue().splitlines() == ["FINBREAK_SELFTEST_FAIL: sqlcipher"], (
        f"expected the sqlcipher FAIL line only; got:\n{out.getvalue()}"
    )


@pytest.mark.features
def test_INV1_selftest_fail_names_argon2(qapp, monkeypatch):
    """The FIBR-0004 argon2 leg names itself on failure (all earlier stacks pass)."""
    from finbreak import _selftest

    monkeypatch.setattr(_selftest, "_check_qt", lambda: None)
    monkeypatch.setattr(_selftest, "_check_sqlcipher", lambda: None)
    monkeypatch.setattr(_selftest, "_check_pikepdf", lambda: None)
    monkeypatch.setattr(_selftest, "_check_pdf_encrypt", lambda: None)

    def _boom() -> None:
        raise RuntimeError("simulated Argon2 load failure")

    monkeypatch.setattr(_selftest, "_check_argon2", _boom)

    out = io.StringIO()
    rc = _selftest.run_self_test(out)

    assert rc != 0, "a failing stack must exit non-zero"
    assert out.getvalue().splitlines() == ["FINBREAK_SELFTEST_FAIL: argon2"], (
        f"expected the argon2 FAIL line only; got:\n{out.getvalue()}"
    )


@pytest.mark.features
def test_INV1_selftest_fail_names_pdf_encrypt(qapp, monkeypatch):
    """The FIBR-0013 encrypt-export leg (QPdfWriter + pikepdf.Encryption) names
    itself on failure (all earlier stacks pass)."""
    from finbreak import _selftest

    monkeypatch.setattr(_selftest, "_check_qt", lambda: None)
    monkeypatch.setattr(_selftest, "_check_sqlcipher", lambda: None)
    monkeypatch.setattr(_selftest, "_check_pikepdf", lambda: None)

    def _boom() -> None:
        raise RuntimeError("simulated encrypt-export failure")

    monkeypatch.setattr(_selftest, "_check_pdf_encrypt", _boom)

    out = io.StringIO()
    rc = _selftest.run_self_test(out)

    assert rc != 0, "a failing stack must exit non-zero"
    assert out.getvalue().splitlines() == ["FINBREAK_SELFTEST_FAIL: pdf_encrypt"], (
        f"expected the pdf_encrypt FAIL line only; got:\n{out.getvalue()}"
    )


@pytest.mark.features
def test_INV1_selftest_fail_names_ofxparse(qapp, monkeypatch):
    """The FIBR-0008 ofxparse leg names itself on failure (all earlier stacks pass)."""
    from finbreak import _selftest

    monkeypatch.setattr(_selftest, "_check_qt", lambda: None)
    monkeypatch.setattr(_selftest, "_check_sqlcipher", lambda: None)
    monkeypatch.setattr(_selftest, "_check_pikepdf", lambda: None)
    monkeypatch.setattr(_selftest, "_check_pdf_encrypt", lambda: None)
    monkeypatch.setattr(_selftest, "_check_argon2", lambda: None)

    def _boom() -> None:
        raise RuntimeError("simulated ofxparse load failure")

    monkeypatch.setattr(_selftest, "_check_ofxparse", _boom)

    out = io.StringIO()
    rc = _selftest.run_self_test(out)

    assert rc != 0, "a failing stack must exit non-zero"
    assert out.getvalue().splitlines() == ["FINBREAK_SELFTEST_FAIL: ofxparse"], (
        f"expected the ofxparse FAIL line only; got:\n{out.getvalue()}"
    )


def _container_runtime() -> str | None:
    return shutil.which("podman") or shutil.which("docker")


@pytest.mark.integration
# Freezes the app and builds an AppImage: far past the suite-wide 300s limit.
@pytest.mark.timeout(3600)
def test_INV2_INV3_build_smoke_clean_room(tmp_path):
    """build-smoke.sh freezes both artifacts and runs them Python-free (exit 0).

    Opt-in: skips unless FINBREAK_BUILD_SMOKE=1, so the everyday gate never
    blocks on the multi-minute build (INV-5/INV-6). Once opted in, missing
    tooling FAILS: a skip would report the build as covered when it never ran.
    """
    if os.environ.get("FINBREAK_BUILD_SMOKE") != "1":
        pytest.skip("set FINBREAK_BUILD_SMOKE=1 to run the build+clean-room test")
    script = _PROJECT_ROOT / "scripts" / "build-smoke.sh"
    if _container_runtime() is None:
        pytest.fail(
            "FINBREAK_BUILD_SMOKE=1 asks for the build+clean-room test, but no "
            "container runtime (podman/docker) is on PATH, so it cannot run"
        )

    result = subprocess.run([str(script)], cwd=_PROJECT_ROOT)
    assert result.returncode == 0, "build-smoke.sh must exit 0 (both artifacts pass)"
    _assert_appimage_wraps_onedir(
        _PROJECT_ROOT / "dist",
        "finbreak-selftest",
        "finbreak-selftest-x86_64.AppImage",
        tmp_path,
    )


def _assert_appimage_wraps_onedir(
    dist: Path, name: str, appimage: str, extract_dir: Path
) -> None:
    """INV-2 (FIBR-0099): the freeze is a --onedir directory, and the AppImage
    holds that directory at usr/lib/<name>/, so a launch extracts nothing. A
    onefile wrapped in the AppImage unpacks itself into /tmp on every launch."""
    bootloader = dist / name / name
    assert bootloader.is_file() and os.access(bootloader, os.X_OK), (
        f"{dist / name} must be a --onedir directory holding its bootloader"
    )
    subprocess.run(
        [str(dist / appimage), "--appimage-extract", f"usr/lib/{name}/{name}"],
        cwd=extract_dir,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    inner = extract_dir / "squashfs-root" / "usr" / "lib" / name / name
    assert inner.is_file(), f"the AppImage must hold the onedir at usr/lib/{name}/"


# --------------------------------------------------------------------------- #
# INV-7 — build-tool pins are in lockstep between pyproject and every build path.
#
# Neither tool is ever installed via `--group build` / `--group dev` by the build
# paths: the container smoke build, the Windows freeze driver and the three OBS
# recipes each name `pyinstaller==` inline, and windows-build.yml names
# `pip-audit==` inline. Without this gate, bumping the pyproject pin silently
# leaves all of them behind — a class of drift docs/specs/FIBR-0155.md § 805-808
# already flagged. The drift scan walks tracked files outside the prose (docs,
# Markdown, .claude/), so a NEW call-site is covered automatically, and a dated
# record quoting an old pin never blocks a bump. Each named build file must
# still carry the pin, so a build path that stops pinning (or moves) fails.
# --------------------------------------------------------------------------- #
_LOCKSTEP_PINS = (
    # (distribution, pyproject dependency-group, build files that must pin it)
    (
        "pyinstaller",
        "build",
        (
            "scripts/_build-smoke-in-container.sh",
            "scripts/build-windows-exe.py",
            "packaging/obs/finbreak.spec",
            "packaging/obs/debian/rules",
            "packaging/obs/vendor-wheels.sh",
        ),
    ),
    (
        "pip-audit",
        "dev",
        (
            "scripts/_build-smoke-in-container.sh",
            ".github/workflows/windows-build.yml",
        ),
    ),
)


def _is_prose(rel: str) -> bool:
    return rel.startswith(("docs/", ".claude/")) or rel.endswith(".md")


def _group_pin(pattern: re.Pattern[str], group_name: str) -> str:
    """The authoritative pin: pyproject's PEP 735 ``<group_name>`` group."""
    with (_PROJECT_ROOT / "pyproject.toml").open("rb") as fh:
        group = tomllib.load(fh)["dependency-groups"][group_name]
    pins = [m.group(1) for dep in group if (m := pattern.fullmatch(dep))]
    assert len(pins) == 1, f"expected one pin in [{group_name}], got {pins}"
    return pins[0]


@pytest.mark.parametrize(("dist", "group", "build_files"), _LOCKSTEP_PINS)
def test_INV7_build_tool_pins_are_in_lockstep(
    dist: str, group: str, build_files: tuple[str, ...]
) -> None:
    pattern = re.compile(rf"{re.escape(dist)}==([0-9][0-9A-Za-z.\-+]*)")
    expected = _group_pin(pattern, group)
    tracked = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=_PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")

    offenders: list[str] = []
    pinned_in: set[str] = set()
    for rel in tracked:
        if not rel or rel.startswith("tests/features/bundling/") or _is_prose(rel):
            continue  # this file names the pattern itself; prose is not a build
        path = _PROJECT_ROOT / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in pattern.finditer(line):
                pinned_in.add(rel)
                if match.group(1) != expected:
                    offenders.append(f"{rel}:{lineno}: {match.group(0)}")

    assert not offenders, (
        f"{dist} pin drift — pyproject [dependency-groups] {group} says "
        f"{expected}, but:\n" + "\n".join(offenders)
    )
    unpinned = sorted(set(build_files) - pinned_in)
    assert not unpinned, (
        f"expected every build path to pin {dist}=={expected} inline; these "
        f"no longer do (stopped pinning, or moved?): {unpinned}"
    )


# --------------------------------------------------------------------------- #
# FIBR-0188 — the AppImage's launcher identity matches the window's
# --------------------------------------------------------------------------- #
def test_FIBR0188_appimage_desktop_basename_matches_the_apps_desktop_file_name():
    """A Wayland panel matches the window's app_id against a .desktop BASENAME.
    app.py sets that app_id via setDesktopFileName(); the AppImage build must write
    a .desktop of the same name, or the running window cannot be associated with
    its launcher and the panel shows a second icon."""
    root = Path(__file__).resolve().parents[3]
    app_py = (root / "src" / "finbreak" / "app.py").read_text(encoding="utf-8")
    match = re.search(r'setDesktopFileName\(\s*"([^"]+)"', app_py)
    assert match, "app.py no longer calls setDesktopFileName — app_id is unset"
    app_id = match.group(1)

    build = (root / "scripts" / "build-smoke.sh").read_text(encoding="utf-8")
    assert f'export APP_ID="{app_id}"' in build, (
        f"build-smoke.sh must export APP_ID={app_id} so the AppImage's .desktop "
        "basename equals the window's app_id (FIBR-0188)"
    )

    container = (root / "scripts" / "_build-smoke-in-container.sh").read_text(
        encoding="utf-8"
    )
    assert '"$APPDIR/$APP_ID.desktop"' in container, (
        "the AppImage .desktop must be named for APP_ID, not the versioned binary"
    )
    assert "Icon=$APP_ID" in container and '"$APPDIR/$APP_ID.png"' in container, (
        "appimagetool requires the bundled icon filename to match the Icon= key"
    )
    assert "StartupWMClass=$APP_WM_CLASS" in container, (
        "the X11 half of the association (WM_CLASS) is still missing"
    )


def test_FIBR0188_appimage_wm_class_matches_the_application_name():
    """X11 WM_CLASS comes from applicationName(), which is the bare "finbreak" —
    NOT the versioned binary name — and the RPM/deb launcher already says so."""
    root = Path(__file__).resolve().parents[3]
    app_py = (root / "src" / "finbreak" / "app.py").read_text(encoding="utf-8")
    match = re.search(r'setApplicationName\(\s*"([^"]+)"', app_py)
    assert match, "app.py no longer sets applicationName — WM_CLASS is undefined"
    wm_class = match.group(1)

    build = (root / "scripts" / "build-smoke.sh").read_text(encoding="utf-8")
    assert f'export APP_WM_CLASS="{wm_class}"' in build

    obs = (
        root / "packaging" / "obs" / "io.github.milnet01.finbreak.desktop"
    ).read_text(encoding="utf-8")
    assert f"StartupWMClass={wm_class}" in obs, (
        "the AppImage and the RPM/deb launchers must claim the same WM_CLASS"
    )


def test_FIBR0132_windowed_build_still_emits_a_sentinel(monkeypatch, tmp_path):
    """`--self-test` has an observable result even with no console.

    PyInstaller's `--windowed` sets `sys.stdout` to None on Windows, and
    `print(..., file=None)` is a SILENT NO-OP -- so the shipped .exe emitted
    neither `FINBREAK_SELFTEST_OK` nor `FINBREAK_SELFTEST_FAIL: <stack>`,
    including the failing-stack token that is the whole reason FAIL carries a
    prefix. A user running the documented diagnostic on a broken install got an
    exit code and nothing else.

    The clean-room was fixed by giving the BUILD an env var (FIBR-0132); this
    covers the user, who has none.
    """
    import finbreak.__main__ as main_mod

    out_dir = tmp_path / "fallback"
    out_dir.mkdir()
    monkeypatch.setattr(main_mod.tempfile, "gettempdir", lambda: str(out_dir))
    monkeypatch.delenv("FINBREAK_SELFTEST_OUT", raising=False)
    monkeypatch.setattr(main_mod.sys, "argv", ["finbreak", "--self-test"])
    monkeypatch.setattr(main_mod.sys, "stdout", None)

    rc = main_mod.main()

    sentinel = out_dir / "finbreak-selftest.txt"
    assert sentinel.exists(), "a windowed build must still record its sentinel"
    assert sentinel.read_text(encoding="utf-8").strip() == "FINBREAK_SELFTEST_OK"
    assert rc == 0


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX symlink guard")
def test_FIBR0392_self_test_fallback_does_not_write_through_a_symlink(
    qapp, monkeypatch, tmp_path
):
    """FIBR-0392 finding 10: the no-console fallback file has a fixed name in a
    shared temp dir. A symlink planted there must not redirect the write; the
    sentinel goes to a fresh file beside it instead."""
    import finbreak.__main__ as main_mod

    out_dir = tmp_path / "shared-tmp"
    out_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    (out_dir / "finbreak-selftest.txt").symlink_to(victim)
    monkeypatch.setattr(main_mod.tempfile, "gettempdir", lambda: str(out_dir))
    monkeypatch.delenv("FINBREAK_SELFTEST_OUT", raising=False)
    monkeypatch.setattr(main_mod.sys, "argv", ["finbreak", "--self-test"])
    monkeypatch.setattr(main_mod.sys, "stdout", None)

    rc = main_mod.main()

    assert victim.read_text(encoding="utf-8") == "precious"
    written = [p for p in out_dir.glob("finbreak-selftest-*.txt") if not p.is_symlink()]
    assert len(written) == 1
    assert written[0].read_text(encoding="utf-8").strip() == "FINBREAK_SELFTEST_OK"
    assert rc == 0


def test_FIBR0132_run_self_test_falls_back_to_stderr_when_stdout_is_none(
    qapp, monkeypatch
):
    """The backstop for any caller that reaches `run_self_test` directly."""
    import io

    from finbreak import _selftest

    err = io.StringIO()
    monkeypatch.setattr(_selftest.sys, "stdout", None)
    monkeypatch.setattr(_selftest.sys, "stderr", err)

    assert _selftest.run_self_test() == 0
    assert err.getvalue().strip() == "FINBREAK_SELFTEST_OK"


@pytest.mark.features
def test_FIBR0326_selftest_covers_cryptography(qapp, monkeypatch):
    """`cryptography` guards every vault unlock and had no check of its own.

    It is a promoted runtime dependency used directly by `keywrap` (AES-GCM,
    the key envelope) and `update_key` (Ed25519, the release signature). It
    loads in the bundle today only because `pdfminer` imports it at module
    scope, pulled in transitively by the pdfplumber check. If pdfminer ever
    defers that import, the OK sentinel goes green on a bundle that cannot
    open any v2 vault — the FIBR-0259 shape exactly: a check list that covers
    the neighbours and misses the one thing the app cannot start without.

    Guards both halves, like the qtnetwork leg above: that `cryptography` is
    IN the ordered list at all, and that its failure is reported under that
    name.
    """
    from finbreak import _selftest

    assert "cryptography" in _selftest.CHECK_NAMES, (
        "cryptography must be in the self-test's check list — it is what "
        "unwraps the vault's data key, and a bundle without it opens nothing"
    )

    monkeypatch.setattr(_selftest, "_check_qt", lambda: None)

    def _boom() -> None:
        raise ImportError("no module named cryptography.hazmat.bindings._rust")

    monkeypatch.setattr(_selftest, "_check_cryptography", _boom)

    out = io.StringIO()
    rc = _selftest.run_self_test(out)

    assert rc != 0, "a missing cryptography must exit non-zero"
    assert out.getvalue().splitlines() == ["FINBREAK_SELFTEST_FAIL: cryptography"], (
        f"expected the cryptography FAIL line only; got:\n{out.getvalue()}"
    )


@pytest.mark.features
def test_FIBR0326_the_cryptography_check_passes_on_a_working_stack():
    """The baseline: on a healthy install the check must be silent. Without
    this, the two falsification legs below could pass against a check that
    always raises."""
    from finbreak import _selftest

    _selftest._check_cryptography()


@pytest.mark.features
def test_FIBR0326_the_cryptography_check_fails_on_a_broken_aes_gcm(monkeypatch):
    """The check must EXERCISE the primitive, not merely import the package —
    a check that cannot fail is the thing this item is about. `keywrap` unwraps
    the vault's data key with AES-GCM, so a round trip that does not round-trip
    must be reported rather than passed over."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from finbreak import _selftest

    monkeypatch.setattr(AESGCM, "decrypt", lambda *a, **k: b"not the plaintext")

    with pytest.raises(RuntimeError, match="round-trip"):
        _selftest._check_cryptography()


@pytest.mark.features
def test_FIBR0326_the_cryptography_check_fails_on_a_broken_ed25519(monkeypatch):
    """The other half: `update_key` verifies the release signature with
    Ed25519, so a verify that accepts a bad signature — or a sign that produces
    one — must reach the sentinel."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from finbreak import _selftest

    # Substituted where the check RESOLVES the name — it imports lazily inside
    # the function. Patching an attribute on Ed25519PrivateKey itself does
    # nothing: it is Rust-backed, and `generate()` hands back a concrete type
    # whose `sign` is not the one that would have been replaced (measured — the
    # first draft of this leg passed a bad signature straight through).
    real = Ed25519PrivateKey.generate()

    class _BadSigner:
        @staticmethod
        def generate():
            return _BadSigner()

        def public_key(self):
            return real.public_key()

        def sign(self, data):
            return b"\x00" * 64

    monkeypatch.setattr(
        "cryptography.hazmat.primitives.asymmetric.ed25519.Ed25519PrivateKey",
        _BadSigner,
    )

    with pytest.raises(InvalidSignature):
        _selftest._check_cryptography()


# --------------------------------------------------------------------------- #
# FIBR-0208 — the bundle must not carry half of the libxkbcommon pair
# --------------------------------------------------------------------------- #
def _apt_install_command(script: str) -> str:
    """The text of every `apt-get install` command in *script*, comments excluded.

    The scan starts at the command itself and follows its backslash
    continuations, so a package merely NAMED in a nearby comment is not read as
    an installed package. Both guards below turn on that distinction: the freeze
    script names `libxkbcommon0` in a comment precisely to say it must not be
    installed.
    """
    lines = script.splitlines()
    starts = [
        i
        for i, line in enumerate(lines)
        if "apt-get install" in line and not line.lstrip().startswith("#")
    ]
    assert starts, "no apt-get install command in this script"
    collected: list[str] = []
    for start in starts:
        for line in lines[start:]:
            collected.append(line)
            if not line.rstrip().endswith("\\"):
                break
    return " ".join(collected)


def test_FIBR0208_the_freeze_container_does_not_provide_libxkbcommon():
    """Qt's xcb platform plugin needs libxkbcommon.so.0 AND libxkbcommon-x11.so.0.
    They are one upstream project, released together, and are only guaranteed to
    work as a matched pair. Nothing bundles the -x11 half, so letting PyInstaller
    collect the base half links the host's current -x11 against the build
    container's older libxkbcommon — which segfaults inside libxkbcommon on the
    first keystroke (measured on 0.1.19 and again on 0.1.23).

    PyInstaller collects what it can SEE, so the control is the container's
    package list: the library must not be installed there at all.
    """
    script = (_PROJECT_ROOT / "scripts" / "_build-smoke-in-container.sh").read_text(
        encoding="utf-8"
    )
    installed = _apt_install_command(script)
    # Precondition: this really is the freeze container's install command. Without
    # it an empty or mis-parsed string would satisfy the assertion below while
    # proving nothing.
    assert "libgl1" in installed and "libharfbuzz0b" in installed, (
        "this guard is no longer reading the freeze container's apt-get install "
        "command, so its assertion proves nothing"
    )
    assert "libxkbcommon" not in installed, (
        "the freeze container installs libxkbcommon again, so PyInstaller will "
        "bundle it and FIBR-0208's segfault returns. The host must supply both "
        "halves of the pair — see the comment above that install command."
    )


def test_FIBR0208_the_clean_room_supplies_libxkbcommon_from_the_host():
    """The other half of the same fix. Once the freeze stops bundling it, QtGui
    cannot load without the host providing it — even under QT_QPA_PLATFORM=
    offscreen, which is how the clean-room runs --self-test. So the clean-room
    baseline has to install it, exactly as it already does for libGL/libEGL, or
    the INV-3 proof fails for a reason that has nothing to do with the bundle.
    """
    script = (_PROJECT_ROOT / "scripts" / "build-smoke.sh").read_text(encoding="utf-8")
    baseline = _apt_install_command(script)
    # Precondition: the baseline is the libGL/libEGL line, not something else.
    assert "libgl1" in baseline and "libegl1" in baseline, (
        "this guard is no longer reading the clean-room baseline, so its "
        "assertion proves nothing"
    )
    assert "libxkbcommon0" in baseline, (
        "the clean-room no longer installs libxkbcommon, so the INV-3 self-test "
        "will fail to load QtGui now that the freeze does not bundle it "
        "(FIBR-0208)"
    )


# --------------------------------------------------------------------------- #
# FIBR-0392 (2026-09-27 audit, code lane 12) — the self-test proves TLS loads.
# --------------------------------------------------------------------------- #
@pytest.mark.features
def test_FIBR0392_tls_is_checked_and_reported_by_name(qapp, monkeypatch):
    """`app.py` imports `update_fetch`, which imports `ssl` and `certifi` at
    module scope, so a bundle missing libssl or certifi's cacert.pem dies at
    launch -- and the self-test had no leg for either, so it printed OK (the
    FIBR-0259 shape)."""
    from finbreak import _selftest

    assert "tls" in _selftest.CHECK_NAMES
    monkeypatch.setattr(_selftest, "_check_qt", lambda: None)

    def _boom() -> None:
        raise ImportError("no module named _ssl")

    monkeypatch.setattr(_selftest, "_check_tls", _boom)
    out = io.StringIO()
    assert _selftest.run_self_test(out) != 0
    assert out.getvalue().splitlines() == ["FINBREAK_SELFTEST_FAIL: tls"]


@pytest.mark.features
def test_FIBR0392_the_tls_check_passes_on_a_working_stack():
    from finbreak import _selftest

    _selftest._check_tls()


@pytest.mark.features
def test_FIBR0392_the_tls_check_fails_without_the_bundled_ca_set(monkeypatch, tmp_path):
    """The check must LOAD the CA set the updater verifies against, not merely
    import the modules: a bundle whose cacert.pem was dropped imports fine."""
    import certifi

    from finbreak import _selftest

    monkeypatch.setattr(certifi, "where", lambda: str(tmp_path / "missing.pem"))
    # OSError covers FileNotFoundError and ssl.SSLError alike; an
    # AttributeError (no check at all) must NOT satisfy this.
    with pytest.raises(OSError):
        _selftest._check_tls()


def test_FIBR0399_a_cached_appimagetool_is_rechecked_on_every_use():
    """FIBR-0399: the checksum ran only on a fresh download, so a tool poisoned
    in the cache persisted into every later release — the hazard the script's
    own comment names."""
    text = (_PROJECT_ROOT / "scripts/_build-smoke-in-container.sh").read_text(
        encoding="utf-8"
    )
    download = text.index('if [ ! -x "$TOOL" ]; then')
    close = text.index("\nfi\n", download)
    after = text[close : text.index("-- assembling AppDir --")]
    assert '$TOOL" | sha256sum -c' in after, (
        "the cached $TOOL must be checked after the download block, on every run"
    )


def test_FIBR0399_a_failed_clean_room_image_build_shows_its_output():
    """FIBR-0399: the clean-room image build sent its output to /dev/null, so a
    failure exited with nothing to read."""
    text = (_PROJECT_ROOT / "scripts/build-smoke.sh").read_text(encoding="utf-8")
    joined = re.sub(r"\\\s*\n\s*", " ", text)
    marker = '"$RUNNER" build -t "$CLEANROOM_IMAGE"'
    build = next(line for line in joined.splitlines() if marker in line)
    assert ">/dev/null" not in build, build


# --------------------------------------------------------------------------- #
# FIBR-0495 — the build container sees tracked files only                      #
# --------------------------------------------------------------------------- #
_EXPORT = _PROJECT_ROOT / "scripts" / "_export-tracked-tree.sh"
# A sandbox git must not inherit the user's config (FIBR-0306).
_HERMETIC_GIT = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def _git_env() -> dict[str, str]:
    """The environment for a sandbox: the outer repository cannot be reached."""
    kept = {k: v for k, v in os.environ.items() if k not in REPO_LOCATING_GIT}
    return {**kept, **_HERMETIC_GIT}


def _sandbox_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env=_git_env(),
    )


@pytest.mark.features
def test_FIBR0510_a_sandbox_leaves_the_repository_a_hook_names_alone(
    tmp_path, monkeypatch
):
    """A git hook exports GIT_DIR, which would send the sandbox's commits there."""
    outer, sandbox = tmp_path / "outer", tmp_path / "sandbox"
    outer.mkdir()
    sandbox.mkdir()
    _sandbox_git(outer, "init", "-q")
    before = sorted(p.name for p in (outer / ".git").rglob("*"))
    monkeypatch.setenv("GIT_DIR", str(outer / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(outer / ".git" / "index"))
    (sandbox / "a.txt").write_text("a\n", encoding="utf-8")

    _sandbox_git(sandbox, "init", "-q")
    _sandbox_git(sandbox, "add", ".")

    assert sorted(p.name for p in (outer / ".git").rglob("*")) == before
    assert (sandbox / ".git").is_dir()


@pytest.mark.features
@posix_only
def test_FIBR0495_the_export_holds_tracked_files_only(tmp_path):
    """The build container runs third-party code with network access, and
    PyInstaller's --add-data copies whole directories into the AppImage. So
    what the container is given must be what git tracks: never the signing key
    under release/, a local vault under the bundled data directory, or a file
    nobody committed."""
    repo = tmp_path / "repo"
    data = repo / "src" / "finbreak" / "data"
    data.mkdir(parents=True)
    (repo / "release").mkdir()
    (repo / ".gitignore").write_text("release/\n*.db\n", encoding="utf-8")
    (data / "tracked.txt").write_text("ships\n", encoding="utf-8")
    (repo / "gone.txt").write_text("deleted after commit\n", encoding="utf-8")
    # A tracked link to nothing is still a tracked file.
    (repo / "dangling").symlink_to("nowhere")
    _sandbox_git(repo, "init", "-q")
    _sandbox_git(repo, "add", ".")
    _sandbox_git(
        repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"
    )
    (repo / "gone.txt").unlink()
    (data / "tracked.txt").write_text("edited, not committed\n", encoding="utf-8")
    (repo / "release" / "signing.key").write_text("secret\n", encoding="utf-8")
    (data / "vault.db").write_text("ignored\n", encoding="utf-8")
    (data / "untracked.txt").write_text("never added\n", encoding="utf-8")

    dest = tmp_path / "export"
    dest.mkdir()
    result = subprocess.run(
        ["bash", str(_EXPORT), str(repo), str(dest)],
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr

    got = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
    assert got == [".gitignore", "src/finbreak/data/tracked.txt"], got
    link = dest / "dangling"
    assert link.is_symlink() and os.readlink(link) == "nowhere", "link not exported"
    # The working-tree copy, so a smoke run tests uncommitted edits.
    tracked = dest / "src" / "finbreak" / "data" / "tracked.txt"
    assert tracked.read_text(encoding="utf-8") == "edited, not committed\n"


@pytest.mark.features
@pytest.mark.parametrize(
    "args",
    [[], ["repo"], ["repo", "out", "extra"], ["repo", "missing"], ["repo", "a-file"]],
    ids=["none", "one", "three", "no-such-dest", "dest-is-a-file"],
)
@posix_only
def test_FIBR0495_the_export_refuses_a_bad_call_with_exit_2(tmp_path, args):
    """A caller's mistake is told apart from a failed copy, and nothing runs."""
    (tmp_path / "repo").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "a-file").write_text("x\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", str(_EXPORT), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=60,
    )
    assert result.returncode == 2, (result.returncode, result.stderr)
    assert list((tmp_path / "out").iterdir()) == []


@pytest.mark.features
@posix_only
def test_FIBR0508_a_relative_destination_is_the_callers(tmp_path):
    """It passed the directory check, then was looked up inside the repo."""
    repo = tmp_path / "repo"
    (repo / "out").mkdir(parents=True)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _sandbox_git(repo, "init", "-q")
    _sandbox_git(repo, "add", ".")
    (tmp_path / "out").mkdir()
    subprocess.run(
        ["bash", str(_EXPORT), "repo", "out"],
        cwd=tmp_path,
        check=True,
        env=_git_env(),
        timeout=60,
    )
    assert (tmp_path / "out" / "a.txt").is_file()
    assert list((repo / "out").iterdir()) == []


@pytest.mark.features
@posix_only
def test_FIBR0508_the_build_containers_copy_is_readable_and_never_piles_up(tmp_path):
    """build-smoke.sh, EXECUTED with a `podman` that records the /src folder and
    fails. The copy was 0700, unreadable to a container root mapped to another
    user, and one left by a killed run stayed for good."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for name in ("build-smoke.sh", "_export-tracked-tree.sh", "_tracked-files.sh"):
        source = _PROJECT_ROOT / "scripts" / name
        (repo / "scripts" / name).write_bytes(source.read_bytes())
        (repo / "scripts" / name).chmod(0o755)
    private = repo / "private.txt"
    private.write_text("x\n", encoding="utf-8")
    private.chmod(0o600)
    _sandbox_git(repo, "init", "-q")
    _sandbox_git(repo, "add", ".")
    old, fresh = (repo / "build" / f"smoke-src.{n}" for n in ("killed", "running"))
    for left in (old, fresh):
        left.mkdir(parents=True)
    two_days_ago = time.time() - 2 * 86400
    os.utime(old, (two_days_ago, two_days_ago))
    seen = tmp_path / "seen"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "podman").write_text(
        "#!/bin/bash\n"
        'for arg in "$@"; do\n'
        '  case "$arg" in *:/src:ro) src="${arg%:/src:ro}" ;; esac\ndone\n'
        f'stat -c %a "$src" "$src/private.txt" > "{seen}"\n'
        f'printf "%s\\n" "$@" | grep "^VERSION=" >> "{seen}"\nexit 7\n',
        encoding="utf-8",
    )
    (stubs / "podman").chmod(0o755)

    result = subprocess.run(
        [str(repo / "scripts" / "build-smoke.sh")],
        env={
            **_git_env(),
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "VERSION": "9.9.9",  # a caller's, which must not switch to release mode
        },
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 7, result.stderr
    assert seen.read_text(encoding="utf-8").split() == ["755", "644", "VERSION="]
    assert [p.name for p in (repo / "build").iterdir()] == ["smoke-src.running"], (
        "only another run's recent copy stays"
    )


@pytest.mark.features
def test_FIBR0495_build_smoke_mounts_the_export_not_the_working_tree():
    """The helper protects nothing unless the build container is handed its
    output, so the working tree must not be bind-mounted at /src."""
    text = (_PROJECT_ROOT / "scripts" / "build-smoke.sh").read_text(encoding="utf-8")
    mounts = re.findall(r'-v "([^"]+)":/src\b', text)
    # Precondition: this is still reading the build container's one /src mount.
    assert len(mounts) == 1, mounts
    assert mounts == ["$SRC_EXPORT"], f"/src is not the exported copy: {mounts}"
    assert '_export-tracked-tree.sh" "$ROOT" "$SRC_EXPORT"' in text, (
        "build-smoke.sh does not export the tracked tree into the folder it mounts"
    )


@pytest.mark.features
def test_FIBR0473_selftest_checks_the_translations_travelled(
    qapp, monkeypatch, tmp_path
):
    """Every bundle runs ``--self-test``, so this is what proves the catalogs and
    Qt's own ``qtbase_*.qm`` reach the AppImage, onedir and OBS builds. A bundle
    with no catalog at all is the likeliest failure, and must not pass vacuously."""
    from finbreak import _selftest
    from finbreak.ui import language

    assert "translations" in _selftest.CHECK_NAMES
    _selftest._check_translations()  # the real tree passes

    monkeypatch.setattr(language, "CATALOG_DIR", tmp_path)
    with pytest.raises(RuntimeError, match="no translation catalog"):
        _selftest._check_translations()

    (tmp_path / "finbreak_es.qm").write_bytes(b"")
    with pytest.raises(RuntimeError, match="finbreak_es.qm"):
        _selftest._check_translations()


@pytest.mark.features
def test_FIBR0473_selftest_fails_without_qts_own_catalogs(qapp, monkeypatch):
    from finbreak import _selftest
    from finbreak.ui import language

    monkeypatch.setattr(language, "load_qtbase", lambda translator, lang: False)
    with pytest.raises(RuntimeError, match="qtbase"):
        _selftest._check_translations()
