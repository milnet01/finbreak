"""FIBR-0054 optional in-app auto-update — conformance tests.

See ``spec.md`` in this directory. Pure service/version/asset/installer legs need
no ``qtbot``; the dialog + shell legs use it. No network (injected fake fetcher),
no real signing key (a throwaway test key is monkeypatched in).
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import cast

import pytest
import shiboken6
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from conftest import posix_only
from finbreak.errors import (
    FinbreakError,
    UpdateDownloadError,
    UpdateError,
    UpdateVerificationError,
)
from finbreak.services import update, update_fetch, update_installer, update_key
from finbreak.services.update import (
    UpdateInfo,
    UpdateService,
    _parse_version,
    _select_assets,
    _version_gt,
)
from finbreak.services.update_installer import (
    AppImageInstaller,
    Installer,
    WindowsInstaller,
    _powershell_path,
    _ps_single_quote,
    _relaunch_command,
    _relaunch_env,
    _windows_relaunch_command,
    _windows_relaunch_env,
    detect_installer,
    is_update_supported,
)

# The Linux/Windows release-asset suffixes, sourced from the installers so a
# suffix change follows through (FIBR-0131 D2).
_LINUX_SUFFIX = AppImageInstaller(Path("/x")).asset_suffix()
_WINDOWS_SUFFIX = WindowsInstaller(Path("/x")).asset_suffix()


# --------------------------------------------------------------------------- #
# Fakes shared by the UpdateService legs (no network, no real key)
# --------------------------------------------------------------------------- #
class _FakeFetcher:
    """Stands in for the ``update_fetch`` module: hands back a canned release
    dict and writes canned bytes per URL. Records fetch calls so INV-1 can assert
    the disabled service never phones home."""

    def __init__(
        self,
        release=None,
        blobs=None,
        fetch_error=None,
        releases=None,
        releases_error=None,
    ):
        self.release = release
        self.blobs = blobs or {}
        self.fetch_error = fetch_error
        self.fetch_calls = 0
        self.dests: dict[str, Path] = {}  # url -> the temp it was written to
        # The FIBR-0152 notes-accumulation page. Left empty by default, so every
        # pre-existing test still exercises the single-body fallback.
        self.releases = releases
        self.releases_error = releases_error
        self.releases_calls = 0

    def fetch_latest_release(self, owner, repo, *, timeout, max_bytes):
        self.fetch_calls += 1
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.release

    def fetch_releases(self, owner, repo, *, timeout, max_bytes):
        self.releases_calls += 1
        if self.releases_error is not None:
            raise self.releases_error
        return list(self.releases or [])

    def download(self, url, dest, *, max_bytes, timeout, on_progress=None):
        from pathlib import Path

        self.dests[url] = Path(dest)
        blob = self.blobs[url]
        Path(dest).write_bytes(blob)
        if on_progress is not None:  # one whole-file report (FIBR-0108)
            on_progress(len(blob), len(blob))


def _release(tag: str) -> dict:
    version = tag[1:] if tag[:1] in ("v", "V") else tag
    app = f"finbreak-{version}-x86_64.AppImage"
    return {
        "tag_name": tag,
        "html_url": f"https://github.com/milnet01/finbreak/releases/tag/{tag}",
        "body": f"### Fixed\n- release notes for {tag}",
        "assets": [
            {"name": app, "browser_download_url": f"https://dl/{app}"},
            {"name": app + ".sig", "browser_download_url": f"https://dl/{app}.sig"},
            *_manifest_assets(),
        ],
    }


def _service(tmp_path, *, installer=None, fetcher=None, current="0.1.0"):
    # check_for_update now short-circuits to None with no installer (FIBR-0131
    # INV-2), and sources the asset suffix from it — so a check-path service needs
    # one. Default to an AppImageInstaller (its asset_suffix drives the picker); a
    # test wanting the no-installer path passes installer=_NO_INSTALLER.
    if installer is None:
        installer = AppImageInstaller(tmp_path / "app.AppImage")
    return UpdateService(
        tmp_path / "window.ini",
        None if installer is _NO_INSTALLER else installer,
        fetcher=fetcher,
        current_version=current,
    )


# Sentinel: pass installer=_NO_INSTALLER to _service to build a service whose
# installer really is None (the inert-platform path), distinct from the default.
_NO_INSTALLER = object()


# --------------------------------------------------------------------------- #
# D13 — version grammar + comparison (fail-safe, dependency-free)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text, expected",
    [
        ("0.1.0", (0, 1, 0)),
        ("v0.1.0", (0, 1, 0)),  # leading v stripped
        ("V2.3", (2, 3)),  # leading V stripped
        ("1", (1,)),
        ("10.20.30", (10, 20, 30)),
    ],
)
def test_INV3_parse_version_accepts_well_formed(text, expected):
    assert _parse_version(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",  # empty
        "v",  # just the prefix
        "latest",  # a word
        "v1.2-rc1",  # pre-release suffix
        "1_0.0",  # underscore — int() would accept, isdigit does not
        " 1.0",  # leading space
        "+1.0",  # sign
        "1..0",  # empty middle segment
        "1.0.",  # trailing dot -> empty segment
        "1.0.0-beta",  # suffix
        "١.0",  # arabic-indic digit -> isascii() rejects
    ],
)
def test_INV3_parse_version_rejects_malformed(text):
    assert _parse_version(text) is None


def test_INV3_version_gt_strictly_greater():
    assert _version_gt((0, 1, 1), (0, 1, 0)) is True
    assert _version_gt((1, 0, 0), (0, 9, 9)) is True


def test_INV3_version_gt_not_for_equal_or_older():
    assert _version_gt((0, 1, 0), (0, 1, 0)) is False
    assert _version_gt((0, 1, 0), (0, 1, 1)) is False


def test_INV3_version_gt_zero_pads_shorter_tuple():
    # (0, 1) and (0, 1, 0) are EQUAL after zero-padding — neither is greater.
    assert _version_gt((0, 1), (0, 1, 0)) is False
    assert _version_gt((0, 1, 0), (0, 1)) is False
    assert _version_gt((0, 1, 1), (0, 1)) is True


# --------------------------------------------------------------------------- #
# D14 — asset-selection predicate
# --------------------------------------------------------------------------- #


def _asset(name: str, url: str | None = None) -> dict:
    return {"name": name, "browser_download_url": url or f"https://dl/{name}"}


def test_INV3_select_assets_picks_appimage_and_matching_sig():
    assets = [
        _asset("finbreak-0.1.0-x86_64.AppImage"),
        _asset("finbreak-0.1.0-x86_64.AppImage.sig"),
        _asset("some-other-file.txt"),
    ]
    result = _select_assets(assets, _LINUX_SUFFIX)
    assert result == (
        "https://dl/finbreak-0.1.0-x86_64.AppImage",
        "https://dl/finbreak-0.1.0-x86_64.AppImage.sig",
    )


def test_INV3_select_assets_none_when_sig_absent():
    assets = [_asset("finbreak-0.1.0-x86_64.AppImage")]
    assert _select_assets(assets, _LINUX_SUFFIX) is None


def test_INV3_select_assets_none_when_appimage_absent():
    assets = [_asset("finbreak-0.1.0-x86_64.AppImage.sig")]
    assert _select_assets(assets, _LINUX_SUFFIX) is None


def test_INV3_select_assets_none_when_two_appimages_match():
    assets = [
        _asset("finbreak-0.1.0-x86_64.AppImage"),
        _asset("finbreak-0.1.0-x86_64.AppImage.sig"),
        _asset("finbreak-0.2.0-x86_64.AppImage"),
        _asset("finbreak-0.2.0-x86_64.AppImage.sig"),
    ]
    assert _select_assets(assets, _LINUX_SUFFIX) is None


def test_INV3_select_assets_none_on_empty():
    assert _select_assets([], _LINUX_SUFFIX) is None


# --------------------------------------------------------------------------- #
# FIBR-0131 INV-2 — the asset-picker is installer-driven (platform-aware)
# --------------------------------------------------------------------------- #
def test_FIBR0131_asset_suffix_per_platform():
    assert AppImageInstaller(Path("/x")).asset_suffix() == "-x86_64.AppImage"
    assert WindowsInstaller(Path("/x")).asset_suffix() == "-x86_64.exe"


def test_FIBR0131_select_assets_picks_per_suffix_when_both_present():
    # A release that carries BOTH the AppImage and the .exe (+ each .sig): the
    # Windows suffix picks the .exe pair, the Linux suffix picks the AppImage pair.
    assets = [
        _asset("finbreak-0.2.0-x86_64.AppImage"),
        _asset("finbreak-0.2.0-x86_64.AppImage.sig"),
        _asset("finbreak-0.2.0-x86_64.exe"),
        _asset("finbreak-0.2.0-x86_64.exe.sig"),
    ]
    assert _select_assets(assets, _WINDOWS_SUFFIX) == (
        "https://dl/finbreak-0.2.0-x86_64.exe",
        "https://dl/finbreak-0.2.0-x86_64.exe.sig",
    )
    assert _select_assets(assets, _LINUX_SUFFIX) == (
        "https://dl/finbreak-0.2.0-x86_64.AppImage",
        "https://dl/finbreak-0.2.0-x86_64.AppImage.sig",
    )


def test_FIBR0131_select_assets_exe_none_when_exe_sig_absent():
    # The .exe asset present but its .sig missing -> None (fail safe): the exact
    # v0.1.9 state (finbreak-0.1.9-x86_64.exe attached, no .exe.sig) must NOT offer.
    assets = [
        _asset("finbreak-0.1.9-x86_64.exe"),
        _asset("finbreak-0.1.9-x86_64.AppImage"),
        _asset("finbreak-0.1.9-x86_64.AppImage.sig"),
    ]
    assert _select_assets(assets, _WINDOWS_SUFFIX) is None


# --------------------------------------------------------------------------- #
# INV-4 — the signature gate: the placeholder key + the error taxonomy
# --------------------------------------------------------------------------- #
def test_INV4_update_verification_error_is_a_finbreak_error():
    assert issubclass(UpdateVerificationError, FinbreakError)


def test_INV4_public_key_loads_an_ed25519_key():
    key = update_key.public_key()
    assert isinstance(key, Ed25519PublicKey)


def test_INV4_a_signature_from_another_key_does_not_verify():
    """The committed release key refuses a signature made by any other key (fail
    closed). That it accepts its own releases is INV-15's historical check."""
    from cryptography.exceptions import InvalidSignature

    priv = Ed25519PrivateKey.generate()
    sig = priv.sign(b"finbreak-0.1.0")
    with pytest.raises(InvalidSignature):
        update_key.public_key().verify(sig, b"finbreak-0.1.0")


# --------------------------------------------------------------------------- #
# INV-7 / INV-5 / INV-6 — the AppImage installer (platform seam, D6/D8)
# --------------------------------------------------------------------------- #
def test_INV7_no_appimage_env_means_feature_inert(monkeypatch):
    monkeypatch.delenv("APPIMAGE", raising=False)
    assert detect_installer() is None
    assert is_update_supported() is False


def test_INV7_appimage_env_pointing_at_missing_file_is_inert(monkeypatch, tmp_path):
    monkeypatch.setenv("APPIMAGE", str(tmp_path / "does-not-exist.AppImage"))
    assert detect_installer() is None
    assert is_update_supported() is False


def _as_running_appimage(monkeypatch, tmp_path) -> Path:
    """The environment a real finbreak AppImage runs in, as measured on
    dist/finbreak-0.1.9-x86_64.AppImage (2026-09-29): the runtime sets
    ``APPIMAGE`` to the image and ``APPDIR`` to its mount, and the frozen onefile
    runs from ``$APPDIR/usr/bin/``. Returns the image path."""
    appimage = tmp_path / "finbreak-0.1.0-x86_64.AppImage"
    appimage.write_bytes(b"OLD-APP")
    mount = tmp_path / ".mount_finbreXYZ"
    (mount / "usr" / "bin").mkdir(parents=True)
    binary = mount / "usr" / "bin" / "finbreak-0.1.0"
    binary.write_bytes(b"frozen")
    monkeypatch.setenv("APPIMAGE", str(appimage))
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(binary))
    return appimage


@posix_only
def test_an_inherited_appimage_variable_does_not_arm_the_updater(monkeypatch, tmp_path):
    """Full audit 2026-09-27 row 39 (code lane 12) — a finbreak that is NOT an
    AppImage (the rpm/deb package, ``python -m finbreak``) started from inside
    ANOTHER AppImage — a terminal, an IDE, a launcher — inherits that app's
    ``APPIMAGE``, which names a real file. The updater then took it for its own
    and an "Update now" would ``os.replace`` the other application's binary.

    Two legs, one per way the process can fail to be the image: not frozen at
    all, and frozen but running from outside the image's mount."""
    other = _as_running_appimage(monkeypatch, tmp_path)

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert detect_installer() is None, f"a source run adopted {other}"
    assert is_update_supported() is False

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/usr/bin/finbreak")  # the rpm build
    assert detect_installer() is None, f"a packaged build adopted {other}"


@posix_only
def test_INV7_real_appimage_env_yields_installer(monkeypatch, tmp_path):
    appimage = _as_running_appimage(monkeypatch, tmp_path)
    installer = detect_installer()
    assert isinstance(installer, AppImageInstaller)
    assert installer.target_path() == appimage
    assert installer.can_self_update() is True
    assert is_update_supported() is True


def _capture_relaunch(monkeypatch) -> dict:
    """Stub the detached relaunch (``subprocess.Popen``) + the hard exit
    (``os._exit``) so ``apply()``'s post-swap steps are observable without
    spawning a process or killing pytest. Records call order + the Popen args."""
    record: dict = {"order": []}

    def fake_popen(argv, **kwargs):
        record["argv"] = argv
        record["kwargs"] = kwargs
        record["order"].append("relaunch")
        return object()

    def fake_exit(code):
        record["exit_code"] = code
        record["order"].append("exit")

    monkeypatch.setattr(update_installer.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(os, "_exit", fake_exit)
    # Default: logless + hermetic — no write to the real per-user data dir. The
    # dedicated logging test overrides this with a tmp path.
    monkeypatch.setattr(update_installer, "_relaunch_log_path", lambda: None)
    return record


@posix_only
def test_INV5_apply_swaps_bytes_and_marks_executable(monkeypatch, tmp_path):
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "finbreak-update-xyz.AppImage"
    new_file.write_bytes(b"NEW-APP")
    _capture_relaunch(monkeypatch)

    AppImageInstaller(appimage).apply(new_file, lambda: None)

    assert appimage.read_bytes() == b"NEW-APP"
    assert os.stat(appimage).st_mode & 0o111  # executable
    assert not new_file.exists()  # moved, not copied


@posix_only
def test_INV6_key_wiped_after_replace_before_relaunch(monkeypatch, tmp_path):
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    record = _capture_relaunch(monkeypatch)

    AppImageInstaller(appimage).apply(new_file, lambda: record["order"].append("wipe"))

    # wipe strictly between the replace and the relaunch, then the hard exit.
    assert record["order"] == ["wipe", "relaunch", "exit"]
    assert appimage.read_bytes() == b"NEW-APP"  # the replace happened first


@posix_only
def test_relaunch_is_detached_new_session_with_pyinstaller_reset(monkeypatch, tmp_path):
    # The relaunch spawns a DETACHED WAITER (in a NEW SESSION) that blocks until
    # this process has fully exited, then execs the swapped $APPIMAGE with a reset
    # PyInstaller environment + the AppImage markers dropped, so the new onefile
    # re-extracts cleanly instead of dying as a "worker subprocess" against the
    # still-mounted old image (the closed-but-didn't-reopen bug).
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    for stale in ("APPDIR", "APPIMAGE", "ARGV0"):
        monkeypatch.setenv(stale, "/old/mount/value")
    monkeypatch.setenv("HOME", "/home/keep")  # an unrelated var must pass through
    record = _capture_relaunch(monkeypatch)

    AppImageInstaller(appimage).apply(new_file, lambda: None)

    # A /bin/sh waiter, not the image directly — the script waits on THIS pid then
    # execs the swapped image (asserted in detail by the pure _relaunch_command test).
    argv = record["argv"]
    assert argv[:2] == ["/bin/sh", "-c"]
    # The image path is an ARGV positional, not text in the script (FIBR-0327).
    assert f"kill -0 {os.getpid()}" in argv[2]
    assert argv[3:] == ["sh", str(appimage)]
    kwargs = record["kwargs"]
    assert kwargs["start_new_session"] is True  # survives this process's exit
    env = kwargs["env"]
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"  # official restart signal
    assert "APPDIR" not in env and "APPIMAGE" not in env and "ARGV0" not in env
    assert env["HOME"] == "/home/keep"  # unrelated vars are preserved
    assert record["exit_code"] == 0  # hard-exit this process after spawning


def test_relaunch_env_restores_leaked_loader_path_from_orig(monkeypatch):
    # The frozen onefile app runs with LD_LIBRARY_PATH pointing at its private _MEI
    # bundle dir; inherited by the /bin/sh waiter, the SYSTEM shell then loads the
    # app's bundled libs (an incompatible libreadline) and dies on a symbol lookup —
    # the real 0.1.6->0.1.7 "closed but didn't reopen" (relaunch log evidence).
    # PyInstaller saves the pre-launch value in LD_LIBRARY_PATH_ORIG; restore it so
    # the waiter runs against the SYSTEM libraries.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIabc123")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib:/usr/local/lib")
    env = _relaunch_env()
    assert env["LD_LIBRARY_PATH"] == "/usr/lib:/usr/local/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in env


def test_relaunch_env_drops_leaked_loader_path_when_no_original(monkeypatch):
    # No LD_LIBRARY_PATH_ORIG (there was none before the frozen app set it) ->
    # drop it entirely, so the system /bin/sh loads system libraries.
    # LD_PRELOAD is the USER's: the bootloader never sets it (measured on a
    # 6.21.0 bundle, FIBR-0401), so it passes through untouched.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIabc123")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    monkeypatch.setenv("LD_PRELOAD", "/usr/lib/libuser.so")
    monkeypatch.delenv("LD_PRELOAD_ORIG", raising=False)
    env = _relaunch_env()
    assert "LD_LIBRARY_PATH" not in env
    assert env["LD_PRELOAD"] == "/usr/lib/libuser.so"


def _frozen_linux(monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")


def test_FIBR0364_a_frozen_app_hands_every_child_the_system_loader_path(monkeypatch):
    # Not only the relaunch waiter: xdg-open (behind QDesktopServices.openUrl) is a
    # /bin/sh script too, and dies on the bundled libreadline the same way.
    from finbreak import app

    _frozen_linux(monkeypatch)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIabc123")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib:/usr/local/lib")
    monkeypatch.setenv("LD_PRELOAD", "/usr/lib/libuser.so")
    monkeypatch.delenv("LD_PRELOAD_ORIG", raising=False)

    app._restore_loader_env_if_frozen()

    assert os.environ["LD_LIBRARY_PATH"] == "/usr/lib:/usr/local/lib"
    # The user's own LD_PRELOAD: the bootloader never touches it (FIBR-0401).
    assert os.environ["LD_PRELOAD"] == "/usr/lib/libuser.so"


def test_FIBR0364_the_relaunch_env_keeps_a_value_start_up_restored(monkeypatch):
    # Start-up restores first; the relaunch env restores again later. The second
    # pass must not drop the user's real library path the first one put back.
    from finbreak import app

    _frozen_linux(monkeypatch)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIabc123")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib:/usr/local/lib")

    app._restore_loader_env_if_frozen()
    env = _relaunch_env()

    assert env["LD_LIBRARY_PATH"] == "/usr/lib:/usr/local/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in env


def test_FIBR0364_an_unfrozen_run_leaves_the_loader_path_alone(monkeypatch):
    from finbreak import app

    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/dev/lib")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)

    app._restore_loader_env_if_frozen()

    assert os.environ["LD_LIBRARY_PATH"] == "/opt/dev/lib"


def test_relaunch_command_waits_for_old_pid_then_execs_the_image():
    # The waiter: poll `kill -0 <pid>` until the old process is gone (its FUSE
    # mount unmounted + PyInstaller _MEI dir cleaned), THEN exec the image. The
    # path rides in as an ARGV positional, so no quoting of it reaches the script.
    cmd = _relaunch_command("/opt/My Apps/finbreak.AppImage", 4242)
    assert cmd[:2] == ["/bin/sh", "-c"]
    script = cmd[2]
    assert "kill -0 4242" in script  # blocks on the OLD pid
    assert script.rstrip().count("exec ") == 1  # replaces sh with the image
    assert script.rstrip().endswith('exec "$1"')  # the exec target is $1
    assert cmd[3:] == ["sh", "/opt/My Apps/finbreak.AppImage"]
    assert script.index("kill -0 4242") < script.index("exec ")


@posix_only
def test_FIBR0392_the_relaunch_waits_for_the_old_process_to_exit(tmp_path):
    """The new image must not start while the old one is still tearing down. The
    stand-in image looks for the old process itself, so no timing is asserted."""
    old = subprocess.Popen(["sleep", "1"])
    target = tmp_path / "finbreak.AppImage"
    target.write_text(
        "#!/bin/sh\n"
        f"state=$(sed 's/.*) //' /proc/{old.pid}/stat 2>/dev/null | cut -c1)\n"
        '[ -n "$state" ] && [ "$state" != Z ] && echo OLD-STILL-ALIVE\n'
        "echo REACHED-THE-IMAGE\n"
    )
    target.chmod(0o755)
    waiter = None
    try:
        waiter = subprocess.Popen(  # nosec B603 - fixed /bin/sh, our own argv
            _relaunch_command(str(target), old.pid),
            stdout=subprocess.PIPE,
            text=True,
        )
        out, _ = waiter.communicate(timeout=30)
    finally:
        if waiter is not None:
            waiter.kill()
            waiter.wait()
        old.kill()
        old.wait()
    assert "REACHED-THE-IMAGE" in out, out
    assert "OLD-STILL-ALIVE" not in out, "the image started before the old one exited"


@posix_only
def test_FIBR0099_the_relaunch_waits_on_itself_not_its_launcher(monkeypatch, tmp_path):
    """The onedir AppImage (FIBR-0099) runs as ONE process, and its parent is
    whatever launched it: a shell, or the desktop. Waiting on that parent would
    hold the relaunch until the user's terminal or desktop session exits."""
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    record = _capture_relaunch(monkeypatch)

    AppImageInstaller(appimage).apply(new_file, lambda: None)

    waited = re.findall(r"kill -0 (\d+)", record["argv"][2])
    assert waited == [str(os.getpid())]


@posix_only
def test_relaunch_writes_diagnostic_log(monkeypatch, tmp_path):
    # A future silent relaunch failure must leave evidence: apply() appends a
    # timestamped line to the relaunch log naming the pid it waits on and the image.
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    log = tmp_path / "update-relaunch.log"
    record = _capture_relaunch(monkeypatch)
    monkeypatch.setattr(update_installer, "_relaunch_log_path", lambda: log)

    AppImageInstaller(appimage).apply(new_file, lambda: None)

    assert record["order"] == ["relaunch", "exit"]  # still relaunched + exited
    text = log.read_text(encoding="utf-8")
    assert str(appimage) in text and str(os.getpid()) in text


def test_INV6_failed_replace_leaves_key_unwiped_and_original_intact(
    monkeypatch, tmp_path
):
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    record = _capture_relaunch(monkeypatch)

    def boom(src, dst):
        raise OSError("ENOSPC: no space left on device")

    monkeypatch.setattr(os, "replace", boom)

    with pytest.raises(UpdateError):
        AppImageInstaller(appimage).apply(
            new_file, lambda: record["order"].append("wipe")
        )

    assert record["order"] == []  # neither wipe, relaunch, nor exit ran (INV-6/11)
    assert appimage.read_bytes() == b"OLD-APP"  # original byte-for-byte intact
    assert not new_file.exists()  # the temp was cleaned up (INV-5)


# --------------------------------------------------------------------------- #
# FIBR-0131 — the Windows installer (image-path swap+relaunch, INV-1/3/4/5)
# --------------------------------------------------------------------------- #
def test_FIBR0131_detect_installer_windows_frozen(monkeypatch, tmp_path):
    exe = tmp_path / "finbreak.exe"
    exe.write_bytes(b"OLD-EXE")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.delenv("APPIMAGE", raising=False)
    installer = detect_installer()
    assert isinstance(installer, WindowsInstaller)
    assert installer.target_path() == exe
    assert installer.can_self_update() is True
    assert installer.asset_suffix() == "-x86_64.exe"
    assert is_update_supported() is True


def test_FIBR0131_detect_installer_windows_not_frozen_is_inert(monkeypatch):
    # A non-frozen `python -m finbreak` run on Windows is inert (INV-1) — no
    # $APPIMAGE either, so no installer resolves.
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delenv("APPIMAGE", raising=False)
    assert detect_installer() is None
    assert is_update_supported() is False


def test_FIBR0131_windows_relaunch_env_sets_reset_flag_only(monkeypatch):
    # The reset flag is PyInstaller's official restart signal; unrelated vars pass
    # through; no POSIX loader-path fixups (that's the Linux _relaunch_env).
    monkeypatch.setenv("HOME", "/home/keep")
    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)
    env = _windows_relaunch_env()
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert env["HOME"] == "/home/keep"


def test_FIBR0131_ps_single_quote_doubles_embedded_quotes():
    assert _ps_single_quote("plain") == "'plain'"
    assert _ps_single_quote("a'b") == "'a''b'"


@pytest.mark.parametrize("quote", ["'", "‘", "’", "‚", "‛"])
def test_FIBR0493_ps_single_quote_doubles_every_powershell_quote(quote):
    # PowerShell ends a single-quoted literal on any of these five characters.
    assert _ps_single_quote(f"Bob{quote}s") == f"'Bob{quote}{quote}s'"


def test_FIBR0131_powershell_path_resolves_absolute_from_systemroot(
    monkeypatch, tmp_path
):
    # We resolve an ABSOLUTE powershell.exe from %SystemRoot%, never a bare
    # "powershell", so launching the helper never depends on a PATH lookup.
    ps = tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    ps.parent.mkdir(parents=True)
    ps.write_bytes(b"")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    assert _powershell_path() == str(ps)


def test_FIBR0131_relaunch_command_waits_by_image_path_not_pid(monkeypatch, tmp_path):
    # The waiter polls the exe IMAGE PATH (tree-agnostic + PID-recycling-proof),
    # aborts (removing the temp, no relaunch) if the image never frees, else moves
    # + relaunches. Paths with a space / apostrophe are single-quote-escaped.
    # Pin SystemRoot so argv[0] resolves deterministically (not the host's PATH).
    ps = tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    ps.parent.mkdir(parents=True)
    ps.write_bytes(b"")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    cmd = _windows_relaunch_command(
        r"C:\Program Files\My App\finbreak's.exe", r"C:\tmp\finbreak-update-xyz.exe"
    )
    assert cmd[0] == str(ps)  # absolute powershell.exe, never a bare "powershell"
    assert cmd[1:4] == ["-NoProfile", "-NonInteractive", "-Command"]
    script = cmd[4]
    # image-path poll, never a PID wait
    assert "Get-Process" in script and "$_.Path -eq $exe" in script
    assert "Wait-Process" not in script and "-Id " not in script
    # abort branch removes the staged temp and doesn't relaunch
    assert "Remove-Item" in script and "exit 1" in script
    # move (retry) then relaunch
    assert "Move-Item" in script and "Start-Process" in script
    assert script.index("Move-Item") < script.index("Start-Process")
    # single-quote-escaped (the apostrophe is doubled inside the literal)
    assert "'C:\\Program Files\\My App\\finbreak''s.exe'" in script


def test_FIBR0131_windows_apply_spawns_then_wipes_detached_no_in_process_move(
    monkeypatch, tmp_path
):
    exe = tmp_path / "finbreak.exe"
    exe.write_bytes(b"OLD-EXE")
    new_file = tmp_path / "finbreak-update-xyz.exe"
    new_file.write_bytes(b"NEW-EXE")
    record = _capture_relaunch(monkeypatch)

    WindowsInstaller(exe).apply(new_file, lambda: record["order"].append("wipe"))

    # spawn -> wipe -> hard exit (spawn FIRST so a spawn failure can't strand a
    # wiped key, INV-4; the helper blocks until we exit so it acts on nothing before
    # the wipe). The physical move happens OUT of process, so neither file is touched.
    assert record["order"] == ["relaunch", "wipe", "exit"]
    assert exe.read_bytes() == b"OLD-EXE"  # not replaced in-process
    assert new_file.read_bytes() == b"NEW-EXE"  # not moved in-process
    argv = record["argv"]
    assert argv[0].endswith("powershell.exe")
    assert str(exe) in argv[4] and str(new_file) in argv[4]
    kwargs = record["kwargs"]
    # getattr(subprocess, "CREATE_NO_WINDOW", 0) == 0 off Windows — the point is
    # apply() LOADS + RUNS on Linux (no AttributeError) and reaches the Popen.
    assert "creationflags" in kwargs
    assert kwargs["close_fds"] is True
    assert kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert record["exit_code"] == 0


def test_FIBR0444_windows_apply_spawns_with_no_window_never_detached(
    monkeypatch, tmp_path
):
    # FIBR-0131 D3 (amended by FIBR-0444): measured on Windows, a PowerShell helper
    # spawned with DETACHED_PROCESS dies before its first line, so no update ever
    # installs; CREATE_NO_WINDOW keeps it alive. None of the three flags exists on
    # Linux (all would read 0), so give each a distinct single bit.
    no_window, new_group, detached = 0x1, 0x2, 0x4
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", no_window, raising=False)
    monkeypatch.setattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", new_group, raising=False
    )
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", detached, raising=False)
    exe = tmp_path / "finbreak.exe"
    exe.write_bytes(b"OLD-EXE")
    new_file = tmp_path / "finbreak-update-xyz.exe"
    new_file.write_bytes(b"NEW-EXE")
    record = _capture_relaunch(monkeypatch)

    WindowsInstaller(exe).apply(new_file, lambda: None)

    flags = record["kwargs"]["creationflags"]
    assert isinstance(flags, int)
    assert flags & detached == 0
    assert flags == no_window | new_group


_NOW = 1_800_000_000.0
_STALE = _NOW - 2 * 3600  # over the hour INV-10 waits
_FRESH = _NOW - 60  # inside the ~60 s helper window


def _staged(directory: Path, name: str, mtime: float) -> Path:
    path = directory / name
    path.write_bytes(b"x")
    os.utime(path, (mtime, mtime))
    return path


def test_FIBR0445_removes_stale_staged_files_and_nothing_else(tmp_path):
    # FIBR-0131 INV-10: 0.1.10-1.0.0 left a staged finbreak-update-*.exe on every
    # failed Windows update. Each kept fixture is stale and staged-named except
    # for the ONE property that should keep it.
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    target = _staged(app_dir, "finbreak-update-tgtname1.exe", _STALE)
    stale = [
        _staged(app_dir, "finbreak-update-a1b2c3d4.exe", _STALE),
        _staged(app_dir, "finbreak-update-e5f6g7h_.sig", _STALE),
        _staged(app_dir, "finbreak-update-i9j0k1l2.sums", _STALE),
        _staged(app_dir, "finbreak-update-m3n4o5p6.sums.sig", _STALE),
    ]
    kept = [
        target,
        _staged(app_dir, "finbreak-update-q7r8s9t0.exe", _FRESH),
        _staged(app_dir, "finbreak-update-u1v2w3x4.sig", _FRESH),
        _staged(app_dir, "finbreak-update-y5z6a7b8.sums", _FRESH),
        _staged(app_dir, "finbreak-update-c9d0e1f2.sums.sig", _FRESH),
        _staged(app_dir, "finbreak-update-notes.exe", _STALE),
        _staged(app_dir, "finbreak-update-g3h4i5j6.txt", _STALE),
        _staged(app_dir, "old-finbreak-update-w9x8y7z6.exe", _STALE),
        _staged(app_dir, "finbreak-update-v1u2t3s4.exe.part", _STALE),
        _staged(app_dir, "finbreak.exe", _STALE),
    ]
    a_dir = app_dir / "finbreak-update-k7l8m9n0.exe"
    a_dir.mkdir()
    os.utime(a_dir, (_STALE, _STALE))
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x")
    link = app_dir / "finbreak-update-o1p2q3r4.sig"
    link.symlink_to(outside)
    if os.utime in os.supports_follow_symlinks:  # not on Windows
        os.utime(link, (_STALE, _STALE), follow_symlinks=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    kept.append(_staged(elsewhere, "finbreak-update-s5t6u7v8.exe", _STALE))

    update.remove_stale_staged_updates(WindowsInstaller(target), now=_NOW)

    assert [p.name for p in stale if p.exists()] == []
    assert [p.name for p in kept if not p.exists()] == []
    assert a_dir.is_dir() and link.is_symlink() and outside.exists()


def test_FIBR0445_an_undeletable_file_does_not_stop_the_rest(monkeypatch, tmp_path):
    target = tmp_path / "finbreak.exe"
    target.write_bytes(b"x")
    locked = _staged(tmp_path, "finbreak-update-locked01.exe", _STALE)
    other = _staged(tmp_path, "finbreak-update-other001.exe", _STALE)
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == locked.name:
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    # The locked file is listed FIRST, so a clean-up that gives up on the first
    # error is caught whatever order the filesystem happens to list in.
    real_scandir = os.scandir

    def scandir(path):
        with real_scandir(path) as entries:
            return sorted(entries, key=lambda e: e.name != locked.name)

    monkeypatch.setattr(os, "scandir", scandir)

    update.remove_stale_staged_updates(WindowsInstaller(target), now=_NOW)

    assert locked.exists()
    assert not other.exists()


def test_FIBR0445_an_unreadable_directory_does_not_raise(tmp_path):
    missing = tmp_path / "gone" / "finbreak.exe"
    update.remove_stale_staged_updates(WindowsInstaller(missing), now=_NOW)


def test_FIBR0445_no_installer_lists_nothing(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("listed a directory with no installer")

    monkeypatch.setattr(os, "scandir", refuse)
    monkeypatch.setattr(os, "listdir", refuse)
    monkeypatch.setattr(Path, "iterdir", refuse)
    update.remove_stale_staged_updates(None, now=_NOW)


def _drive_run(monkeypatch, qapp, *, guard, others_running_after_listen):
    """Run ``app.run`` to its end with the window, service, log file and event
    loop stubbed, recording what the clean-up was called with."""
    from unittest.mock import MagicMock

    from finbreak import app as app_mod

    calls: list[object] = []
    sentinel = object()
    service = MagicMock()
    probes = iter([False, others_running_after_listen])
    monkeypatch.setattr(app_mod, "MainWindow", lambda *a, **k: MagicMock())
    built: list[object] = []  # a launch that stands down never builds the service

    def build(*_a, **_k):
        built.append(service)
        return service

    monkeypatch.setattr(app_mod, "AuthService", build)
    monkeypatch.setattr(app_mod, "install_log_file", lambda _d: None)
    monkeypatch.setattr(
        app_mod.single_instance, "another_instance_is_running", lambda _n: next(probes)
    )
    monkeypatch.setattr(app_mod.single_instance, "listen", lambda _n: guard)
    monkeypatch.setattr(app_mod, "detect_installer", lambda: sentinel)
    monkeypatch.setattr(app_mod, "remove_stale_staged_updates", calls.append)
    monkeypatch.setattr(qapp, "exec", lambda: 0)
    monkeypatch.setattr(app_mod, "_finish", lambda code: code)
    try:
        app_mod.run([])
    finally:
        if built:
            qapp.aboutToQuit.disconnect(service.on_about_to_quit)
    return calls, sentinel


def test_FIBR0445_run_cleans_up_once_it_holds_the_guard(
    monkeypatch, qapp, app_run_isolation
):
    from unittest.mock import MagicMock

    calls, sentinel = _drive_run(
        monkeypatch, qapp, guard=MagicMock(), others_running_after_listen=False
    )
    assert calls == [sentinel]


@pytest.mark.parametrize(
    "others_running", [False, True], ids=["fail-open", "lost-race"]
)
def test_FIBR0445_run_without_the_guard_cleans_up_nothing(
    monkeypatch, qapp, app_run_isolation, others_running
):
    calls, _ = _drive_run(
        monkeypatch, qapp, guard=None, others_running_after_listen=others_running
    )
    assert calls == []


def test_FIBR0131_windows_apply_spawn_failure_leaves_key_unwiped(monkeypatch, tmp_path):
    # A Popen failure (AV/AppLocker denies powershell.exe) must NOT wipe the key or
    # os._exit — nothing is committed (the move lives in the helper), so surface an
    # UpdateError with the key intact + the staged temp cleaned (INV-4).
    exe = tmp_path / "finbreak.exe"
    exe.write_bytes(b"OLD-EXE")
    new_file = tmp_path / "finbreak-update-xyz.exe"
    new_file.write_bytes(b"NEW-EXE")
    order: list[str] = []

    def boom_popen(*a, **k):
        raise OSError("access denied: powershell.exe blocked by policy")

    monkeypatch.setattr(update_installer.subprocess, "Popen", boom_popen)
    monkeypatch.setattr(os, "_exit", lambda code: order.append("exit"))
    monkeypatch.setattr(update_installer, "_relaunch_log_path", lambda: None)

    with pytest.raises(UpdateError):
        WindowsInstaller(exe).apply(new_file, lambda: order.append("wipe"))

    assert order == []  # neither wiped nor exited — the session survives
    assert not new_file.exists()  # the staged temp was cleaned (no accretion)
    assert exe.read_bytes() == b"OLD-EXE"


@posix_only
def test_relaunch_spawn_failure_still_exits_no_wiped_key_zombie(monkeypatch, tmp_path):
    # Linux twin: the swap already committed (os.replace) + the key is already wiped,
    # so a Popen failure must still os._exit — never return into a live GUI with a
    # wiped key. The swapped AppImage is picked up by a manual relaunch.
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    order: list[str] = []

    def boom_popen(*a, **k):
        raise OSError("fork/exec failed")

    monkeypatch.setattr(update_installer.subprocess, "Popen", boom_popen)
    monkeypatch.setattr(os, "_exit", lambda code: order.append("exit"))
    monkeypatch.setattr(update_installer, "_relaunch_log_path", lambda: None)

    AppImageInstaller(appimage).apply(new_file, lambda: order.append("wipe"))

    assert order == ["wipe", "exit"]  # wiped (swap committed) then exited anyway
    assert appimage.read_bytes() == b"NEW-APP"  # the swap did land


def _raising_wipe(order: list[str]):
    def wipe() -> None:
        order.append("wipe")
        raise RuntimeError("guard close failed")

    return wipe


@posix_only
def test_FIBR0392_a_raising_wipe_after_the_swap_still_relaunches_and_exits(
    monkeypatch, tmp_path
):
    # FIBR-0392 finding 8: the swap has committed, so an exception from the wipe
    # callback must not escape apply() into a live GUI running from a replaced
    # binary. The relaunch and the hard exit still happen.
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    record = _capture_relaunch(monkeypatch)

    AppImageInstaller(appimage).apply(new_file, _raising_wipe(record["order"]))

    assert record["order"] == ["wipe", "relaunch", "exit"]
    assert appimage.read_bytes() == b"NEW-APP"


class _FullDiskLog:
    """A relaunch-log handle on a full disk: every write and flush raises."""

    def write(self, text: str) -> int:
        raise OSError(28, "No space left on device")

    def flush(self) -> None:
        raise OSError(28, "No space left on device")

    def close(self) -> None:
        pass


@posix_only
def test_FIBR0099_a_full_disk_relaunch_log_still_relaunches_and_exits(
    monkeypatch, tmp_path
):
    # review-code 2026-10-22 finding 1: the log writes after the swap and the
    # key wipe were unguarded, so a full disk raised OSError out of apply() into
    # a live GUI holding a wiped key on a replaced install.
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    record = _capture_relaunch(monkeypatch)
    monkeypatch.setattr(update_installer, "_relaunch_log_handle", _FullDiskLog)

    AppImageInstaller(appimage).apply(new_file, _raising_wipe(record["order"]))

    assert record["order"] == ["wipe", "relaunch", "exit"]


@posix_only
def test_FIBR0568_a_path_that_is_not_utf8_still_relaunches_and_exits(
    monkeypatch, tmp_path
):
    """The log line names the image. A folder or file name with bytes that are
    not UTF-8 made that write raise UnicodeEncodeError after the swap and the key
    wipe, so finbreak neither restarted nor closed (D8)."""
    appimage = tmp_path / os.fsdecode(b"app-\xff.AppImage")
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    log = tmp_path / "relaunch.log"
    record = _capture_relaunch(monkeypatch)
    monkeypatch.setattr(update_installer, "_relaunch_log_path", lambda: log)
    order = record["order"]

    escaped: Exception | None = None
    try:
        AppImageInstaller(appimage).apply(new_file, lambda: order.append("wipe"))
    except Exception as exc:
        escaped = exc

    assert (escaped, order) == (None, ["wipe", "relaunch", "exit"])
    assert "udcff.AppImage" in log.read_text(encoding="utf-8")


@posix_only
def test_FIBR0099_a_full_disk_log_after_a_failed_spawn_still_exits(
    monkeypatch, tmp_path
):
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    order: list[str] = []

    def boom_popen(*a, **k):
        raise OSError("fork/exec failed")

    monkeypatch.setattr(update_installer.subprocess, "Popen", boom_popen)
    monkeypatch.setattr(os, "_exit", lambda code: order.append("exit"))
    monkeypatch.setattr(update_installer, "_relaunch_log_handle", _FullDiskLog)

    AppImageInstaller(appimage).apply(new_file, lambda: order.append("wipe"))

    assert order == ["wipe", "exit"]


@posix_only
def test_FIBR0099_the_relaunch_does_not_wait_on_a_zombie(tmp_path):
    # review-code 2026-10-22 finding 2: `kill -0` succeeds on a zombie. The old
    # process is now reaped by whatever launched it, so a slow reaper held the
    # relaunch for the full ~60 s cap.
    import time

    target = tmp_path / "finbreak.AppImage"
    target.write_text("#!/bin/sh\necho REACHED-THE-IMAGE\n")
    target.chmod(0o755)
    zombie = subprocess.Popen(["true"])  # exits at once and is NOT reaped yet
    time.sleep(0.3)
    waiter = None
    try:
        waiter = subprocess.Popen(  # nosec B603 - fixed /bin/sh, our own argv
            _relaunch_command(str(target), zombie.pid),
            stdout=subprocess.PIPE,
            text=True,
        )
        out, _ = waiter.communicate(timeout=5)
    finally:
        if waiter is not None:
            waiter.kill()  # it would otherwise outlive a failed run by a minute
            waiter.wait()
        zombie.wait()
    assert "REACHED-THE-IMAGE" in out


@posix_only
def test_FIBR0099_the_swap_is_flushed_to_disk_around_the_rename(monkeypatch, tmp_path):
    # review-code 2026-10-22 finding 3: a power cut just after os.replace could
    # leave a truncated $APPIMAGE. The staged bytes are fsynced before the
    # rename, and the directory entry after it.
    appimage = tmp_path / "app.AppImage"
    appimage.write_bytes(b"OLD-APP")
    new_file = tmp_path / "new.AppImage"
    new_file.write_bytes(b"NEW-APP")
    _capture_relaunch(monkeypatch)
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        events.append("fsync " + os.readlink(f"/proc/self/fd/{fd}"))
        real_fsync(fd)

    def replace(src, dst) -> None:
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(update_installer.os, "fsync", fsync)
    monkeypatch.setattr(update_installer.os, "replace", replace)

    AppImageInstaller(appimage).apply(new_file, lambda: None)

    assert events == [f"fsync {new_file}", "replace", f"fsync {tmp_path}"]


def test_FIBR0392_windows_a_raising_wipe_after_the_spawn_still_exits(
    monkeypatch, tmp_path
):
    # Windows twin: the helper is already running and waits for this process to
    # exit, so the exit must still happen when the wipe raises.
    exe = tmp_path / "finbreak.exe"
    exe.write_bytes(b"OLD-EXE")
    new_file = tmp_path / "finbreak-update-xyz.exe"
    new_file.write_bytes(b"NEW-EXE")
    record = _capture_relaunch(monkeypatch)

    WindowsInstaller(exe).apply(new_file, _raising_wipe(record["order"]))

    assert record["order"] == ["relaunch", "wipe", "exit"]


def test_FIBR0500_windows_a_full_disk_relaunch_log_still_spawns_wipes_and_exits(
    monkeypatch, tmp_path
):
    # full-review 2026-11-28 lane 04: the Windows log line before the spawn was
    # unguarded, so a full disk raised a raw OSError past the shell's
    # `except UpdateError` and left the busy prompt stuck. The log is
    # best-effort, as on Linux; the update goes ahead.
    exe = tmp_path / "finbreak.exe"
    exe.write_bytes(b"OLD-EXE")
    new_file = tmp_path / "finbreak-update-xyz.exe"
    new_file.write_bytes(b"NEW-EXE")
    record = _capture_relaunch(monkeypatch)
    monkeypatch.setattr(update_installer, "_relaunch_log_handle", _FullDiskLog)

    WindowsInstaller(exe).apply(new_file, lambda: record["order"].append("wipe"))

    assert record["order"] == ["relaunch", "wipe", "exit"]


def test_FIBR0568_the_verified_download_is_flushed_before_the_hand_off(
    monkeypatch, tmp_path
):
    """The Windows helper renames this file into place after finbreak has gone,
    so this is the last point where finbreak can flush it. Unflushed, a power cut
    after the rename can leave a truncated program."""
    blob = b"REAL-EXE-BYTES"
    priv = _signing_key(monkeypatch)
    fetcher = _FakeFetcher(
        blobs={"https://dl/app.exe": blob, "https://dl/sig": priv.sign(blob)}
        | _manifest(priv, _line(blob, "finbreak-0.2.0-x86_64.exe"))
    )
    svc = _service(
        tmp_path, installer=WindowsInstaller(tmp_path / "finbreak.exe"), fetcher=fetcher
    )
    flushed: dict[int, int] = {}  # file identity -> size when flushed
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        flushed[os.fstat(fd).st_ino] = os.fstat(fd).st_size
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    path = svc.download_and_verify(
        _info("0.2.0", "https://dl/app.exe", "https://dl/sig")
    )
    assert flushed.get(path.stat().st_ino) == len(blob), flushed


def test_FIBR0131_windows_download_stages_exe_extension_temp(monkeypatch, tmp_path):
    # download_and_verify stages its temp with the installer-derived extension
    # (.exe on Windows), so a Windows download isn't a misleadingly-named *.AppImage.
    blob = b"REAL-EXE-BYTES"
    priv = _signing_key(monkeypatch)
    fetcher = _FakeFetcher(
        blobs={"https://dl/app.exe": blob, "https://dl/sig": priv.sign(blob)}
        | _manifest(priv, _line(blob, "finbreak-0.2.0-x86_64.exe"))
    )
    svc = _service(
        tmp_path, installer=WindowsInstaller(tmp_path / "finbreak.exe"), fetcher=fetcher
    )
    info = _info("0.2.0", "https://dl/app.exe", "https://dl/sig")
    verified = svc.download_and_verify(info)
    assert verified.read_bytes() == blob
    assert verified.suffix == ".exe"  # installer-derived, not .AppImage
    assert verified.parent == tmp_path


# --------------------------------------------------------------------------- #
# FIBR-0131 INV-2 — check_for_update: installer-driven + inert with no installer
# --------------------------------------------------------------------------- #
def _release_both(tag: str) -> dict:
    version = tag[1:] if tag[:1] in ("v", "V") else tag
    names = [
        f"finbreak-{version}-x86_64.AppImage",
        f"finbreak-{version}-x86_64.AppImage.sig",
        f"finbreak-{version}-x86_64.exe",
        f"finbreak-{version}-x86_64.exe.sig",
    ]
    return {
        "tag_name": tag,
        "body": f"notes for {tag}",
        "assets": [
            {"name": n, "browser_download_url": f"https://dl/{n}"} for n in names
        ]
        + _manifest_assets(),
    }


def test_FIBR0131_check_returns_none_and_skips_fetch_with_no_installer(tmp_path):
    fetcher = _FakeFetcher(release=_release("v0.1.1"))
    svc = _service(tmp_path, installer=_NO_INSTALLER, fetcher=fetcher)
    svc.set_enabled(True)
    assert svc.check_for_update(force=True) is None  # nothing installable
    assert fetcher.fetch_calls == 0  # short-circuit is ABOVE any fetch (INV-2)


def test_FIBR0131_windows_check_picks_the_exe_asset(tmp_path):
    fetcher = _FakeFetcher(release=_release_both("v0.2.0"))
    svc = _service(
        tmp_path, installer=WindowsInstaller(tmp_path / "finbreak.exe"), fetcher=fetcher
    )
    svc.set_enabled(True)
    info = svc.check_for_update()
    assert info is not None
    assert info.asset_url == "https://dl/finbreak-0.2.0-x86_64.exe"
    assert info.sig_url == "https://dl/finbreak-0.2.0-x86_64.exe.sig"


# --------------------------------------------------------------------------- #
# INV-10 — update_fetch (the sole networked module): resource-bounded, https-only
# --------------------------------------------------------------------------- #
class _FakeHTTPResponse:
    """A minimal urlopen() stand-in: a context manager whose read(n) yields the
    payload in <=n-byte slices (so the byte-cap logic sees a real stream)."""

    def __init__(self, payload: bytes, headers: dict | None = None):
        self._payload = payload
        self._offset = 0
        self.headers = headers if headers is not None else {}

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = len(self._payload) - self._offset
        chunk = self._payload[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *exc) -> None:
        return None


def _fake_urlopen(payload: bytes, headers: dict | None = None):
    def opener(request, timeout=None, context=None):
        return _FakeHTTPResponse(payload, headers)

    return opener


class _TrickleResponse(_FakeHTTPResponse):
    """A server that never finishes: one byte per read, forever."""

    def read(self, size: int = -1) -> bytes:
        return b"x"


def _fast_clock(monkeypatch, step: float = 10.0) -> None:
    """update_fetch's clock, advancing *step* seconds per reading."""
    now = [0.0]

    def tick() -> float:
        now[0] += step
        return now[0]

    monkeypatch.setattr(update_fetch.time, "monotonic", tick)


def test_FIBR0392_a_trickling_download_hits_a_deadline(monkeypatch, tmp_path):
    """Full audit 2026-09-27 (FIBR-0392, code lane 12): the timeout was per read,
    so a server sending a byte just inside it held a 200 MiB download open
    indefinitely. The total time is now bounded, and the partial file goes."""
    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", lambda *a, **k: _TrickleResponse(b"")
    )
    _fast_clock(monkeypatch)
    dest = tmp_path / "out.AppImage"
    with pytest.raises(ValueError, match="longer than"):
        update_fetch.download("https://dl/a", dest, max_bytes=10**9, timeout=5)
    assert not dest.exists()


def test_FIBR0392_a_trickling_release_check_hits_a_deadline(monkeypatch):
    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", lambda *a, **k: _TrickleResponse(b"")
    )
    _fast_clock(monkeypatch)
    with pytest.raises(ValueError, match="longer than"):
        update_fetch.fetch_latest_release("o", "r", timeout=5, max_bytes=10**9)


def _slow_connect(monkeypatch, payload: bytes) -> None:
    """A server whose connect and headers take longer than every total-time
    bound, then send *payload* at once. The clock moves only inside urlopen."""
    now = [0.0]
    monkeypatch.setattr(update_fetch.time, "monotonic", lambda: now[0])

    def opener(request, timeout=None, context=None):
        now[0] += update_fetch._DOWNLOAD_DEADLINE_S + 1
        return _FakeHTTPResponse(payload)

    monkeypatch.setattr(update_fetch.urllib.request, "urlopen", opener)


def test_FIBR0500_a_slow_connect_counts_against_the_download_deadline(
    monkeypatch, tmp_path
):
    # full-review 2026-11-28 lane 04: the deadline started after urlopen
    # returned, so the time spent connecting was never counted.
    _slow_connect(monkeypatch, b"SMALL")
    dest = tmp_path / "out.AppImage"
    with pytest.raises(ValueError, match="longer than"):
        update_fetch.download("https://dl/a", dest, max_bytes=10**9, timeout=5)
    assert not dest.exists()


def test_FIBR0500_a_slow_connect_counts_against_the_release_check_deadline(
    monkeypatch,
):
    _slow_connect(monkeypatch, b"{}")
    with pytest.raises(ValueError, match="longer than"):
        update_fetch.fetch_latest_release("o", "r", timeout=5, max_bytes=10**9)


def test_FIBR0392_an_advertised_size_over_the_cap_is_refused_before_reading(
    monkeypatch, tmp_path
):
    """The advertised Content-Length was never bounded, and a value past 2^31
    reached the progress bar's setRange. Refused at once instead."""
    monkeypatch.setattr(
        update_fetch.urllib.request,
        "urlopen",
        _fake_urlopen(b"small", {"Content-Length": str(2**31 + 1)}),
    )
    progress: list = []
    dest = tmp_path / "out.AppImage"
    with pytest.raises(ValueError, match="size cap"):
        update_fetch.download(
            "https://dl/a",
            dest,
            max_bytes=1024,
            timeout=5,
            on_progress=lambda *a: progress.append(a),
        )
    assert progress == [], "the oversized total reached the progress callback"
    assert not dest.exists()


def test_ssl_context_uses_bundled_ca_regardless_of_system_paths(monkeypatch):
    """The frozen AppImage must verify TLS on ANY distro: the SSL context loads
    CAs from the BUNDLED certifi set, not the host's (possibly absent or
    differently-placed) store. Regression for the v0.1.0 no-update-prompt bug —
    the AppImage was frozen on Debian, whose OpenSSL cert path openSUSE lacks, so
    the HTTPS check failed cert verification and INV-11 silently swallowed it."""
    import ssl as _ssl

    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/nope.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent")
    ctx = update_fetch._ssl_context()
    assert isinstance(ctx, _ssl.SSLContext)
    # CAs are loaded despite the broken system paths (they came from certifi).
    assert ctx.cert_store_stats()["x509"] > 0


def test_download_writes_bytes_under_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", _fake_urlopen(b"HELLO-APPIMAGE")
    )
    dest = tmp_path / "out.AppImage"
    update_fetch.download(
        "https://dl/finbreak.AppImage", dest, max_bytes=1024, timeout=5
    )
    assert dest.read_bytes() == b"HELLO-APPIMAGE"


def test_FIBR0108_download_reports_progress_against_content_length(
    monkeypatch, tmp_path
):
    """The download reports (received, total) per chunk so the prompt can show a
    real percentage instead of a permanently-full striped bar (FIBR-0108). The
    total comes from Content-Length; received climbs monotonically to it."""
    payload = b"Z" * (update_fetch._DOWNLOAD_CHUNK_BYTES * 2 + 17)
    monkeypatch.setattr(
        update_fetch.urllib.request,
        "urlopen",
        _fake_urlopen(payload, {"Content-Length": str(len(payload))}),
    )
    seen: list[tuple[int, int]] = []
    update_fetch.download(
        "https://dl/app",
        tmp_path / "out.AppImage",
        max_bytes=len(payload) * 2,
        timeout=5,
        on_progress=lambda received, total: seen.append((received, total)),
    )
    assert len(seen) == 3  # one call per 64 KiB chunk, plus the short tail
    assert [r for r, _ in seen] == sorted(r for r, _ in seen)  # monotonic
    assert all(total == len(payload) for _, total in seen)
    assert seen[-1] == (len(payload), len(payload))  # ends at 100%


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "not-a-number"}])
def test_FIBR0108_absent_or_malformed_content_length_reports_unknown_total(
    monkeypatch, tmp_path, headers
):
    """No usable Content-Length ⇒ total 0, the caller's signal to stay
    indeterminate rather than invent a denominator (FIBR-0108)."""
    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", _fake_urlopen(b"SHORT", headers)
    )
    seen: list[tuple[int, int]] = []
    update_fetch.download(
        "https://dl/app",
        tmp_path / "out.AppImage",
        max_bytes=1024,
        timeout=5,
        on_progress=lambda received, total: seen.append((received, total)),
    )
    assert seen == [(5, 0)]


def test_INV10_download_aborts_over_cap_and_cleans_temp(monkeypatch, tmp_path):
    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", _fake_urlopen(b"X" * 500)
    )
    dest = tmp_path / "out.AppImage"
    with pytest.raises(ValueError):
        update_fetch.download("https://dl/big", dest, max_bytes=200, timeout=5)
    assert not dest.exists()  # the partial temp is deleted on abort


def test_INV10_download_refuses_non_https(tmp_path):
    with pytest.raises(ValueError):
        update_fetch.download(
            "http://dl/insecure", tmp_path / "x", max_bytes=200, timeout=5
        )


def test_INV10_redirect_to_non_https_is_refused():
    """``_require_https`` guards only the first hop; a 3xx redirect to a non-https
    target must be REJECTED by the redirect handler, not silently followed
    (urllib's default handler would downgrade the fetch to plaintext). The dummy
    request/fp args are never touched — ``_require_https`` raises first."""
    handler = update_fetch._HttpsOnlyRedirectHandler()
    with pytest.raises(ValueError):
        handler.redirect_request(
            urllib.request.Request("https://example.test/app"),
            io.BytesIO(),
            302,
            "Found",
            {},
            "http://evil/downgrade",
        )


def test_fetch_latest_release_parses_json(monkeypatch):
    payload = b'{"tag_name": "v0.1.0", "assets": []}'
    monkeypatch.setattr(update_fetch.urllib.request, "urlopen", _fake_urlopen(payload))
    result = update_fetch.fetch_latest_release(
        "milnet01", "finbreak", timeout=5, max_bytes=1024
    )
    assert result["tag_name"] == "v0.1.0"


def test_INV10_fetch_latest_release_aborts_over_cap(monkeypatch):
    payload = b'{"tag_name": "v0.1.0"}' + b" " * 500
    monkeypatch.setattr(update_fetch.urllib.request, "urlopen", _fake_urlopen(payload))
    with pytest.raises(ValueError):
        update_fetch.fetch_latest_release(
            "milnet01", "finbreak", timeout=5, max_bytes=50
        )


# --------------------------------------------------------------------------- #
# INV-1 / INV-2 — opt-in, no vault; the check is the only deliberate egress
# --------------------------------------------------------------------------- #
def test_INV1_disabled_service_never_calls_fetcher(tmp_path):
    fetcher = _FakeFetcher(release=_release("v0.1.1"))
    svc = _service(tmp_path, fetcher=fetcher)  # check_for_updates absent -> off
    assert svc.is_enabled() is False
    assert svc.check_for_update() is None
    assert fetcher.fetch_calls == 0  # a fresh install never phones home


def test_INV1_enabled_service_calls_fetcher_and_persists_flag(tmp_path):
    fetcher = _FakeFetcher(release=_release("v0.1.1"))
    svc = _service(tmp_path, fetcher=fetcher)
    svc.set_enabled(True)
    assert svc.is_enabled() is True
    assert svc.check_for_update() is not None
    assert fetcher.fetch_calls == 1
    # persisted to the plaintext INI — a fresh service over the same file agrees
    assert _service(tmp_path, fetcher=fetcher).is_enabled() is True


@pytest.mark.parametrize("bad", ["false", "yes", "1", ""])
def test_INV1_malformed_or_false_flag_is_off(tmp_path, bad):
    from PySide6.QtCore import QSettings

    settings = QSettings(str(tmp_path / "window.ini"), QSettings.Format.IniFormat)
    settings.setValue("check_for_updates", bad)
    settings.sync()
    assert _service(tmp_path, fetcher=_FakeFetcher()).is_enabled() is False


def test_INV2_check_needs_no_vault_reference(tmp_path):
    # UpdateService is constructed with NO AuthService/vault — the check runs on
    # the plaintext INI + injected fetcher alone (it can run while locked).
    fetcher = _FakeFetcher(release=_release("v0.1.1"))
    svc = _service(tmp_path, fetcher=fetcher)
    svc.set_enabled(True)
    assert svc.check_for_update() is not None
    assert not hasattr(svc, "vault")
    assert not hasattr(svc, "_vault")


# --------------------------------------------------------------------------- #
# INV-3 / INV-8 / INV-11 — the check's decision + skip persistence + safe failure
# --------------------------------------------------------------------------- #
def _enabled_service(tmp_path, release, current="0.1.0"):
    svc = _service(tmp_path, fetcher=_FakeFetcher(release=release), current=current)
    svc.set_enabled(True)
    return svc


def test_INV3_newer_release_is_offered(tmp_path):
    info = _enabled_service(tmp_path, _release("v0.1.1")).check_for_update()
    assert isinstance(info, UpdateInfo)
    assert info.version == "0.1.1"  # leading v stripped
    assert info.asset_url == "https://dl/finbreak-0.1.1-x86_64.AppImage"
    assert info.sig_url == "https://dl/finbreak-0.1.1-x86_64.AppImage.sig"
    assert info.notes == "### Fixed\n- release notes for v0.1.1"  # the release body


def test_INV3_equal_and_older_are_not_offered(tmp_path):
    assert _enabled_service(tmp_path, _release("v0.1.0")).check_for_update() is None
    assert _enabled_service(tmp_path, _release("v0.0.9")).check_for_update() is None


def test_INV3_malformed_tag_is_not_offered(tmp_path):
    assert _enabled_service(tmp_path, _release("v1.2-rc1")).check_for_update() is None


def test_INV3_missing_sig_asset_is_not_offered(tmp_path):
    release = _release("v0.1.1")
    release["assets"] = [release["assets"][0]]  # drop the .sig
    assert _enabled_service(tmp_path, release).check_for_update() is None


def test_INV8_skip_persists_later_does_not(tmp_path):
    svc = _enabled_service(tmp_path, _release("v0.1.1"))
    assert svc.check_for_update() is not None  # offered before skipping
    svc.skip_version("0.1.1")
    assert svc.check_for_update() is None  # same version now suppressed
    # a fresh service over the same INI still suppresses it (persisted)
    assert _enabled_service(tmp_path, _release("v0.1.1")).check_for_update() is None
    # ...but a newer version is still offered
    assert _enabled_service(tmp_path, _release("v0.1.2")).check_for_update() is not None


def test_INV11_check_swallows_fetcher_errors(tmp_path):
    fetcher = _FakeFetcher(fetch_error=OSError("name resolution failed"))
    svc = _service(tmp_path, fetcher=fetcher)
    svc.set_enabled(True)
    assert svc.check_for_update() is None  # no propagation
    assert fetcher.fetch_calls == 1


# --------------------------------------------------------------------------- #
# INV-4 — download_and_verify: only an Ed25519-signed download is returned
# --------------------------------------------------------------------------- #
def _signing_key(monkeypatch) -> Ed25519PrivateKey:
    """A throwaway keypair with its public half monkeypatched in."""
    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(update_key, "public_key", lambda: priv.public_key())
    return priv


def _signing_setup(monkeypatch, blob: bytes, *, sign: bytes | None = None):
    """A throwaway keypair with its public half monkeypatched in; sign *blob*
    (or *sign* if given, to forge a mismatch)."""
    return _signing_key(monkeypatch).sign(sign if sign is not None else blob)


_MANIFEST_URL = "https://dl/SHA256SUMS"


def _manifest_assets() -> list[dict]:
    """The release's signed SHA256SUMS pair, as release assets (FIBR-0169)."""
    return [
        {"name": "SHA256SUMS", "browser_download_url": _MANIFEST_URL},
        {"name": "SHA256SUMS.sig", "browser_download_url": _MANIFEST_URL + ".sig"},
    ]


def _line(blob: bytes, name: str) -> str:
    """One SHA256SUMS line, in gen-checksums.sh's `<sha256>  <name>` form."""
    return f"{hashlib.sha256(blob).hexdigest()}  {name}"


def _manifest(priv: Ed25519PrivateKey, *lines: str) -> dict[str, bytes]:
    """The fetcher blobs for a SHA256SUMS holding *lines*, signed by *priv*."""
    body = "".join(f"{line}\n" for line in lines).encode()
    return {_MANIFEST_URL: body, _MANIFEST_URL + ".sig": priv.sign(body)}


def _info(version: str, asset_url: str, sig_url: str) -> UpdateInfo:
    return UpdateInfo(
        version=version,
        asset_url=asset_url,
        sig_url=sig_url,
        notes="notes",
        manifest_url=_MANIFEST_URL,
        manifest_sig_url=_MANIFEST_URL + ".sig",
    )


def test_INV4_good_signature_returns_verified_path(monkeypatch, tmp_path):
    blob = b"REAL-APPIMAGE-BYTES"
    priv = _signing_key(monkeypatch)
    fetcher = _FakeFetcher(
        blobs={
            "https://dl/finbreak-0.1.1-x86_64.AppImage": blob,
            "https://dl/finbreak-0.1.1-x86_64.AppImage.sig": priv.sign(blob),
        }
        | _manifest(priv, _line(blob, "finbreak-0.1.1-x86_64.AppImage"))
    )
    installer = AppImageInstaller(tmp_path / "app.AppImage")
    svc = _service(tmp_path, installer=installer, fetcher=fetcher)
    update_info = _info(
        "0.1.1",
        "https://dl/finbreak-0.1.1-x86_64.AppImage",
        "https://dl/finbreak-0.1.1-x86_64.AppImage.sig",
    )
    verified = svc.download_and_verify(update_info)
    assert verified.read_bytes() == blob
    assert verified.parent == tmp_path  # staged next to $APPIMAGE (same fs, INV-5)


def test_FIBR0170_installs_the_verified_buffer_not_the_re_read_download(
    monkeypatch, tmp_path
):
    """The path handed to the installer must hold the bytes we VERIFIED, freshly
    written from memory — not the download temp we re-read them from, which has
    sat on disk since the transfer began (FIBR-0170). So the returned path is a
    DIFFERENT file from the download dest, and the download temp is gone."""
    blob = b"REAL-APPIMAGE-BYTES"
    priv = _signing_key(monkeypatch)
    fetcher = _FakeFetcher(
        blobs={"https://dl/app": blob, "https://dl/sig": priv.sign(blob)}
        | _manifest(priv, _line(blob, "finbreak-0.1.1-x86_64.AppImage"))
    )
    installer = AppImageInstaller(tmp_path / "app.AppImage")
    svc = _service(tmp_path, installer=installer, fetcher=fetcher)
    info = _info("0.1.1", "https://dl/app", "https://dl/sig")

    verified = svc.download_and_verify(info)

    downloaded = fetcher.dests["https://dl/app"]
    assert verified != downloaded  # a fresh temp, written from the verified buffer
    assert not downloaded.exists()  # the re-read download temp is cleaned up
    assert verified.read_bytes() == blob
    assert verified.parent == tmp_path  # still same-fs as $APPIMAGE (INV-5)
    # exactly one temp survives — the one being installed
    assert list(tmp_path.glob("finbreak-update-*")) == [verified]


def _dv_service(monkeypatch, tmp_path, priv, blob, sig):
    # The manifest is trusted and names the served bytes, so the per-file .sig is
    # the only thing that can refuse.
    fetcher = _FakeFetcher(
        blobs={
            "https://dl/app": blob,
            "https://dl/sig": sig,
        }
        | _manifest(priv, _line(blob, "finbreak-0.1.1-x86_64.AppImage"))
    )
    installer = AppImageInstaller(tmp_path / "app.AppImage")
    svc = _service(tmp_path, installer=installer, fetcher=fetcher)
    info = _info("0.1.1", "https://dl/app", "https://dl/sig")
    return svc, info


def test_INV4_tampered_blob_rejected_and_temp_removed(monkeypatch, tmp_path):
    blob = b"REAL-APPIMAGE-BYTES"
    priv = _signing_key(monkeypatch)
    served = blob + b"!"  # 1-byte tamper
    svc, info = _dv_service(monkeypatch, tmp_path, priv, served, priv.sign(blob))
    with pytest.raises(UpdateVerificationError):
        svc.download_and_verify(info)
    # no temp left behind in the $APPIMAGE directory
    assert list(tmp_path.glob("finbreak-update-*")) == []


def test_INV4_tampered_signature_rejected(monkeypatch, tmp_path):
    blob = b"REAL-APPIMAGE-BYTES"
    priv = _signing_key(monkeypatch)
    sig = priv.sign(blob)
    forged = bytes((sig[0] ^ 0x01,)) + sig[1:]  # flip one sig bit
    svc, info = _dv_service(monkeypatch, tmp_path, priv, blob, forged)
    with pytest.raises(UpdateVerificationError):
        svc.download_and_verify(info)
    assert list(tmp_path.glob("finbreak-update-*")) == []


# --------------------------------------------------------------------------- #
# FIBR-0169 — the signed SHA256SUMS binds version and platform
# (docs/specs/FIBR-0169-signed-manifest-binding.md)
# --------------------------------------------------------------------------- #
_APPIMAGE = "finbreak-0.1.1-x86_64.AppImage"
_APPIMAGE_URL = f"https://dl/{_APPIMAGE}"


class _RecordingFetcher(_FakeFetcher):
    """A _FakeFetcher that records each download's cap and can fail one URL the
    way update_fetch does when a body stops short."""

    def __init__(self, *args, fail_url=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.caps: dict[str, int] = {}
        self.fail_url = fail_url

    def download(self, url, dest, *, max_bytes, timeout, on_progress=None):
        self.caps[url] = max_bytes
        if url == self.fail_url:
            raise ValueError("download ended early: 4 of 8 bytes")
        return super().download(
            url, dest, max_bytes=max_bytes, timeout=timeout, on_progress=on_progress
        )


def _manifest_case(monkeypatch, tmp_path, blob, *lines, manifest_key=None, **fetch):
    """A release whose AppImage and .sig are genuine under the trusted key, so the
    per-file check passes and only the manifest can refuse."""
    priv = _signing_key(monkeypatch)
    fetcher = _RecordingFetcher(
        blobs={_APPIMAGE_URL: blob, _APPIMAGE_URL + ".sig": priv.sign(blob)}
        | _manifest(manifest_key or priv, *lines),
        **fetch,
    )
    svc = _service(
        tmp_path,
        installer=AppImageInstaller(tmp_path / "app.AppImage"),
        fetcher=fetcher,
    )
    return svc, _info("0.1.1", _APPIMAGE_URL, _APPIMAGE_URL + ".sig"), fetcher


def test_FIBR0169_INV1_a_release_without_its_signed_manifest_is_not_offered(
    tmp_path,
):
    """Every leg keeps the AppImage and its .sig, so _select_assets alone would
    offer it: only the manifest rule can say no."""
    for missing in ("SHA256SUMS", "SHA256SUMS.sig"):
        release = _release("v0.1.1")
        release["assets"] = [a for a in release["assets"] if a["name"] != missing]
        svc = _enabled_service(tmp_path, release)
        assert svc.check_for_update() is None, f"offered without {missing}"
    doubled = _release("v0.1.1")
    doubled["assets"] += _manifest_assets()
    assert _enabled_service(tmp_path, doubled).check_for_update() is None

    info = _enabled_service(tmp_path, _release("v0.1.1")).check_for_update()
    assert info is not None
    assert (info.manifest_url, info.manifest_sig_url) == (
        _MANIFEST_URL,
        _MANIFEST_URL + ".sig",
    )


def test_FIBR0169_INV2_a_manifest_the_release_key_did_not_sign_is_refused(
    monkeypatch, tmp_path
):
    blob = b"REAL-APPIMAGE-BYTES"
    svc, info, _ = _manifest_case(
        monkeypatch,
        tmp_path,
        blob,
        _line(blob, _APPIMAGE),
        manifest_key=Ed25519PrivateKey.generate(),
    )
    with pytest.raises(UpdateVerificationError):
        svc.download_and_verify(info)
    assert list(tmp_path.glob("finbreak-update-*")) == []


@pytest.mark.parametrize(
    "case",
    ["downgrade", "platform-swap", "duplicate-line"],
)
def test_FIBR0169_INV3_the_manifest_must_name_this_version_and_these_bytes(
    monkeypatch, tmp_path, case
):
    """(a) a genuine older artifact: its own hash, the older name — only the
    name/version rule can refuse. (b) the .exe's bytes, signed as the real .exe
    is, under the AppImage's name — the per-file .sig passes and only the hash
    differs. (c) the expected name on two lines."""
    appimage, exe = b"REAL-APPIMAGE-BYTES", b"REAL-EXE-BYTES"
    if case == "downgrade":
        blob, lines = appimage, [_line(appimage, "finbreak-0.1.0-x86_64.AppImage")]
    elif case == "platform-swap":
        blob = exe
        lines = [_line(appimage, _APPIMAGE), _line(exe, "finbreak-0.1.1-x86_64.exe")]
    else:
        blob, lines = appimage, [_line(appimage, _APPIMAGE), _line(appimage, _APPIMAGE)]
    svc, info, _ = _manifest_case(monkeypatch, tmp_path, blob, *lines)
    with pytest.raises(UpdateVerificationError):
        svc.download_and_verify(info)
    assert list(tmp_path.glob("finbreak-update-*")) == []


def test_FIBR0169_INV3_INV4_a_matching_line_installs_and_other_lines_are_ignored(
    monkeypatch, tmp_path
):
    """The passing legs: a guard against an over-strict check, so they pass
    before and after the change (spec § 7)."""
    blob = b"REAL-APPIMAGE-BYTES"
    for lines in (
        [_line(blob, _APPIMAGE)],
        ["# finbreak release manifest", _line(blob, _APPIMAGE)],
    ):
        svc, info, _ = _manifest_case(monkeypatch, tmp_path, blob, *lines)
        verified = svc.download_and_verify(info)
        assert verified.read_bytes() == blob, lines
        verified.unlink()


def test_FIBR0169_INV5_the_manifest_is_capped_and_its_failure_is_a_download_error(
    monkeypatch, tmp_path
):
    from finbreak.services import update as update_mod

    blob = b"REAL-APPIMAGE-BYTES"
    svc, info, fetcher = _manifest_case(
        monkeypatch, tmp_path, blob, _line(blob, _APPIMAGE)
    )
    svc.download_and_verify(info).unlink()
    assert fetcher.caps[_MANIFEST_URL] == update_mod._MAX_MANIFEST_BYTES

    svc, info, _ = _manifest_case(
        monkeypatch, tmp_path, blob, _line(blob, _APPIMAGE), fail_url=_MANIFEST_URL
    )
    with pytest.raises(UpdateDownloadError):
        svc.download_and_verify(info)
    assert list(tmp_path.glob("finbreak-update-*")) == []


# --------------------------------------------------------------------------- #
# INV-9 / D7 — the prompt (non-blocking, three signals, busy state) + workers
# --------------------------------------------------------------------------- #
def test_INV9_update_dialog_never_uses_exec():
    """The FIBR-0065 grep leg: the prompt must never open a nested event loop."""
    from pathlib import Path

    import finbreak.ui.update_dialog as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    # Both re-enter the event loop; processEvents carries no .exec( token
    # (the dialog_lifecycle INV-1 pattern, FIBR-0085 INV-6).
    assert not re.search(r"\.exec\(|processEvents", source)


def _prompt(qtbot):
    from finbreak.ui.update_dialog import UpdateDialog

    dialog = UpdateDialog("0.1.0", "0.1.1", "notes", None)
    qtbot.addWidget(dialog)
    return dialog


def _click(qtbot, button) -> None:
    from PySide6.QtCore import Qt

    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)


def test_prompt_later_emits_and_does_not_persist(qtbot, window_ini):
    dialog = _prompt(qtbot)
    with qtbot.waitSignal(dialog.later, timeout=30_000):
        _click(qtbot, dialog._later_button)
    assert not window_ini.exists(), "Later must persist nothing"


def test_prompt_skip_emits_and_leaves_persisting_to_the_shell(qtbot, window_ini):
    dialog = _prompt(qtbot)
    with qtbot.waitSignal(dialog.skip, timeout=30_000):
        _click(qtbot, dialog._skip_button)
    # The shell records the skip (test_D15_skip_persists_...); the prompt does not.
    assert not window_ini.exists(), "the prompt itself must persist nothing"


def test_prompt_shows_release_notes_inline(qtbot):
    from PySide6.QtWidgets import QPushButton, QTextBrowser

    from finbreak.ui.update_dialog import UpdateDialog

    dialog = UpdateDialog("0.1.4", "0.1.5", "### Fixed\n- Reopens itself now", None)
    qtbot.addWidget(dialog)

    notes = dialog.findChild(QTextBrowser, "update_notes")
    assert notes is not None
    assert "Reopens itself now" in notes.toPlainText()  # the body is shown inline
    assert not notes.isHidden()
    assert notes.openExternalLinks() is False  # read-only, no egress on a link click
    # the old "What's new" browser button is gone
    assert all(b.text() != "What's new" for b in dialog.findChildren(QPushButton))


def test_FIBR0493_release_notes_load_no_local_image(qtbot, tmp_path):
    """Release notes are attacker-controlled (FIBR-0169 § 5): an image link in
    them must not make the dialog read a local file (or, on Windows, a UNC
    share), whether written as markdown or as raw HTML."""
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtWidgets import QTextBrowser

    from finbreak.ui.update_dialog import UpdateDialog

    image_path = tmp_path / "pixel.png"
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    assert image.save(str(image_path))
    url = QUrl.fromLocalFile(str(image_path))
    notes = f'![x]({url.toString()})\n\n<img src="{url.toString()}">'

    dialog = UpdateDialog("0.1.4", "0.1.5", notes, None)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)

    browser = dialog.findChild(QTextBrowser, "update_notes")
    assert browser is not None
    # Read from the text itself: the document answers every resource lookup with
    # nothing, so asking it for the image cannot tell whether one is still there.
    assert _image_names(browser.document()) == []


def _image_names(document) -> list[str]:
    """The images the document would lay out, by name."""
    names: list[str] = []
    block = document.begin()
    while block.isValid():
        fragments = block.begin()
        while not fragments.atEnd():
            form = fragments.fragment().charFormat()
            if form.isImageFormat():
                names.append(form.toImageFormat().name())
            fragments += 1
        block = block.next()
    return names


def test_FIBR0493_release_notes_never_ask_for_an_image(qtbot, tmp_path, monkeypatch):
    """Laying out an image reads its file. Building and showing the prompt asks
    for none, so neither does parsing the notes before the images are removed."""
    from PySide6.QtCore import QUrl

    from finbreak.ui import update_dialog

    asked: list[str] = []
    monkeypatch.setattr(
        update_dialog._NoResourceDocument,
        "loadResource",
        lambda self, type, name: asked.append(str(name)),
    )
    url = QUrl.fromLocalFile(str(tmp_path / "pixel.png")).toString()
    dialog = update_dialog.UpdateDialog(
        "0.1.4", "0.1.5", f'text ![x]({url})\n\n<img src="{url}">', None
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    dialog.grab()  # paint it, which is when the text is laid out

    assert asked == [], asked


def test_FIBR0493_release_notes_show_angle_brackets_as_text(qtbot):
    """A note such as "Transfer to <account>" shows the brackets, not an
    empty HTML tag: the notes are markdown with HTML switched off."""
    from PySide6.QtWidgets import QTextBrowser

    from finbreak.ui.update_dialog import UpdateDialog

    dialog = UpdateDialog("0.1.4", "0.1.5", "Transfer to <account> now", None)
    qtbot.addWidget(dialog)

    browser = dialog.findChild(QTextBrowser, "update_notes")
    assert browser is not None
    assert "Transfer to <account> now" in browser.toPlainText()


def test_prompt_hides_notes_when_body_empty(qtbot):
    from PySide6.QtWidgets import QTextBrowser

    from finbreak.ui.update_dialog import UpdateDialog

    dialog = UpdateDialog("0.1.4", "0.1.5", "   ", None)  # blank/whitespace body
    qtbot.addWidget(dialog)

    notes = dialog.findChild(QTextBrowser, "update_notes")
    assert notes is None or notes.isHidden()  # no empty panel


def _busy_prompt(qtbot):
    """A shown prompt after a click on Update now, checked still open.

    ``result() == 0`` cannot show that: it is also ``Rejected``, so a prompt
    that closed would pass. Visible, with ``finished`` never fired, can."""
    dialog = _prompt(qtbot)
    dialog.show()
    qtbot.waitExposed(dialog)
    finished: list[int] = []
    dialog.finished.connect(finished.append)
    with qtbot.waitSignal(dialog.update_now, timeout=30_000):
        _click(qtbot, dialog._update_button)
    assert not dialog.isHidden(), "Update now closed the prompt"
    assert finished == [], f"Update now finished the prompt with {finished}"
    return dialog


def test_INV9_prompt_update_now_emits_and_stays_open_busy(qtbot, window_ini):
    dialog = _busy_prompt(qtbot)  # it stays open in the busy state (D15)
    assert not dialog._later_button.isEnabled()  # buttons disabled while busy
    assert not dialog._update_button.isEnabled()
    assert not window_ini.exists(), "Update now must persist nothing"


def test_esc_and_close_cannot_hide_the_prompt_mid_download(qtbot):
    """Full audit 2026-09-27 row 40 (code lane 12) — only the three buttons were
    disabled while busy. Esc and the title-bar close still reached ``reject()``,
    which HID the prompt; the shell kept it as its live dialog, so the finished
    download swapped the binary and relaunched with nothing on screen — an
    unannounced restart for a user who meant "cancel". D15: the prompt stays open
    until the install relaunches or an error tears it down."""
    from PySide6.QtCore import Qt

    dialog = _prompt(qtbot)
    dialog.show()
    qtbot.waitExposed(dialog)
    dialog._on_update_now()
    # A "later" here would have the shell tear the prompt down mid-download.
    emitted: list[str] = []
    dialog.later.connect(lambda: emitted.append("later"))
    dialog.skip.connect(lambda: emitted.append("skip"))

    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.isVisible(), "Esc hid the busy prompt"
    dialog.close()  # the title-bar close button
    assert dialog.isVisible(), "the close button hid the busy prompt"
    assert dialog.result() == 0
    assert emitted == [], f"dismissing a busy prompt emitted {emitted}"


def test_esc_before_the_download_is_later_not_a_hidden_prompt(qtbot):
    """The same slot, before the busy state: Esc hid the prompt without emitting
    ``later``, so the shell kept a hidden modal as its dialog. Esc and close now
    mean Later, which the shell tears down."""
    from PySide6.QtCore import Qt

    for dismiss in ("esc", "close"):
        dialog = _prompt(qtbot)
        dialog.show()
        qtbot.waitExposed(dialog)
        with qtbot.waitSignal(dialog.later, timeout=30_000):
            if dismiss == "esc":
                qtbot.keyClick(dialog, Qt.Key.Key_Escape)
            else:
                dialog.close()


def test_FIBR0108_prompt_bar_goes_determinate_on_a_known_size(qtbot):
    """A download that advertises its size drives a real percentage bar; before
    the first report the bar is still the indeterminate busy one (FIBR-0108)."""
    dialog = _busy_prompt(qtbot)
    assert (dialog._busy.minimum(), dialog._busy.maximum()) == (0, 0)  # busy

    dialog.set_progress(512, 2048)

    assert (dialog._busy.minimum(), dialog._busy.maximum()) == (0, 2048)
    assert dialog._busy.value() == 512


def test_FIBR0108_prompt_bar_stays_indeterminate_when_size_unknown(qtbot):
    """No Content-Length ⇒ total 0 ⇒ the bar keeps its striped busy look rather
    than jumping to a made-up denominator (FIBR-0108)."""
    dialog = _busy_prompt(qtbot)
    dialog.set_progress(512, 0)
    assert (dialog._busy.minimum(), dialog._busy.maximum()) == (0, 0)


def test_prompt_shows_both_versions(qtbot):
    from PySide6.QtWidgets import QLabel

    dialog = _prompt(qtbot)
    texts = " ".join(label.text() for label in dialog.findChildren(QLabel))
    assert "0.1.0" in texts and "0.1.1" in texts


def _as_update_service(double: object) -> UpdateService:
    """A hand-written stand-in typed as the ``UpdateService`` a worker or the shell
    takes: a deliberate test double that carries only the methods the caller uses."""
    return cast(UpdateService, double)


def _as_installer(double: object) -> Installer:
    """A hand-written stand-in typed as the ``Installer`` the shell takes (it
    lacks ``asset_suffix``, which the shell never calls in these tests)."""
    return cast(Installer, double)


class _StubCheckService:
    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error

    def check_for_update(self, *, force=False):
        if self._error is not None:
            raise self._error
        return self._result


def test_D7_check_worker_emits_found(qtbot):
    from finbreak.ui._update_worker import UpdateCheckWorker

    info = UpdateInfo("0.1.1", "a", "b", "c", "d", "e")
    worker = UpdateCheckWorker(_as_update_service(_StubCheckService(result=info)))
    seen: list = []
    worker.found.connect(lambda i: seen.append(("found", i)))
    worker.none.connect(lambda: seen.append(("none",)))
    worker.run()
    assert seen == [("found", info)]


def test_D7_check_worker_emits_none(qtbot):
    from finbreak.ui._update_worker import UpdateCheckWorker

    worker = UpdateCheckWorker(_as_update_service(_StubCheckService(result=None)))
    seen: list = []
    worker.found.connect(lambda i: seen.append("found"))
    worker.none.connect(lambda: seen.append("none"))
    worker.run()
    assert seen == ["none"]


def test_D7_check_worker_emits_failed_on_unexpected_error(qtbot):
    from finbreak.ui._update_worker import UpdateCheckWorker

    worker = UpdateCheckWorker(
        _as_update_service(_StubCheckService(error=RuntimeError("boom")))
    )
    seen: list = []
    worker.failed.connect(lambda exc: seen.append(exc))
    worker.run()
    assert isinstance(seen[0], RuntimeError)


class _StubDownloadService:
    def __init__(self, path=None, error=None, chunks=()):
        self._path = path
        self._error = error
        self._chunks = chunks  # (received, total) pairs to report back

    def download_and_verify(self, info, *, on_progress=None):
        for received, total in self._chunks:
            if on_progress is not None:
                on_progress(received, total)
        if self._error is not None:
            raise self._error
        return self._path


def test_FIBR0108_download_worker_relays_progress(qtbot, tmp_path):
    """The worker forwards the service's per-chunk report as a Qt signal, so the
    bar advances off the GUI thread without the dialog touching the network layer
    (FIBR-0108)."""
    from finbreak.ui._update_worker import DownloadWorker

    service = _StubDownloadService(path=tmp_path / "v", chunks=[(10, 100), (100, 100)])
    worker = DownloadWorker(
        _as_update_service(service), UpdateInfo("0.1.1", "", "", "", "", "")
    )
    seen: list[tuple[int, int]] = []
    worker.progress.connect(lambda received, total: seen.append((received, total)))
    worker.run()
    assert seen == [(10, 100), (100, 100)]


def test_D7_download_worker_emits_ready(qtbot, tmp_path):
    from finbreak.ui._update_worker import DownloadWorker

    verified = tmp_path / "verified.AppImage"
    worker = DownloadWorker(
        _as_update_service(_StubDownloadService(path=verified)),
        UpdateInfo("0.1.1", "", "", "", "", ""),
    )
    seen: list = []
    worker.ready.connect(lambda p: seen.append(p))
    worker.run()
    assert seen == [verified]


def test_D7_download_worker_emits_failed(qtbot):
    from finbreak.ui._update_worker import DownloadWorker

    worker = DownloadWorker(
        _as_update_service(_StubDownloadService(error=UpdateVerificationError("bad"))),
        UpdateInfo("0.1.1", "", "", "", "", ""),
    )
    seen: list = []
    worker.failed.connect(lambda exc: seen.append(exc))
    worker.run()
    assert isinstance(seen[0], UpdateVerificationError)


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_FIBR0550_a_full_disk_log_after_a_failed_windows_spawn_still_explains(
    monkeypatch, tmp_path
):
    """close() writes the buffered line again, so on a full disk it raised a raw
    OSError in place of the UpdateError, and the user saw no message at all."""
    exe = tmp_path / "finbreak.exe"
    exe.write_bytes(b"OLD-EXE")
    new_file = tmp_path / "finbreak-update-xyz.exe"
    new_file.write_bytes(b"NEW-EXE")

    def boom_popen(*a, **k):
        raise OSError("access denied")

    monkeypatch.setattr(update_installer.subprocess, "Popen", boom_popen)
    monkeypatch.setattr(
        update_installer,
        "_relaunch_log_handle",
        lambda: open("/dev/full", "w", encoding="utf-8"),
    )
    raised: BaseException | None = None
    try:
        WindowsInstaller(exe).apply(new_file, lambda: None)
    except Exception as exc:
        raised = exc
    assert isinstance(raised, UpdateError), f"the log's error won: {raised!r}"


@pytest.mark.parametrize("platform", ["linux", "windows"])
def test_FIBR0550_a_failed_install_explains_even_if_the_temp_stays(
    monkeypatch, tmp_path, platform
):
    def boom(*a, **k):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(update_installer.subprocess, "Popen", boom)
    monkeypatch.setattr(update_installer.os, "replace", boom)
    monkeypatch.setattr(update_installer, "_relaunch_log_path", lambda: None)
    target = tmp_path / "app"
    new_file = tmp_path / "finbreak-update-x"
    new_file.write_bytes(b"NEW")
    installer: Installer = (
        AppImageInstaller(target) if platform == "linux" else WindowsInstaller(target)
    )
    _undeletable(monkeypatch, tmp_path)
    raised: BaseException | None = None
    try:
        installer.apply(new_file, lambda: None)
    except Exception as exc:
        raised = exc
    assert isinstance(raised, UpdateError), f"the cleanup's error won: {raised!r}"


# --------------------------------------------------------------------------- #
# D15 / INV-9 — the shell's pending-offer lifecycle + Settings checkbox
# --------------------------------------------------------------------------- #
from PySide6.QtWidgets import QCheckBox  # noqa: E402

from conftest import _PW  # noqa: E402
from finbreak.services.auth import AuthService  # noqa: E402
from finbreak.ui.main_window import MainWindow  # noqa: E402
from finbreak.ui.settings import SettingsDialog  # noqa: E402
from finbreak.ui.update_dialog import UpdateDialog  # noqa: E402


@pytest.fixture
def service(paths):
    svc = AuthService(*paths)
    svc.first_run(bytearray(_PW), "ZAR")
    yield svc
    svc.lock()


class _FakeUpdateService:
    """A stand-in UpdateService the shell can be built with — no network, no
    QSettings — so the D15 lifecycle can be driven deterministically."""

    def __init__(self, info=None, enabled=True, verified_path=None):
        self._info = info
        self._enabled = enabled
        self._verified_path = verified_path
        self.skipped: list[str] = []

    def is_enabled(self):
        return self._enabled

    def set_enabled(self, enabled):
        self._enabled = enabled

    def check_for_update(self, *, force=False):
        return self._info

    def skip_version(self, version):
        self.skipped.append(version)

    def download_and_verify(self, info):
        return self._verified_path


class _FakeInstaller:
    def __init__(self, target):
        self._target = target
        self.applied: list = []

    def can_self_update(self):
        return True

    def target_path(self):
        return self._target

    def apply(self, new_file, on_before_exec):
        self.applied.append((new_file, on_before_exec))


class _BlockingDownloadService:
    """download_and_verify blocks until released, then either reports progress
    (the real fetch loop does, per chunk) or returns a verified temp file."""

    def __init__(self, path, *, report_progress):
        import threading

        self.entered = threading.Event()
        self.release = threading.Event()
        self._path = path
        self._report_progress = report_progress
        self.completed = False

    def download_and_verify(self, info, *, on_progress=None):
        self.entered.set()
        self.release.wait(10)
        if self._report_progress and on_progress is not None:
            on_progress(1, 2)
        self.completed = True  # the transfer ran to its end
        self._path.write_bytes(b"verified")
        return self._path


@pytest.mark.parametrize("report_progress", [True, False], ids=["mid", "done"])
def test_FIBR0392_an_interrupted_download_leaves_no_file_and_says_nothing(
    qtbot, tmp_path, report_progress
):
    """Full audit 2026-09-27 (FIBR-0392, code lane 12): at shutdown the drain
    requests interruption and detaches a worker that outlasts it, with its
    signals blocked -- but the worker never checked, so the download ran on and
    its verified temp stayed beside the binary with nobody to install or delete
    it. Interrupted mid-download it aborts; finished anyway, it deletes."""
    from finbreak.ui._update_worker import DownloadWorker

    verified = tmp_path / "finbreak-update-x.AppImage"
    service = _BlockingDownloadService(verified, report_progress=report_progress)
    worker = DownloadWorker(_as_update_service(service), _sample_info())
    seen: list = []
    worker.ready.connect(lambda p: seen.append(("ready", p)))
    worker.failed.connect(lambda e: seen.append(("failed", e)))
    worker.start()
    assert service.entered.wait(5)
    worker.requestInterruption()
    service.release.set()
    assert worker.wait(5000)
    qtbot.wait(50)
    assert seen == [], f"an interrupted download still reported: {seen}"
    if report_progress:
        assert not service.completed, "the download ran on past the interruption"
    else:
        assert not verified.exists(), "the verified temp outlived the interruption"


class _NotReadyInstaller(_FakeInstaller):
    """An installer present on this platform that says it cannot self-update."""

    def can_self_update(self):
        return False


def test_an_installer_that_cannot_self_update_leaves_the_updater_inert(
    qtbot, service, tmp_path, monkeypatch
):
    """Full audit 2026-09-27 (FIBR-0392, code lane 12, High): every gate asked
    only whether an installer EXISTED, so can_self_update() -- promised by
    FIBR-0054 D6 and asked by is_update_supported() -- was never consulted and
    an installer answering False changed nothing. Service and shell both."""
    import finbreak.ui.main_window as mw

    fetcher = _FakeFetcher(release=_release("v0.1.1"))
    svc = _service(
        tmp_path, installer=_NotReadyInstaller(tmp_path / "a"), fetcher=fetcher
    )
    svc.set_enabled(True)
    assert svc.check_for_update(force=True) is None
    assert fetcher.fetch_calls == 0, "a check ran for an installer that said no"

    started: list = []

    def _record_start(*a, **k):
        started.append(a)
        return _NoWorker()

    monkeypatch.setattr(mw, "UpdateCheckWorker", _record_start)
    told: list = []

    def _record_information(*a, **k):
        told.append(a)

    monkeypatch.setattr(mw.QMessageBox, "information", _record_information)
    window, _ = _updater_shell(
        qtbot,
        service,
        info=_sample_info(),
        installer=_NotReadyInstaller(tmp_path / "b"),
    )
    window._enter_unlocked()
    window._maybe_check_for_update()
    assert started == [], "the launch check started anyway"
    window._check_for_updates_now()
    assert started == [] and len(told) == 1, "the manual check did not say so"


class _NoWorker:
    """Stands in for UpdateCheckWorker; a gate that works never builds one."""

    def __getattr__(self, name):
        raise AssertionError(f"UpdateCheckWorker.{name} used by an inert updater")


def _updater_shell(qtbot, service, *, info=None, enabled=True, installer=None):
    updater = _FakeUpdateService(info=info, enabled=enabled)
    window = MainWindow(
        service,
        update_service=_as_update_service(updater),
        installer=None if installer is None else _as_installer(installer),
    )
    qtbot.addWidget(window)
    return window, updater


def _sample_info():
    return _info("0.1.1", "https://dl/app", "https://dl/sig")


def test_D15_found_while_locked_defers_offer_until_unlock(qtbot, service, tmp_path):
    info = _sample_info()
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    window, _ = _updater_shell(qtbot, service, info=info, installer=installer)

    # a found result arrives while the shell is still locked (unlock dialog open)
    window._on_update_found(info)
    assert window._pending_update is info
    assert not isinstance(window._dialog, UpdateDialog)  # no prompt over the lock

    # unlocking releases the held offer
    window._enter_unlocked()
    assert isinstance(window._dialog, UpdateDialog)
    assert window._pending_update is None  # shown at most once


def test_D15_skip_persists_and_no_reprompt_after_relock(qtbot, service, tmp_path):
    info = _sample_info()
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    window, updater = _updater_shell(qtbot, service, info=info, installer=installer)

    window._enter_unlocked()
    window._on_update_found(info)
    assert isinstance(window._dialog, UpdateDialog)
    window._on_update_skip()
    assert updater.skipped == ["0.1.1"]
    assert not isinstance(window._dialog, UpdateDialog)  # torn down
    assert window._pending_update is None  # cleared on skip

    # A REAL re-lock / re-unlock round-trip must re-show nothing this launch (D15 —
    # shown at most once; the found result was consumed on skip). Drive the full
    # cycle, not just _maybe_show_pending_offer(), so the _enter_unlocked tail is
    # what proves the silence.
    window._lock()
    assert service.unlock(bytearray(_PW)) is True
    window._enter_unlocked()  # its tail calls _maybe_show_pending_offer()
    assert window._pending_update is None
    assert not isinstance(window._dialog, UpdateDialog)


def test_INV9_download_ready_after_prompt_gone_does_not_apply(qtbot, service, tmp_path):
    info = _sample_info()
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    verified = tmp_path / "finbreak-update-abc.AppImage"
    verified.write_bytes(b"NEW")
    window, _ = _updater_shell(qtbot, service, info=info, installer=installer)

    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    assert isinstance(prompt, UpdateDialog), "no update prompt was shown"
    window._teardown_dialog()  # an auto-lock tears the prompt down mid-download

    window._on_download_ready(verified, prompt)
    assert installer.applied == []  # INV-9: the stale result is dropped
    assert not verified.exists()  # ...and the orphan temp is unlinked


def test_download_failed_while_prompt_live_warns_and_closes(
    qtbot, service, tmp_path, monkeypatch
):
    info = _sample_info()
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    window, _ = _updater_shell(qtbot, service, info=info, installer=installer)
    warned: list = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning", lambda *a, **k: warned.append(a)
    )

    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    assert isinstance(prompt, UpdateDialog), "no update prompt was shown"

    window._on_download_failed(RuntimeError("boom"), prompt)
    assert warned  # the user is told they're still on the current version (INV-11)
    assert not isinstance(window._dialog, UpdateDialog)  # the busy prompt is closed


def test_a_dropped_download_and_a_bad_signature_tell_the_user_different_things(
    qtbot, service, tmp_path, monkeypatch
):
    """Full audit 2026-09-27 row 38 (delivery C5) — the service told a dropped
    download from a bad signature (FIBR-0327), and the shell threw the difference
    away: both showed "The update could not be installed". A flaky connection read
    like any failure, and a tampered file raised no alarm at all.

    Each exception comes from the real ``download_and_verify`` — the dropped one
    through the real ``update_fetch`` with a server that sends half what it
    promised — and each is handed to the shell's own failure slot.
    """
    asset = "https://dl/finbreak-0.1.1-x86_64.AppImage"
    info = _info("0.1.1", asset, asset + ".sig")
    payload = b"HALF-AN-APPIMAGE"

    def failure(fetcher) -> Exception:
        svc = _service(
            tmp_path,
            installer=AppImageInstaller(tmp_path / "a.AppImage"),
            fetcher=fetcher,
        )
        with pytest.raises(UpdateError) as caught:
            svc.download_and_verify(info)
        return caught.value

    with monkeypatch.context() as scoped:
        scoped.setattr(
            update_fetch.urllib.request,
            "urlopen",
            _fake_urlopen(payload, {"Content-Length": str(len(payload) * 2)}),
        )
        dropped = failure(update_fetch)
    _signing_setup(monkeypatch, payload, sign=b"something else")
    tampered = failure(
        _FakeFetcher(
            blobs={asset: payload, asset + ".sig": b"x" * 64}
            | _manifest(Ed25519PrivateKey.generate(), _line(payload, "unused"))
        )
    )

    shown: dict[str, str] = {}
    for name, exc in (("dropped", dropped), ("tampered", tampered)):
        window, _ = _updater_shell(
            qtbot, service, info=info, installer=_FakeInstaller(tmp_path / "b")
        )
        texts: list[str] = []
        monkeypatch.setattr(
            "finbreak.ui.main_window.QMessageBox.warning",
            lambda _p, _t, text, *a, _texts=texts, **k: _texts.append(text),
        )
        window._enter_unlocked()
        window._on_update_found(info)
        window._on_download_failed(exc, window._dialog)
        assert len(texts) == 1, name
        shown[name] = texts[0]

    assert shown["dropped"] != shown["tampered"]
    assert "did not download completely" in shown["dropped"], shown["dropped"]
    assert "security check" not in shown["dropped"], shown["dropped"]
    assert "security check" in shown["tampered"], shown["tampered"]
    assert "tampered" in shown["tampered"], shown["tampered"]
    for text in shown.values():
        assert "still on the current version" in text, text


class _FullDiskFile:
    """A download temp on a full disk: opening works, every write raises."""

    def __enter__(self) -> _FullDiskFile:
        return self

    def __exit__(self, *exc) -> None:
        return None

    def write(self, data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FullOnCloseFile(_FullDiskFile):
    """The same disk where only close() notices, as NFS and quotas do."""

    def __exit__(self, *exc) -> None:
        self.close()

    def write(self, data: bytes) -> int:
        return len(data)

    def close(self) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")


def _full_disk_open() -> None:
    """The same disk refusing to create the file at all."""
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize(
    "disk_file", [_FullDiskFile, _FullOnCloseFile, _full_disk_open]
)
def test_FIBR0500_a_full_disk_during_the_download_says_disk_not_connection(
    qtbot, service, tmp_path, monkeypatch, disk_file
):
    """full-review 2026-11-28 lane 04: the disk writes run while the service
    counts a failure as the download's, so a full disk was reported as a
    dropped connection ("try again later") when the fix is to free space
    (FIBR-0054 INV-5 names ENOSPC as a disk failure)."""
    asset = "https://dl/finbreak-0.1.1-x86_64.AppImage"
    info = _info("0.1.1", asset, asset + ".sig")
    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", _fake_urlopen(b"AN-APPIMAGE")
    )
    monkeypatch.setattr(
        update_fetch, "open", lambda *a, **k: disk_file(), raising=False
    )
    svc = _service(
        tmp_path,
        installer=AppImageInstaller(tmp_path / "a.AppImage"),
        fetcher=update_fetch,
    )
    with pytest.raises(UpdateError) as caught:
        svc.download_and_verify(info)
    assert not isinstance(caught.value, UpdateDownloadError), (
        f"a full disk was called a dropped connection: {caught.value!r}"
    )

    window, _ = _updater_shell(
        qtbot, service, info=info, installer=_FakeInstaller(tmp_path / "b")
    )
    texts: list[str] = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning",
        lambda _p, _t, text, *a, **k: texts.append(text),
    )
    window._enter_unlocked()
    window._on_update_found(info)
    window._on_download_failed(caught.value, window._dialog)

    assert len(texts) == 1
    assert "free disk space" in texts[0], texts[0]
    assert "connection" not in texts[0], texts[0]


def _undeletable(monkeypatch, folder: Path) -> None:
    """No file under *folder* can be removed, as when a scanner holds it open."""
    real = Path.unlink

    def unlink(self, missing_ok=False):
        if self.is_relative_to(folder):
            raise PermissionError(errno.EACCES, "in use", str(self))
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


@pytest.mark.parametrize(
    ("body", "advertised", "expected"),
    [
        (b"HALF", "8", UpdateDownloadError),
        (b"WHOLE", "5", UpdateVerificationError),
    ],
    ids=["dropped", "tampered"],
)
def test_FIBR0550_a_temp_that_cannot_be_deleted_keeps_the_real_reason(
    monkeypatch, tmp_path, body, advertised, expected
):
    """Clearing up after a failed download raised its own error, which replaced
    the reason: a tampered file then raised no alarm at all."""
    _signing_setup(monkeypatch, body, sign=b"something else")
    monkeypatch.setattr(
        update_fetch.urllib.request,
        "urlopen",
        _fake_urlopen(body, {"Content-Length": advertised}),
    )
    asset = "https://dl/finbreak-0.1.1-x86_64.AppImage"
    svc = _service(
        tmp_path,
        installer=AppImageInstaller(tmp_path / "a.AppImage"),
        fetcher=update_fetch,
    )
    _undeletable(monkeypatch, tmp_path)
    raised: BaseException | None = None
    try:
        svc.download_and_verify(_info("0.1.1", asset, asset + ".sig"))
    except Exception as exc:
        raised = exc
    assert type(raised) is expected, f"the cleanup's error won: {raised!r}"


def test_FIBR0550_a_dropped_connection_is_not_blamed_on_the_disk(monkeypatch, tmp_path):
    """Both fail: the connection drops, then closing the partial file does too.
    The first fault is the reason the download failed."""

    class _Dropped(_FakeHTTPResponse):
        def read(self, size: int = -1) -> bytes:
            raise ConnectionResetError(errno.ECONNRESET, "reset by peer")

    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", lambda *a, **k: _Dropped(b"")
    )
    monkeypatch.setattr(
        update_fetch, "open", lambda *a, **k: _FullOnCloseFile(), raising=False
    )
    with pytest.raises(OSError) as caught:
        update_fetch.download("https://dl/a", tmp_path / "x", max_bytes=99, timeout=5)
    assert isinstance(caught.value, ConnectionResetError), repr(caught.value)


def test_FIBR0550_an_interrupted_worker_survives_an_undeletable_download(
    qtbot, monkeypatch, tmp_path
):
    from finbreak.ui._update_worker import DownloadWorker

    verified = tmp_path / "finbreak-update-x.AppImage"
    verified.write_bytes(b"NEW")
    worker = DownloadWorker(
        _as_update_service(_StubDownloadService(path=verified)), _sample_info()
    )
    monkeypatch.setattr(worker, "isInterruptionRequested", lambda: True)
    _undeletable(monkeypatch, tmp_path)
    worker.run()  # an error here leaves the thread's run() unhandled


def test_download_failed_after_autolock_teardown_stays_silent(
    qtbot, service, tmp_path, monkeypatch
):
    """A download that fails AFTER an auto-lock tore the busy prompt down must not
    destroy the re-opened dialog or pop a stray warning over the lock screen — it
    mirrors the _on_download_ready dialog-gone guard (INV-9 / INV-11)."""
    info = _sample_info()
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    window, _ = _updater_shell(qtbot, service, info=info, installer=installer)
    warned: list = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning", lambda *a, **k: warned.append(a)
    )

    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    assert isinstance(prompt, UpdateDialog), "no update prompt was shown"
    window._teardown_dialog()  # an auto-lock tears the prompt down mid-download
    current = window._dialog

    window._on_download_failed(RuntimeError("boom"), prompt)
    assert warned == []  # no stray warning while the prompt is gone
    assert window._dialog is current  # the current dialog is left untouched


class _HeldDownloads(_FakeUpdateService):
    """Each download reports one chunk, then ends as its outcome says, but only
    once its own gate opens, so a test can hold an old one past a newer one."""

    def __init__(self, info, outcomes):
        import threading

        super().__init__(info=info)
        self._outcomes = outcomes  # a Path to return, or an exception to raise
        self.gates = [threading.Event() for _ in outcomes]
        self._started = 0

    def download_and_verify(self, info, on_progress=None):
        turn = self._started
        self._started += 1
        assert self.gates[turn].wait(10), f"download {turn} was never released"
        assert on_progress is not None
        on_progress(turn + 1, 9)
        outcome = self._outcomes[turn]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.parametrize("old_ends", ["ready", "failed"])
def test_FIBR0550_an_old_download_leaves_a_newer_prompt_alone(
    qtbot, service, tmp_path, monkeypatch, old_ends
):
    """Update now, an auto-lock, unlock, Update now again: the first download is
    still running when the second prompt opens. Every download was checked
    against one shared "current prompt", so the first one's result installed its
    file, or closed the prompt, on the second one's behalf (INV-9)."""
    old_file = tmp_path / "finbreak-update-old.AppImage"
    old_file.write_bytes(b"OLD-DOWNLOAD")
    new_file = tmp_path / "finbreak-update-new.AppImage"
    new_file.write_bytes(b"NEW-DOWNLOAD")
    info = _sample_info()
    downloads = _HeldDownloads(
        info, [old_file if old_ends == "ready" else UpdateError("boom"), new_file]
    )
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    window = MainWindow(
        service,
        update_service=_as_update_service(downloads),
        installer=_as_installer(installer),
    )
    qtbot.addWidget(window)
    warned: list = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning", lambda *a, **k: warned.append(a)
    )

    # The lock now interrupts the first download (FIBR-0567). Muted here, so this
    # covers the result that was already on its way when the lock came.
    from finbreak.ui._update_worker import DownloadWorker

    monkeypatch.setattr(DownloadWorker, "requestInterruption", lambda _self: None)

    window._enter_unlocked()
    window._on_update_found(info)
    first = window._dialog
    window._on_update_now()
    old_worker = window._download_worker
    qtbot.waitUntil(lambda: downloads._started == 1, timeout=30_000)
    window._lock()
    assert service.unlock(bytearray(_PW)) is True
    window._enter_unlocked()
    window._on_update_found(info)
    second = window._dialog
    assert isinstance(second, UpdateDialog) and second is not first, "precondition"
    progress: list[tuple[int, int]] = []
    second.set_progress = lambda *a: progress.append(a)  # type: ignore[method-assign]
    window._on_update_now()
    qtbot.waitUntil(lambda: downloads._started == 2, timeout=30_000)

    # deleteLater follows `finished`, which follows the worker's own signals, so
    # a dead worker means every one of its results has been handled.
    downloads.gates[0].set()
    qtbot.waitUntil(lambda: not shiboken6.isValid(old_worker), timeout=30_000)
    seen = (installer.applied, warned, progress, window._dialog is second)
    downloads.gates[1].set()  # before asserting, so no thread outlives a failure
    assert seen == ([], [], [], True), (
        "the old download acted on the newer prompt.\n"
        "  expected: nothing installed, warned or moved; the new prompt still up\n"
        f"  actual:   (applied, warned, progress, prompt up) = {seen}"
    )
    if old_ends == "ready":
        assert not old_file.exists(), "the dropped download was left behind"

    qtbot.waitUntil(lambda: installer.applied != [], timeout=30_000)
    assert [path for path, _wipe in installer.applied] == [new_file]
    assert progress == [(2, 9)], "the new prompt must still hear its own download"


def _two_downloads_running(qtbot, service, tmp_path, monkeypatch):
    """Update now, an auto-lock, unlock and Update now again, with both
    downloads held inside the service. Returns (window, downloads, workers)."""
    from finbreak.ui import main_window

    monkeypatch.setattr(main_window, "_WORKER_DRAIN_MS", 50)
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *a, **k: None)
    info = _sample_info()
    downloads = _HeldDownloads(info, [UpdateError("one"), UpdateError("two")])
    window = MainWindow(
        service,
        update_service=_as_update_service(downloads),
        installer=_as_installer(_FakeInstaller(tmp_path / "app.AppImage")),
    )
    qtbot.addWidget(window)
    workers = []
    for turn in (1, 2):
        window._enter_unlocked()
        window._on_update_found(info)
        window._on_update_now()
        workers.append(window._download_worker)
        qtbot.waitUntil(lambda n=turn: downloads._started == n, timeout=30_000)
        if turn == 1:
            window._lock()
            assert service.unlock(bytearray(_PW)) is True
    return window, downloads, workers


def test_FIBR0567_closing_drains_a_superseded_download_too(
    qtbot, service, tmp_path, monkeypatch
):
    """Only the newest download was tracked, so the window's destructor reached
    the older one still running: "QThread: Destroyed while thread is still
    running", and the process aborted."""
    window, downloads, workers = _two_downloads_running(
        qtbot, service, tmp_path, monkeypatch
    )
    window.close()
    left = [w.isRunning() and w.parent() is not None for w in workers]
    for gate in downloads.gates:  # before asserting, so no thread outlives a failure
        gate.set()
    for worker in workers:
        worker.wait(5000)
    assert left == [False, False], (
        f"a running download still belongs to the closed window: {left}"
    )


@pytest.mark.parametrize("outcome", ["found", "none", "failed"])
def test_FIBR0574_a_check_that_ends_while_closing_opens_nothing(
    qtbot, service, tmp_path, monkeypatch, outcome
):
    """The drain waits for a running check, and the check's answer then opened a
    prompt over the closed window, which kept the process running."""
    import threading

    started, release = threading.Event(), threading.Event()

    class _Slow(_FakeUpdateService):
        def check_for_update(self, *, force=False):
            started.set()
            release.wait(5)
            if outcome == "failed":
                raise RuntimeError("no network")
            return _sample_info() if outcome == "found" else None

    boxes: list[str] = []
    for box in ("information", "warning"):
        monkeypatch.setattr(
            f"finbreak.ui.main_window.QMessageBox.{box}",
            lambda _p, _t, text: boxes.append(text),
        )
    window = MainWindow(
        service,
        update_service=_as_update_service(_Slow()),
        installer=_as_installer(_FakeInstaller(tmp_path / "app.AppImage")),
    )
    qtbot.addWidget(window)
    window.show()
    window._enter_unlocked()
    window._check_for_updates_now()
    worker = window._manual_check_worker
    assert worker is not None and started.wait(3), "precondition: a check is running"
    threading.Timer(0.2, release.set).start()  # it answers inside the drain's wait
    window.close()
    ended_in_the_drain = worker.isFinished()
    qtbot.wait(100)  # deliver what the worker queued for the window

    assert ended_in_the_drain, "precondition: the answer came during the close"
    assert window._dialog is None and boxes == [], (window._dialog, boxes)


def test_FIBR0574_a_download_that_ended_before_the_close_is_not_installed(
    qtbot, service, tmp_path
):
    """Its result can be queued when the window closes. Installing it then would
    restart finbreak, which the user had just closed."""
    info = _sample_info()
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    window = MainWindow(
        service,
        update_service=_as_update_service(_FakeUpdateService(info=info)),
        installer=_as_installer(installer),
    )
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    verified = tmp_path / "verified"
    verified.write_bytes(b"new")
    window.close()
    window._on_download_ready(verified, prompt)

    assert installer.applied == []
    assert not verified.exists(), "nobody will install it, so it goes"


def test_FIBR0567_a_lock_interrupts_the_download_whose_prompt_it_closed(
    qtbot, service, tmp_path, monkeypatch
):
    """Its result would be dropped (INV-9), so it must not go on downloading."""
    window, downloads, workers = _two_downloads_running(
        qtbot, service, tmp_path, monkeypatch
    )
    asked = [w.isInterruptionRequested() for w in workers]
    for gate in downloads.gates:
        gate.set()
    for worker in workers:
        worker.wait(5000)
    window.close()
    assert asked == [True, False], asked


def test_FIBR0498_update_now_installs_on_the_gui_thread(
    qtbot, service, tmp_path, monkeypatch
):
    """Update now, end to end through the real DownloadWorker thread: its
    progress and ready signals reach the window, and the bar and the install
    both run on the GUI thread, never the worker's."""
    from PySide6.QtCore import QThread

    info = _sample_info()
    verified = tmp_path / "finbreak-update-abc.AppImage"
    verified.write_bytes(b"NEW")

    # Recorded here and asserted below: a failure raised on the worker thread
    # would open the failure box, which waits for a click that never comes.
    reporters: list = []

    class _Downloads(_FakeUpdateService):
        def download_and_verify(self, info, on_progress=None):
            reporters.append(on_progress)
            if on_progress is not None:
                on_progress(3, 3)
            return verified

    warned: list = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning", lambda *a, **k: warned.append(a)
    )
    gui_thread = QThread.currentThread()
    threads: dict[str, bool] = {}

    class _Installer(_FakeInstaller):
        def apply(self, new_file, on_before_exec):
            threads["apply"] = QThread.currentThread() is gui_thread
            super().apply(new_file, on_before_exec)

    installer = _Installer(tmp_path / "app.AppImage")
    window = MainWindow(
        service,
        update_service=_as_update_service(_Downloads(info=info)),
        installer=_as_installer(installer),
    )
    qtbot.addWidget(window)
    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    assert isinstance(prompt, UpdateDialog), "no update prompt was shown"
    real_set_progress = prompt.set_progress

    def _spy_progress(received, total):
        threads["progress"] = QThread.currentThread() is gui_thread
        real_set_progress(received, total)

    prompt.set_progress = _spy_progress  # type: ignore[method-assign]

    window._on_update_now()
    qtbot.waitUntil(lambda: installer.applied != [] or warned != [], timeout=30_000)

    assert warned == [], warned
    assert reporters and reporters[0] is not None, "no progress callback was passed"
    assert installer.applied[0][0] == verified
    assert threads == {"progress": True, "apply": True}, threads


def test_INV6_download_ready_applies_with_key_wipe_callback(qtbot, service, tmp_path):
    info = _sample_info()
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    verified = tmp_path / "finbreak-update-abc.AppImage"
    verified.write_bytes(b"NEW")
    window, _ = _updater_shell(qtbot, service, info=info, installer=installer)

    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    assert isinstance(prompt, UpdateDialog), "no update prompt was shown"

    wiped: list[str] = []
    service.on_about_to_quit = lambda: wiped.append("key")  # spy on the real wipe

    window._on_download_ready(verified, prompt)
    assert len(installer.applied) == 1
    new_file, on_before_exec = installer.applied[0]
    assert new_file == verified
    # INV-6 is about BEHAVIOUR, not the callable's identity: the shell now wraps
    # the wipe so the single-instance socket is released first (FIBR-0189 INV-5),
    # so assert that invoking the callback still wipes the key.
    on_before_exec()
    assert wiped == ["key"]


@pytest.mark.parametrize(
    ("err", "says"),
    [
        (errno.ENOSPC, "enough free disk space"),
        (errno.EROFS, "isn't allowed to replace"),
        (errno.EACCES, "isn't allowed to replace"),
        (errno.EIO, "still on the current version"),
    ],
)
def test_FIBR0390_a_failed_install_warns_once_and_removes_the_download(
    qtbot, service, tmp_path, monkeypatch, err, says
):
    """Audit delivery C12: no test drove an install that fails. ``apply()``
    raising ``UpdateError`` -- a full disk or read-only folder at the swap --
    must end in exactly one warning that says why, and must not leave the
    verified download lying beside the running binary.

    FIBR-0394: the "why" is translated text chosen by the OS error, never the
    installer's English message dropped into a translated sentence."""

    class _FailingInstaller(_FakeInstaller):
        def apply(self, new_file, on_before_exec):
            raise UpdateError("could not install the update: raw OS text") from (
                OSError(err, os.strerror(err))
            )

    info = _sample_info()
    verified = tmp_path / "finbreak-update-abc.AppImage"
    verified.write_bytes(b"NEW")
    installer = _FailingInstaller(tmp_path / "app.AppImage")
    window, _ = _updater_shell(qtbot, service, info=info, installer=installer)
    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    assert isinstance(prompt, UpdateDialog), "no update prompt was shown"
    warned: list[str] = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning",
        lambda _parent, _title, text, *a, **k: warned.append(text),
    )

    window._on_download_ready(verified, prompt)

    assert len(warned) == 1, f"warnings: {warned}"
    assert says in warned[0]
    assert "raw OS text" not in warned[0], "an untranslated message was shown"
    assert not verified.exists(), "the verified download was left behind"


def test_FIBR0550_a_failed_install_warns_even_if_the_download_stays(
    qtbot, service, tmp_path, monkeypatch
):
    class _FailingInstaller(_FakeInstaller):
        def apply(self, new_file, on_before_exec):
            raise UpdateError("could not install") from OSError(errno.ENOSPC, "full")

    info = _sample_info()
    folder = tmp_path / "app"
    folder.mkdir()
    verified = folder / "finbreak-update-abc.AppImage"
    verified.write_bytes(b"NEW")
    window, _ = _updater_shell(
        qtbot, service, info=info, installer=_FailingInstaller(folder / "a.AppImage")
    )
    window._update_service = _as_update_service(_HeldDownloads(info, [verified]))
    window._update_service.gates[0].set()  # type: ignore[attr-defined]
    warned: list[str] = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning",
        lambda _parent, _title, text, *a, **k: warned.append(text),
    )
    window._enter_unlocked()
    window._on_update_found(info)
    _undeletable(monkeypatch, folder)
    with qtbot.captureExceptions() as escaped:
        window._on_update_now()
        qtbot.waitUntil(lambda: bool(warned or escaped), timeout=30_000)
    assert len(warned) == 1 and "free disk space" in warned[0], (warned, escaped)


def test_FIBR0550_a_failed_install_closes_the_busy_prompt(
    qtbot, service, tmp_path, monkeypatch
):
    """The busy prompt is modal, its buttons are off and it ignores Esc, so
    leaving it up after the warning locked the user out of the app."""

    class _FailingInstaller(_FakeInstaller):
        def apply(self, new_file, on_before_exec):
            raise UpdateError("could not install") from OSError(errno.ENOSPC, "full")

    info = _sample_info()
    verified = tmp_path / "finbreak-update-abc.AppImage"
    verified.write_bytes(b"NEW")
    window, _ = _updater_shell(
        qtbot, service, info=info, installer=_FailingInstaller(tmp_path / "a.AppImage")
    )
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning", lambda *a, **k: None
    )
    window._enter_unlocked()
    window._on_update_found(info)
    prompt = window._dialog
    assert isinstance(prompt, UpdateDialog), "no update prompt was shown"
    prompt._enter_busy()  # as a click leaves it, without starting a download
    window._on_download_ready(verified, prompt)
    assert window._dialog is None, "the busy prompt still blocks the window"


def test_INV7_settings_checkbox_disabled_when_unsupported(qtbot, service):
    dialog = SettingsDialog(
        service, "ZAR", update_enabled=False, update_supported=False
    )
    qtbot.addWidget(dialog)
    checkbox = dialog.findChild(QCheckBox, "settings_check_updates")
    assert checkbox is not None
    assert not checkbox.isEnabled()
    assert checkbox.toolTip() != ""


def test_settings_checkbox_reflects_and_exposes_state(qtbot, service):
    dialog = SettingsDialog(service, "ZAR", update_enabled=True, update_supported=True)
    qtbot.addWidget(dialog)
    checkbox = dialog.findChild(QCheckBox, "settings_check_updates")
    assert checkbox is not None
    assert checkbox.isEnabled()
    assert checkbox.isChecked()
    assert dialog.update_enabled() is True


def test_settings_save_persists_update_flag(qtbot, service, tmp_path):
    info = _sample_info()
    window, updater = _updater_shell(qtbot, service, info=info, enabled=False)
    window._enter_unlocked()
    window._open_settings()
    dialog = window._dialog
    checkbox = dialog.findChild(QCheckBox, "settings_check_updates")
    checkbox.setChecked(True)
    dialog._on_save()
    assert updater.is_enabled() is True  # the shell persisted the toggle


# --------------------------------------------------------------------------- #
# INV-14 (Phase 1) — the signing scripts round-trip through the app's gate,
# and no private-key material is ever tracked in the repo.
# --------------------------------------------------------------------------- #
import base64  # noqa: E402
import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

from cryptography.exceptions import InvalidSignature  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"


def _load_script(filename: str):
    """Import a ``scripts/*.py`` helper by path (they aren't a package); their
    keygen/sign side effects live under ``if __name__ == '__main__'`` so import
    is pure."""
    path = _SCRIPTS_DIR / filename
    mod_name = "finbreak_script_" + filename.replace("-", "_").removesuffix(".py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_INV14_signing_scripts_roundtrip(tmp_path):
    """gen-signing-key.py's public key + sign-release.py's ``.sig`` verify
    through the EXACT primitives the app uses (``update_key`` b64-decode +
    ``from_public_bytes``; ``.verify(sig, data)``) — a tamper is rejected."""
    gen = _load_script("gen-signing-key.py")
    sign = _load_script("sign-release.py")

    key_path = tmp_path / "finbreak-signing.key"
    pub_b64 = gen.generate_keypair(key_path)

    # The public key is exactly what services/update_key.py decodes + loads.
    pub_raw = base64.b64decode(pub_b64)
    assert len(pub_raw) == 32
    public_key = Ed25519PublicKey.from_public_bytes(pub_raw)

    artifact = tmp_path / "finbreak-0.1.0-x86_64.AppImage"
    artifact.write_bytes(b"pretend appimage bytes " * 100)
    sig_path = sign.sign_artifact(key_path, artifact)

    # D1/D14: the sig sits at <artifact>.sig and is the raw 64-byte Ed25519 sig.
    assert sig_path.name == artifact.name + ".sig"
    sig = sig_path.read_bytes()
    assert len(sig) == 64

    public_key.verify(sig, artifact.read_bytes())  # the app's gate accepts it
    with pytest.raises(InvalidSignature):
        public_key.verify(sig, b"tampered bytes")


def test_INV14_no_private_key_material_is_tracked():
    """No ``*.key`` file and no PEM private-key block is git-tracked (the private
    signing key must never enter the repo). Every PEM flavour counts — PKCS8,
    OpenSSH, EC, RSA — not only the PKCS8 header (FIBR-0355). Marker assembled
    at runtime so this test file itself doesn't trip the scan."""
    keys = subprocess.run(
        ["git", "ls-files", "*.key"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert keys == [], "private-key files are tracked"
    # git searches the tracked files itself, in parallel: reading each one here
    # neared the time limit on a busy disk (FIBR-0592).
    pem_marker = "-----BEGIN [A-Z ]*" + "PRIVATE KEY-----"
    found = subprocess.run(
        ["git", "grep", "--text", "-l", "-E", "-e", pem_marker],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert found.returncode == 1, (  # 0 is a hit, above 1 a failed search
        f"PEM private-key block tracked in: {found.stdout}{found.stderr}"
    )


# --------------------------------------------------------------------------- #
# INV-15 (FIBR-0301) — a signing-key ROTATION is caught, not just a tampered
# download. INV-4/INV-14 sign and verify with a throwaway key generated
# *inside* the test, so neither can ever detect RELEASE_PUBLIC_KEY_B64 no
# longer matching what was actually shipped: whatever key the test generates,
# it both signs and checks with, every run. This fixture was signed ONCE,
# outside any test run, with the maintainer's real private key against a real
# release; verifying it here against the REAL, non-monkeypatched committed
# constant is the only leg that would notice the constant having drifted.
# See tests/fixtures/auto_update_v0.1.23/README.md for the full rationale.
# --------------------------------------------------------------------------- #
_HISTORICAL_FIXTURE_DIR = _REPO_ROOT / "tests" / "fixtures" / "auto_update_v0.1.23"


def test_INV15_historical_release_verifies_against_committed_key():
    """A failure here means every already-installed copy of finbreak can no
    longer verify an update signed under the currently-committed key — the
    exact break docs/standards/versioning.md § 2 names for the update-path
    compatibility surface ("an installed copy can no longer ... verify ... an
    update -- including a signing-key rotation"). The fix is almost never to
    re-sign this fixture with a fresh key: that would make the test pass again
    while re-creating the very same-build blind spot INV-4/INV-14 already have
    (both sign and verify with whatever key the test just generated) — see
    tests/fixtures/auto_update_v0.1.23/README.md before touching this fixture.
    """
    data = (_HISTORICAL_FIXTURE_DIR / "SHA256SUMS").read_bytes()
    sig = (_HISTORICAL_FIXTURE_DIR / "SHA256SUMS.sig").read_bytes()
    assert len(sig) == 64  # raw Ed25519 signature (D1), not e.g. base64 text

    # The exact primitive services/update.py's download_and_verify calls
    # (INV-4) — through the REAL, non-monkeypatched committed key, never a
    # test-generated one. Raises cryptography.exceptions.InvalidSignature
    # (uncaught -> a diagnosable test failure) if the key no longer matches.
    update_key.public_key().verify(sig, data)


def test_INV15_a_tampered_historical_manifest_still_fails_verification():
    """Sanity leg: the fixture pair does not vacuously verify against
    anything. A 1-byte flip of the signed bytes (the same class of check
    INV-4 runs on a live download) is rejected by the real committed key too,
    so a pass above is the signature actually matching, not a no-op."""
    data = (_HISTORICAL_FIXTURE_DIR / "SHA256SUMS").read_bytes()
    sig = (_HISTORICAL_FIXTURE_DIR / "SHA256SUMS.sig").read_bytes()
    tampered = data[:-1] + bytes([data[-1] ^ 0x01])
    with pytest.raises(InvalidSignature):
        update_key.public_key().verify(sig, tampered)


# --------------------------------------------------------------------------- #
# Help → Check for updates — a manual, on-demand check that gives feedback on
# every outcome and runs even if the startup setting is off (the click is
# consent). Surfaced dogfooding v0.1.0.
# --------------------------------------------------------------------------- #
def test_manual_check_forces_past_the_disabled_gate(tmp_path):
    """A forced check queries even when the startup opt-in is off — an explicit
    Help → Check-for-updates click is its own consent (still no fetch on the
    silent startup path when disabled, INV-1)."""
    fetcher = _FakeFetcher(release=_release("v0.1.1"))
    svc = _service(tmp_path, fetcher=fetcher, current="0.1.0")
    assert svc.is_enabled() is False
    assert svc.check_for_update() is None  # startup path stays gated (INV-1)
    assert fetcher.fetch_calls == 0
    info = svc.check_for_update(force=True)  # manual path bypasses the gate
    assert info is not None and info.version == "0.1.1"
    assert fetcher.fetch_calls == 1


def test_manual_check_unsupported_build_tells_the_user(qtbot, service, monkeypatch):
    window, _ = _updater_shell(qtbot, service, installer=None)  # not an AppImage
    shown = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.information",
        lambda *a, **k: shown.append(a),
    )
    window._check_for_updates_now()
    assert shown, "an unsupported build should say updates aren't available"


def test_manual_check_supported_starts_a_worker(qtbot, service, tmp_path, monkeypatch):
    # Silence the async "up to date" info dialog (the fake returns no update) so
    # the worker thread's outcome doesn't block on a real modal.
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.information", lambda *a, **k: None
    )
    installer = _FakeInstaller(tmp_path / "app.AppImage")
    window, _ = _updater_shell(qtbot, service, info=None, installer=installer)
    window._check_for_updates_now()
    assert window._manual_check_worker is not None  # an off-thread check started
    window._manual_check_worker.wait(2000)  # let the thread finish cleanly


def test_FIBR0390_a_second_check_while_one_runs_reuses_it(
    qtbot, service, tmp_path, monkeypatch
):
    """Audit delivery C13: nothing tested a second Help -> Check for updates
    while the first is still running. It must neither start a second worker
    (the first would be orphaned and abort the app at close) nor make a second
    network call."""
    import threading

    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.information", lambda *a, **k: None
    )
    release = threading.Event()
    calls: list[bool] = []

    class _Blocking(_FakeUpdateService):
        def check_for_update(self, *, force=False):
            if force:  # the manual check; the startup check is not forced
                calls.append(force)
                release.wait(5)
            return None

    window = MainWindow(
        service,
        update_service=_as_update_service(_Blocking()),
        installer=_as_installer(_FakeInstaller(tmp_path / "app.AppImage")),
    )
    qtbot.addWidget(window)

    window._check_for_updates_now()
    first = window._manual_check_worker
    assert first is not None
    try:
        qtbot.waitUntil(lambda: calls == [True], timeout=30_000)  # it is running
        window._check_for_updates_now()
        second = window._manual_check_worker
    finally:
        release.set()  # never leave a worker blocked, whatever failed
        first.wait(3000)
        latest = window._manual_check_worker
        if latest is not None and latest is not first:
            latest.wait(3000)

    assert second is first, "a second worker was started"
    assert calls == [True], f"check_for_update calls: {calls}"


@pytest.mark.parametrize("how", ["menu", "ctrl_q"])
def test_FIBR0390_quit_saves_the_layout_and_drains_a_running_check(
    qtbot, service, tmp_path, monkeypatch, window_ini, how
):
    """Audit delivery C14: no test pressed Quit or Ctrl+Q. Both go through
    ``close()`` so the close event saves the window layout and waits for a
    running update check; ``QApplication.quit()`` would have skipped both."""
    import threading

    from PySide6.QtCore import QSettings, Qt

    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.information", lambda *a, **k: None
    )
    release = threading.Event()
    started = threading.Event()

    class _Slow(_FakeUpdateService):
        def check_for_update(self, *, force=False):
            if force:
                started.set()
                release.wait(5)
            return None

    window = MainWindow(
        service,
        update_service=_as_update_service(_Slow()),
        installer=_as_installer(_FakeInstaller(tmp_path / "app.AppImage")),
    )
    qtbot.addWidget(window)
    window.show()
    # Unlocked: on the locked and first-run screens a modal dialog swallows
    # Ctrl+Q (filed separately as FIBR-0431).
    window._enter_unlocked()
    window.resize(911, 677)
    window._check_for_updates_now()
    worker = window._manual_check_worker
    assert worker is not None and started.wait(3), "precondition: a check is running"
    try:
        if how != "menu":
            with qtbot.waitActive(window):  # an application shortcut needs one
                window.activateWindow()
        # The check ends a moment into the close, inside the drain's wait. Started
        # after waitActive, so a slow one cannot end the check before the close.
        threading.Timer(0.2, release.set).start()
        assert worker.isRunning(), "precondition: the check still runs at the close"
        if how == "menu":
            window._action_quit.trigger()
        else:
            qtbot.keyClick(window, Qt.Key.Key_Q, Qt.KeyboardModifier.ControlModifier)
            qtbot.mouseClick(window, Qt.MouseButton.LeftButton)  # release Ctrl
        running_after_close = worker.isRunning()  # before this test waits on it
    finally:
        release.set()
        worker.wait(3000)

    assert window.isHidden(), "the window did not close"
    assert not running_after_close, "the close did not wait for the running check"
    size = QSettings(str(window_ini), QSettings.Format.IniFormat).value("window_size")
    assert size is not None and (size.width(), size.height()) == (911, 677)


def test_manual_check_up_to_date_shows_info(qtbot, service, monkeypatch):
    window, _ = _updater_shell(qtbot, service)
    # Unlocked, the common case. A check started on the locked screen (after
    # Cancel on the unlock dialog) is FIBR0394's test below.
    window._enter_unlocked()
    shown = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.information",
        lambda *a, **k: shown.append(a),
    )
    window._on_manual_check_up_to_date()
    assert shown, "an up-to-date result should be reported to the user"


def test_manual_check_error_warns(qtbot, service, monkeypatch):
    window, _ = _updater_shell(qtbot, service)
    window._enter_unlocked()  # see the sibling above (FIBR-0216)
    warned = []
    monkeypatch.setattr(
        "finbreak.ui.main_window.QMessageBox.warning",
        lambda *a, **k: warned.append(a),
    )
    window._on_manual_check_error(RuntimeError("boom"))
    assert warned, "a failed manual check should warn the user"


@pytest.mark.parametrize(
    ("slot", "patched", "args"),
    [
        ("_on_manual_check_up_to_date", "information", ()),
        ("_on_manual_check_error", "warning", (RuntimeError("boom"),)),
    ],
)
def test_FIBR0216_manual_check_result_is_silent_once_locked(
    qtbot, service, monkeypatch, slot, patched, args
):
    """FIBR-0216 — the check runs on a worker thread, so an idle auto-lock can fire
    between the click and the reply. These two were the only update handlers with no
    guard, so the box popped over the lock screen; every sibling gates on
    `self._dialog is prompt`."""
    window, _ = _updater_shell(qtbot, service)
    shown = []
    monkeypatch.setattr(
        f"finbreak.ui.main_window.QMessageBox.{patched}",
        lambda *a, **k: shown.append(a),
    )
    window._lock()

    getattr(window, slot)(*args)
    assert not shown, "no message box may appear over the lock screen"


@pytest.mark.parametrize(
    ("outcome", "patched"), [("none", "information"), ("error", "warning")]
)
def test_FIBR0394_a_check_started_while_locked_still_answers(
    qtbot, service, tmp_path, monkeypatch, outcome, patched
):
    """Cancel on the unlock screen leaves the app locked with no dialog up, and
    Help stays enabled there, so Help -> Check for updates can be started while
    locked. Its answer must still arrive ("gives feedback on EVERY outcome"); only
    a lock that happens AFTER the click silences it (FIBR-0216)."""

    class _Outcome(_FakeUpdateService):
        def check_for_update(self, *, force=False):
            if force and outcome == "error":
                raise RuntimeError("network down")
            return None

    shown = []
    monkeypatch.setattr(
        f"finbreak.ui.main_window.QMessageBox.{patched}",
        lambda *a, **k: shown.append(a),
    )
    window = MainWindow(
        service,
        update_service=_as_update_service(_Outcome()),
        installer=_as_installer(_FakeInstaller(tmp_path / "app.AppImage")),
    )
    qtbot.addWidget(window)
    assert window._dialog is not None, "precondition: the unlock screen is up"
    window._dialog.reject()  # Cancel: stay locked, no dialog
    assert not window._unlocked and window._dialog is None

    window._check_for_updates_now()
    worker = window._manual_check_worker
    assert worker is not None
    qtbot.waitUntil(lambda: bool(shown), timeout=30_000)
    if shiboken6.isValid(worker):  # finished workers delete themselves
        worker.wait(3000)


# --------------------------------------------------------------------------- #
# FIBR-0152 — the prompt shows EVERY release's notes since the running version
# --------------------------------------------------------------------------- #
def _behind_service(tmp_path, current, *, releases_error=None):
    """A service on *current* with 0.6.0 available and 0.3.0..0.6.0 published."""
    fetcher = _FakeFetcher(
        release=_release("v0.6.0"),
        releases=[_release(f"v0.{minor}.0") for minor in (6, 5, 4, 3)],
        releases_error=releases_error,
    )
    svc = _service(tmp_path, fetcher=fetcher, current=current)
    svc.set_enabled(True)
    return svc, fetcher


def test_FIBR0152_fetch_releases_parses_the_release_list(monkeypatch):
    """The list endpoint is a plain JSON array off the SAME host as the single
    release — one module, one host, no new network surface (INV-12)."""
    seen = {}

    def opener(request, timeout=None, context=None):
        seen["url"] = request.full_url
        return _FakeHTTPResponse(b'[{"tag_name": "v0.6.0"}, {"tag_name": "v0.5.0"}]')

    monkeypatch.setattr(update_fetch.urllib.request, "urlopen", opener)
    result = update_fetch.fetch_releases(
        "milnet01", "finbreak", timeout=5, max_bytes=1024
    )
    assert [entry["tag_name"] for entry in result] == ["v0.6.0", "v0.5.0"]
    assert seen["url"].startswith("https://api.github.com/repos/milnet01/finbreak/")
    assert "/releases?" in seen["url"]  # the list, not /releases/latest


def test_FIBR0152_notes_accumulate_across_every_release_since_current(tmp_path):
    """Three versions behind means three sets of notes, newest first — the user is
    about to install all three, not just the newest one."""
    svc, _ = _behind_service(tmp_path, "0.3.0")
    info = svc.check_for_update()
    assert info is not None
    for tag in ("v0.4.0", "v0.5.0", "v0.6.0"):
        assert f"release notes for {tag}" in info.notes
    assert "release notes for v0.3.0" not in info.notes  # already running it
    assert "## 0.6.0" in info.notes  # each body is headed by its version
    order = [info.notes.index(f"release notes for v0.{n}.0") for n in (6, 5, 4)]
    assert order == sorted(order), "newest release first"


def test_FIBR0152_one_version_behind_shows_just_that_release(tmp_path):
    svc, _ = _behind_service(tmp_path, "0.5.0")
    info = svc.check_for_update()
    assert info is not None
    assert "release notes for v0.6.0" in info.notes
    assert "release notes for v0.5.0" not in info.notes


def test_FIBR0152_drafts_and_prereleases_are_left_out(tmp_path):
    """``/releases/latest`` never offered a draft or prerelease, so the accumulated
    notes must not describe one either."""
    draft = _release("v0.5.0") | {"draft": True}
    pre = _release("v0.4.0") | {"prerelease": True}
    fetcher = _FakeFetcher(
        release=_release("v0.6.0"), releases=[_release("v0.6.0"), draft, pre]
    )
    svc = _service(tmp_path, fetcher=fetcher, current="0.3.0")
    svc.set_enabled(True)
    info = svc.check_for_update()
    assert info is not None
    assert "release notes for v0.6.0" in info.notes
    assert "release notes for v0.5.0" not in info.notes
    assert "release notes for v0.4.0" not in info.notes


def test_FIBR0152_release_list_failure_still_offers_with_the_single_body(tmp_path):
    """The offer never depends on the second fetch: a failed list degrades to the
    body the prompt used to show, it does not cost the user the update."""
    svc, fetcher = _behind_service(tmp_path, "0.3.0", releases_error=OSError("no dns"))
    info = svc.check_for_update()
    assert info is not None
    assert fetcher.releases_calls == 1
    assert info.notes == _release("v0.6.0")["body"]


def test_FIBR0152_prompt_renders_the_accumulated_body(qtbot, tmp_path):
    from PySide6.QtWidgets import QTextBrowser

    from finbreak.ui.update_dialog import UpdateDialog

    svc, _ = _behind_service(tmp_path, "0.3.0")
    info = svc.check_for_update()
    assert info is not None
    dialog = UpdateDialog("0.3.0", info.version, info.notes, None)
    qtbot.addWidget(dialog)

    notes = dialog.findChild(QTextBrowser, "update_notes")
    assert notes is not None and not notes.isHidden()
    shown = notes.toPlainText()
    for tag in ("v0.4.0", "v0.5.0", "v0.6.0"):
        assert f"release notes for {tag}" in shown


# --------------------------------------------------------------------------- #
# FIBR-0204 — quitting with an update worker in flight must not abort
# --------------------------------------------------------------------------- #
def test_FIBR0204_close_drains_an_inflight_update_worker(qtbot, service):
    """Destroying a running QThread aborts the process; closing the window must
    not be able to do that.

    The update workers are parented to MainWindow and nothing waited on them, so
    the window's destructor could reach a live QThread — Qt prints "Destroyed
    while thread is still running" and calls abort() (verified: exit 134, core
    dumped). Reachable by quitting within the launch check's 30 s socket timeout,
    or deterministically by starting a download and closing the window.
    """
    from PySide6.QtCore import QThread

    window, _ = _updater_shell(qtbot, service)

    class _Slow(QThread):
        def run(self) -> None:
            for _ in range(100):
                if self.isInterruptionRequested():
                    return
                self.msleep(20)

    worker = _Slow(window)
    window._download_worker = worker
    worker.start()
    qtbot.waitUntil(worker.isRunning, timeout=30_000)

    window.close()

    assert window._download_worker is None, "the reference must be dropped on close"
    assert not worker.isRunning() or worker.parent() is None, (
        "a worker still running after close must have been detached from the "
        "window — otherwise the window's destructor aborts the process"
    )
    worker.requestInterruption()
    worker.wait(3000)


def test_FIBR0054_D6_is_update_supported_consults_can_self_update(monkeypatch):
    """`can_self_update()` is actually asked.

    FIBR-0054 D6 defines it on the Installer protocol and FIBR-0131 Deliverable
    1 re-promises it, but it had no caller anywhere in src/: both
    implementations return True unconditionally and every real gate used
    `detect_installer() is not None`. A protocol method nothing calls is a
    promise nothing keeps -- adding a real precondition to either installer
    would have had no effect.

    This pins the wiring, so it cannot quietly become a zombie again.
    """
    from finbreak.services import update_installer as ui_mod

    class _Refuses:
        def can_self_update(self) -> bool:
            return False

    class _Allows:
        def can_self_update(self) -> bool:
            return True

    monkeypatch.setattr(ui_mod, "detect_installer", lambda: _Refuses())
    assert ui_mod.is_update_supported() is False, "a refusing installer must gate"

    monkeypatch.setattr(ui_mod, "detect_installer", lambda: _Allows())
    assert ui_mod.is_update_supported() is True

    monkeypatch.setattr(ui_mod, "detect_installer", lambda: None)
    assert ui_mod.is_update_supported() is False, "no installer still gates"


@posix_only
def test_FIBR0327_relaunch_actually_execs_an_apostrophe_bearing_path(tmp_path):
    """FIBR-0327 — the image path was ``shlex.quote``-d and spliced into the
    script twice, and the second site put that single-quoted form inside a
    double-quoted ``echo``. Any ``$APPIMAGE`` under a directory like ``o'brien``
    closed the echo early and swallowed the ``exec`` on the same line: the app
    closed, the derived key was wiped, and it never reopened.

    Every assertion guarding this was on the SCRIPT TEXT, and the only path tried
    carried a space. So this one RUNS the argv through a real ``/bin/sh`` and
    checks the target was reached -- the shell's own parse is the thing under
    test, and no string comparison can stand in for it.
    """
    home = tmp_path / "o'brien"
    home.mkdir()
    target = home / "finbreak.AppImage"
    target.write_text("#!/bin/sh\necho REACHED-THE-IMAGE\n")
    target.chmod(0o755)

    # A pid that is already gone, so the waiter's loop falls through at once.
    dead = 4_000_000
    while True:
        try:
            os.kill(dead, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            pass
        dead -= 1

    done = subprocess.run(  # nosec B603 - fixed /bin/sh, our own argv
        _relaunch_command(str(target), dead),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert "REACHED-THE-IMAGE" in done.stdout, (
        "FIBR-0327: the waiter must exec the image whatever the path contains.\n"
        f"  path:   {target}\n"
        f"  rc:     {done.returncode}\n"
        f"  stdout: {done.stdout!r}\n"
        f"  stderr: {done.stderr!r}"
    )
    assert str(target) in done.stdout, "the log line names the real path"


def test_FIBR0327_a_truncated_download_is_not_reported_as_a_bad_signature(
    monkeypatch, tmp_path
):
    """FIBR-0327 — a body that stops short of its advertised Content-Length is a
    dropped connection, and nothing said so.

    The short bytes ran straight on into the Ed25519 check, failed it, and the
    user was told the update's signature did not verify. That misdiagnoses a
    flaky network as tampering, and teaches them to dismiss the one alarm that
    matters. Asserted on BOTH halves: the download refuses, and the refusal is
    the download class rather than the verification class.
    """
    payload = b"HALF-AN-APPIMAGE"
    monkeypatch.setattr(
        update_fetch.urllib.request,
        "urlopen",
        # The server promises twice what it sends.
        _fake_urlopen(payload, {"Content-Length": str(len(payload) * 2)}),
    )
    dest = tmp_path / "out.AppImage"

    with pytest.raises(ValueError) as caught:
        update_fetch.download(
            "https://dl/finbreak.AppImage", dest, max_bytes=1024, timeout=5
        )

    assert "ended early" in str(caught.value), (
        f"the refusal must name truncation, not something else: {caught.value}"
    )
    assert not dest.exists(), "a partial download leaves no bytes behind"


def test_FIBR0327_a_complete_body_with_no_content_length_still_downloads(
    monkeypatch, tmp_path
):
    """The truncation check compares against what the server advertised, and a
    server that advertises nothing must not be treated as advertising zero."""
    monkeypatch.setattr(
        update_fetch.urllib.request, "urlopen", _fake_urlopen(b"WHOLE-APPIMAGE")
    )
    dest = tmp_path / "out.AppImage"
    update_fetch.download("https://dl/app", dest, max_bytes=1024, timeout=5)
    assert dest.read_bytes() == b"WHOLE-APPIMAGE"


def test_FIBR0327_a_detached_worker_survives_gc_and_reaches_no_slot(
    qtbot, service, monkeypatch
):
    """FIBR-0327 — detaching a worker that outlasted the drain needed two things
    the C++ reasoning in the docstring did not cover.

    ``setParent(None)`` hands ownership back to PYTHON, and the very next
    statement clears the window's only reference — so the running QThread became
    garbage-collectable, which is the destruction the detach exists to avoid.
    And its signals stayed connected: a download finishing after the window is
    gone would still reach the slot that swaps the binary and hard-exits.

    Both are asserted against what would actually go wrong: a forced collection
    with no other reference held, and an emission after the close.
    """
    import gc
    import threading

    from PySide6.QtCore import QThread, Signal

    from finbreak.ui import main_window
    from finbreak.ui._worker import _DETACHED_WORKERS

    # closeEvent reads the drain budget at call time; a short one keeps this
    # test from idling through the production 1.5 s (full audit 2026-09-27, row 4).
    monkeypatch.setattr(main_window, "_WORKER_DRAIN_MS", 50)
    release = threading.Event()

    window, _ = _updater_shell(qtbot, service)

    class _Stubborn(QThread):
        ready = Signal()

        def run(self) -> None:
            # Ignores the interruption request, so it outlasts the drain wait,
            # and ends only when the test releases it.
            release.wait(10)

    reached: list[str] = []
    worker = _Stubborn(window)
    worker.ready.connect(lambda: reached.append("slot ran"))
    window._download_worker = worker
    worker.start()
    try:
        qtbot.waitUntil(worker.isRunning, timeout=30_000)
        _assert_detached_and_cut(window, worker, reached, _DETACHED_WORKERS, gc)
    finally:
        # Always end the thread and drop the module-level reference, so a failed
        # assertion cannot leave a running worker behind for later tests.
        release.set()
        worker.wait(5000)
        _DETACHED_WORKERS.clear()


def _assert_detached_and_cut(window, worker, reached, detached, gc) -> None:  # type: ignore[no-untyped-def]
    window.close()
    assert window._download_worker is None
    assert worker.parent() is None, "it outlasted the drain, so it was detached"
    assert worker in detached, (
        "FIBR-0327: a detached worker needs a Python reference that outlives the "
        "window, or setParent(None) simply makes it collectable while running."
    )

    gc.collect()
    assert worker.isRunning(), "the detached worker must survive a collection"

    worker.ready.emit()
    assert reached == [], (
        "FIBR-0327: the drain must cut the worker's signals. A result arriving "
        "after the window is gone reaches a slot that swaps the binary and "
        "hard-exits the process.\n"
        f"  slots that ran: {reached}"
    )


_EXIT_WITH_A_STUCK_WORKER = r"""
import os, sys, time
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

app = QApplication([])
from finbreak import app as app_mod
from finbreak.ui import _worker

app_mod._EXIT_GRACE_MS = 200  # the production grace only idles this test

class _SlowCheck(QThread):
    # An update check blocked on the network: the real socket timeout is 30 s.
    def run(self):
        time.sleep(30)

worker = _SlowCheck()
worker.start()
# What _drain_update_workers does with a worker still running after its wait.
worker.blockSignals(True)
_worker._DETACHED_WORKERS.append(worker)
del worker

finish = getattr(app_mod, "_finish", lambda code: code)
sys.exit(finish(0))
"""


def test_row28_exiting_with_a_detached_worker_still_running_does_not_abort() -> None:
    """Closing the window while the launch update check is still blocked on a
    slow network: the drain detached the worker so the WINDOW could go, and
    then Python's own shutdown destroyed the still-running QThread -- exit 134
    and a core dump, not the Qt warning the docstring promised (full audit
    2026-09-27, row 28). Run in a child process: the failure is an abort."""
    started = __import__("time").monotonic()
    result = subprocess.run(
        [sys.executable, "-c", _EXIT_WITH_A_STUCK_WORKER],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[3] / "src")},
    )
    elapsed = __import__("time").monotonic() - started
    assert result.returncode == 0, (
        f"the process died (rc {result.returncode}) at exit with a detached "
        f"worker still running:\n{result.stderr[-2000:]}"
    )
    assert elapsed < 20, "exit waited out the whole blocked check instead of a grace"
