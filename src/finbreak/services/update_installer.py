"""The platform seam for installing an update (FIBR-0054 D6/D8; FIBR-0131).

``Installer`` is the protocol the updater talks to. Two implementations:
``AppImageInstaller`` (Linux) swaps ``$APPIMAGE`` in place — "install" is *replace
one file, spawn a fresh detached copy, and exit* (a plain in-place re-exec can't
replace a busy FUSE mount — see ``apply``). ``WindowsInstaller`` (FIBR-0131) can't
replace the running ``.exe`` in place (the OS locks it), so it spawns a detached
PowerShell helper that waits until the ``.exe`` image is free, moves the verified
new ``.exe`` over the old, and relaunches. ``detect_installer()`` returns the right
one — a frozen Windows ``.exe`` → ``WindowsInstaller``, a real AppImage
(``$APPIMAGE`` set + present) → ``AppImageInstaller``, else ``None`` (a
``python -m finbreak`` run, a Flatpak, a future macOS ``.app``), so the feature
stays inert off a supported package (INV-7).
"""

from __future__ import annotations

import contextlib
import os
import shutil

# B404: fixed-argv waiter, our own paths, no user input. (Rationale sits above
# the marker, which stays bare — bandit parses trailing prose as test ids.)
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NoReturn, Protocol, TextIO, runtime_checkable

from finbreak.errors import UpdateError
from finbreak.loader_env import LOADER_ENV, restore_system_loader_env

# AppImage-runtime markers of the *currently running* image. Dropped so the
# relaunched image's outer runtime re-mounts + re-derives them from scratch,
# rather than short-circuiting on the old (soon-unmounted) values.
_STALE_APPIMAGE_ENV = ("APPDIR", "APPIMAGE", "ARGV0")


def _relaunch_env() -> dict[str, str]:
    """The environment for the ``/bin/sh`` relaunch waiter (and the image it execs).

    ``PYINSTALLER_RESET_ENVIRONMENT=1`` is PyInstaller 6.10+'s **official**
    restart signal: it makes the new image's bootloader reset its own internal
    ``_PYI_*`` state, inherited from the old one, and treat itself as a fresh
    top-level instance rather than a worker subprocess of the old one. (Per the
    PyInstaller docs we must NOT hand-edit the private ``_PYI_*`` vars; this flag
    is the supported mechanism.) We additionally
    drop the AppImage runtime's own markers so the outer runtime re-mounts cleanly.

    **Loader-path restoration (the real 0.1.6→0.1.7 "closed but didn't reopen"):**
    the frozen app runs with ``LD_LIBRARY_PATH`` pointing at its bundled-library
    dir (``_internal/`` in the onedir AppImage, FIBR-0099) so it finds its
    *bundled* libs. Inherited by the ``/bin/sh`` waiter, the **system** shell
    then loads those bundled libs — e.g. a bundled ``libreadline.so.8``
    incompatible with the system
    ``/bin/sh`` — and dies on a symbol lookup *before it can relaunch*
    (evidenced in ``update-relaunch.log``). PyInstaller preserves the pre-launch
    value in ``LD_LIBRARY_PATH_ORIG``; we restore it (or drop it when there was
    none), so the waiter runs against the SYSTEM libraries. The exec'd AppImage
    sets up its own loader path via its runtime, so this is safe."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for key in _STALE_APPIMAGE_ENV:
        env.pop(key, None)
    restore_system_loader_env(env)
    for var in LOADER_ENV:
        env.pop(f"{var}_ORIG", None)
    return env


def _relaunch_command(appimage: str, pids: Sequence[int]) -> list[str]:
    """A detached ``/bin/sh`` waiter: block until every OLD process in *pids* has
    fully exited, THEN ``exec`` the swapped image.
    ``_relaunch_pids`` says which processes those are.

    Launching the new image *before* the old one tears down is the "closed but
    didn't reopen" race (0.1.2→0.1.3, 0.1.4→0.1.5): the fresh onefile bootloader
    collides with the still-mounted old image and dies. Robust self-relaunching
    AppImages (RPCS3, PCSX2) all wait for the old process first — this is that
    wait. A hard ~60s cap (600 × 0.1s) means a wedged old process can never hang
    the relaunch forever. ``/bin/sh`` is universal on Linux (the only AppImage
    platform).

    **The path is passed as an ARGUMENT, never interpolated into the script.** It
    was ``shlex.quote``-d and spliced in twice, and the second site put that
    single-quoted form inside a double-quoted ``echo`` — so any ``$APPIMAGE``
    containing an apostrophe closed the echo early and swallowed the ``exec`` on
    the same line. The app closed, the key was wiped, and it never reopened. As
    ``"$1"`` the path never reaches the shell's parser at all, so there is no
    quoting to get right (FIBR-0327).
    """
    # `kill -0` succeeds on a zombie, and the old process is reaped by whatever
    # launched it, so a pid whose /proc state is Z counts as exited. The state is
    # the field after the LAST ')' — the command name before it may hold any byte.
    alive = " || ".join(
        f"{{ kill -0 {int(pid)} 2>/dev/null && "
        f"[ \"$(sed 's/.*) //' /proc/{int(pid)}/stat 2>/dev/null | cut -c1)\" "
        "!= Z ]; }"
        for pid in pids
    )
    waited = " ".join(str(int(pid)) for pid in pids)
    script = (
        f'echo "[finbreak] waiting for pid {waited} to exit before relaunch"; '
        "i=0; "
        f"while {alive}; do "
        'i=$((i+1)); [ "$i" -ge 600 ] && break; sleep 0.1; '
        "done; "
        'echo "[finbreak] launching $1"; '
        'exec "$1"'
    )
    # argv after the script is $0, $1, ...: "sh" names the shell for its own error
    # messages, and the image path arrives as $1.
    return ["/bin/sh", "-c", script, "sh", appimage]


def _relaunch_pids() -> tuple[int, ...]:
    """The processes the relaunch must outlive: this one alone. The onedir
    AppImage (FIBR-0099) runs as ONE process, whose parent is whatever launched
    it — a shell, or the desktop — so waiting on the parent would hold the
    relaunch until that exits. (The onefile build ran as two, and FIBR-0392
    waited on its bootloader parent too.)"""
    return (os.getpid(),)


def _relaunch_log_path() -> Path | None:
    """The relaunch diagnostics log — a sibling of the vault in the per-user data
    dir. Returns ``None`` (relaunch proceeds without a log) if the location can't
    be resolved; diagnostics must never block the relaunch."""
    try:
        from finbreak.paths import data_dir

        return data_dir() / "update-relaunch.log"
    except Exception:  # logging must never block the relaunch
        return None


def _relaunch_log_handle() -> TextIO | None:
    """An append handle to the relaunch log, or ``None`` if unavailable. The handle
    is intentionally NOT closed here: it becomes the detached waiter's stdout/stderr
    (via ``apply``), so the waiter's — and the relaunched image's — output is
    captured for post-mortem if a future relaunch fails silently."""
    path = _relaunch_log_path()
    if path is None:
        return None
    try:
        # A path in a log line may hold bytes that are not UTF-8.
        return path.open("a", encoding="utf-8", errors="backslashreplace")
    except OSError:  # logging must never block the relaunch
        return None


def _log_line(log: TextIO | None, text: str) -> None:
    """Write one relaunch-log line and flush it, never raising. These writes run
    after the swap and the key wipe, so an OSError (a full disk, just after a
    large download) or an encoding error must not escape into a live GUI holding
    a wiped key."""
    if log is None:
        return
    with contextlib.suppress(OSError, ValueError):
        log.write(text)
        log.flush()


def _run_before_exec(on_before_exec: Callable[[], None]) -> None:
    """Run the key-wipe callback once the update is committed, and never let it
    raise. By then the binary is swapped (Linux) or the helper is waiting for this
    process to exit (Windows), so an escaping exception would leave a live GUI on a
    replaced install (FIBR-0392). The caller still relaunches and hard-exits, and the
    exit ends the process holding the key either way."""
    try:
        on_before_exec()
    except Exception as exc:  # the exit below must still happen
        log = _relaunch_log_handle()
        _log_line(log, f"relaunch: key-wipe callback failed ({exc!r}); exiting\n")
        if log is not None:
            with contextlib.suppress(OSError):
                log.close()


# --------------------------------------------------------------------------- #
# Windows relaunch helpers (FIBR-0131) — the out-of-process swap+relaunch.
# --------------------------------------------------------------------------- #
# A running Windows .exe is locked by the OS and (as a PyInstaller onefile build)
# has extracted itself to %TEMP%\_MEIxxxxxx, so it can't be replaced in place. The
# helper below is the Windows twin of the /bin/sh waiter: a detached PowerShell
# process that waits until the .exe IMAGE is free (tree-agnostic + PID-recycling-
# proof — see _windows_relaunch_command), moves the verified new .exe over the old,
# and relaunches it.

# The number of native onefile teardown vars is Windows-specific; only the reset
# flag is needed (no POSIX loader-path fixups — that's the Linux _relaunch_env).


def _windows_relaunch_env() -> dict[str, str]:
    """Environment for the Windows relaunch helper (and, via ``Start-Process``
    inheritance, the relaunched ``.exe``): ``os.environ`` + PyInstaller's official
    restart signal so the fresh onefile bootloader re-extracts instead of colliding
    with the exited parent's ``_MEIxxxxxx`` dir (FIBR-0131 INV-5). No ``LD_*``
    restoration — that's a POSIX-only concern (see ``_relaunch_env``)."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _powershell_path() -> str:
    """An **absolute** ``powershell.exe`` path — resolved from ``%SystemRoot%``
    (else ``shutil.which``), so on Windows launching the helper does not depend
    on a ``PATH`` lookup (FIBR-0131 D3). Falls back to a bare ``"powershell.exe"``
    only if nothing resolves (e.g. off Windows)."""
    system_root = os.environ.get("SystemRoot")
    if system_root:
        candidate = (
            Path(system_root)
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        if candidate.is_file():
            return str(candidate)
    return shutil.which("powershell") or "powershell.exe"


# PowerShell ends a single-quoted literal on any of these: the ASCII apostrophe
# and U+2018-U+201B (curly quotes), FIBR-0493.
_PS_SINGLE_QUOTES = "'\u2018\u2019\u201a\u201b"


def _ps_single_quote(text: str) -> str:
    """A PowerShell single-quoted literal of *text* — the only escape inside single
    quotes is a doubled quote character — so a path with a space or apostrophe
    can't break the ``-Command`` script (FIBR-0131 D3)."""
    return "'" + "".join(c * 2 if c in _PS_SINGLE_QUOTES else c for c in text) + "'"


def _windows_relaunch_command(exe: str, new_file: str) -> list[str]:
    """A detached PowerShell waiter that installs *new_file* over *exe* then
    relaunches *exe* (FIBR-0131 D3/INV-3).

    It waits by the exe **image path**, not a PID: a onefile Windows build is a
    parent-bootloader→child-app tree and the on-disk ``.exe`` lock is held while
    either runs, and Windows recycles PIDs — so it polls until **no** process is
    running ``exe`` (``Get-Process ... $_.Path -eq $exe``), which is tree-agnostic
    and recycling-proof. On a ~60 s cap elapsing with the image still busy it
    **aborts** (removes the staged temp, no move, no relaunch) so it can never spawn
    a second instance over a still-running first. Otherwise it retries the swap
    (AV/indexer lock-lag) as two plain renames, never ``Move-Item -Force``, which
    deletes ``exe`` before failing on a locked source (FIBR-0469). It removes the
    temp only while ``exe`` exists, and relaunches. ``exe``/``new_file`` are our
    own paths (``sys.executable`` + the verified staged temp), never user input;
    both are single-quote-escaped."""
    exe_q = _ps_single_quote(exe)
    new_q = _ps_single_quote(new_file)
    # A live process running the target .exe image (single braces — this is a plain
    # string spliced into the f-strings below, not itself an f-string).
    running = (
        "Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe }"
    )
    rm_temp = "Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue"
    script = (
        f"$exe = {exe_q}; $new = {new_q}; $old = $exe + '.old'; "
        # Poll until the .exe image is free (~60 s cap = 300 x 200 ms).
        f"for ($i = 0; $i -lt 300; $i++) {{ "
        f"if (-not ({running})) {{ break }}; Start-Sleep -Milliseconds 200 }} "
        # Cap elapsed and still busy -> abort: don't orphan the temp, don't relaunch.
        f"if ({running}) {{ {rm_temp}; exit 1 }} "
        # A leftover from an earlier update would block the aside rename.
        f"if (Test-Path -LiteralPath $exe) {{ "
        f"Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue }} "
        # Image free: retry the swap (5 x 500 ms) for AV/indexer lock-lag. Old
        # aside, new in; when the second rename fails, the first is undone.
        f"$moved = $false; "
        f"for ($j = 0; $j -lt 5; $j++) {{ "
        f"try {{ Move-Item -LiteralPath $exe -Destination $old -ErrorAction Stop }} "
        f"catch {{ Start-Sleep -Milliseconds 500; continue }}; "
        f"try {{ Move-Item -LiteralPath $new -Destination $exe -ErrorAction Stop; "
        f"$moved = $true; break }} catch {{ "
        f"Move-Item -LiteralPath $old -Destination $exe -ErrorAction SilentlyContinue; "
        f"Start-Sleep -Milliseconds 500 }} }} "
        f"if (-not (Test-Path -LiteralPath $exe)) {{ "
        f"Move-Item -LiteralPath $old -Destination $exe "
        f"-ErrorAction SilentlyContinue }} "
        # Delete only what has a copy elsewhere; still relaunch whichever exe is there.
        f"if ($moved) {{ Remove-Item -LiteralPath $old -Force "
        f"-ErrorAction SilentlyContinue }} "
        f"elseif (Test-Path -LiteralPath $exe) {{ {rm_temp} }} "
        f"Start-Process -FilePath $exe"
    )
    return [_powershell_path(), "-NoProfile", "-NonInteractive", "-Command", script]


@runtime_checkable
class Installer(Protocol):
    """How the updater installs a verified download on this platform (D6)."""

    def can_self_update(self) -> bool: ...

    def target_path(self) -> Path:
        """The file to replace. Its ``.parent`` is where the download stages its
        temp on the same filesystem, so the swap is a local same-directory move —
        an atomic ``os.replace`` on Linux, an out-of-process ``Move-Item`` on
        Windows (INV-5)."""
        ...

    def asset_suffix(self) -> str:
        """The release-asset filename suffix this platform installs —
        ``-x86_64.AppImage`` on Linux, ``-x86_64.exe`` on Windows. The updater's
        asset-picker matches this + ``.sig`` (FIBR-0131 D2)."""
        ...

    def apply(self, new_file: Path, on_before_exec: Callable[[], None]) -> NoReturn:
        """Install *new_file* (already signature-verified) and relaunch. Runs
        *on_before_exec* (the key-wipe) after this process commits to replacing the
        running binary and before the relaunch — in-process after ``os.replace`` on
        Linux, before spawning the swap helper on Windows (INV-6). Does not
        return."""
        ...


class AppImageInstaller:
    """Swap ``$APPIMAGE`` for a verified download, then relaunch it detached (D8)."""

    def __init__(self, appimage_path: Path):
        self._appimage_path = appimage_path

    def can_self_update(self) -> bool:
        return True

    def target_path(self) -> Path:
        return self._appimage_path

    def asset_suffix(self) -> str:
        return "-x86_64.AppImage"

    def apply(self, new_file: Path, on_before_exec: Callable[[], None]) -> NoReturn:
        # chmod → os.replace (atomic, same fs) — any failure before the replace
        # completes leaves the original $APPIMAGE byte-for-byte intact; drop the
        # temp and surface it, WITHOUT wiping the key (INV-5/INV-6/INV-11).
        try:
            # 0o755 is the mandatory AppImage mode — the file is unlaunchable
            # without the execute bit, and it replaces a $APPIMAGE that was
            # already 0o755. Not a permissive-mask smell (bandit B103).
            os.chmod(new_file, 0o755)  # nosec B103
            # Flush the staged bytes before the rename, so a power cut just after
            # it cannot leave a truncated $APPIMAGE in its place.
            with open(new_file, "rb") as staged:
                os.fsync(staged.fileno())
            os.replace(new_file, self._appimage_path)
        except OSError as exc:
            with contextlib.suppress(OSError):  # never in place of the real reason
                new_file.unlink(missing_ok=True)
            raise UpdateError(f"could not install the update: {exc}") from exc
        # And the directory entry after it. Best-effort: the swap has committed,
        # so a failure here must not turn into an UpdateError.
        with contextlib.suppress(OSError):
            dir_fd = os.open(self._appimage_path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        # The swap succeeded — wipe the derived key before we hand the process
        # over, since the relaunch replaces this process and never runs Qt's
        # aboutToQuit (INV-6). Then relaunch the just-swapped AppImage.
        _run_before_exec(on_before_exec)
        # Relaunch via a DETACHED WAITER, then hard-exit this one. Spawning the new
        # image and immediately exiting (the 0.1.4→0.1.5 attempt) still raced the
        # old image's teardown: the fresh onefile bootloader collided with the
        # still-mounted FUSE image and died ("closed but didn't reopen"). Instead we
        # spawn a tiny /bin/sh that WAITS for this process to fully exit, and only
        # THEN execs the swapped image with a reset environment (see _relaunch_env /
        # _relaunch_command). A
        # NEW SESSION lets the waiter outlive this process's exit. Any output is
        # captured to the relaunch log so a future silent failure leaves evidence.
        pids = _relaunch_pids()
        log = _relaunch_log_handle()
        _log_line(
            log,
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} relaunch: swapped in "
            f"{self._appimage_path}; waiting on pid {pids} then exec\n",
        )
        stdio: TextIO | int = log if log is not None else subprocess.DEVNULL
        try:
            # B603: fixed /bin/sh waiter, our own argv.
            subprocess.Popen(  # nosec B603
                _relaunch_command(str(self._appimage_path), pids),
                env=_relaunch_env(),
                stdin=subprocess.DEVNULL,
                stdout=stdio,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            # The swap already committed (os.replace) and the key is already wiped,
            # so we must NOT return into a live GUI with a wiped key. Log best-effort
            # and hard-exit anyway: the new AppImage is in place, so a manual relaunch
            # gets the new version (the documented two-cycle degrade), never a zombie.
            _log_line(log, f"relaunch spawn failed ({exc}); exit for manual restart\n")
        os._exit(0)


class WindowsInstaller:
    """Swap a frozen Windows ``.exe`` for a verified download out-of-process, then
    relaunch it (FIBR-0131). The running ``.exe`` is locked, so — unlike the AppImage
    — ``apply`` does **not** move the file itself: it wipes the key, spawns a detached
    PowerShell helper that waits for the image to free, moves the new ``.exe`` over
    this one, and relaunches; then hard-exits."""

    def __init__(self, exe_path: Path):
        self._exe_path = exe_path

    def can_self_update(self) -> bool:
        return True

    def target_path(self) -> Path:
        return self._exe_path

    def asset_suffix(self) -> str:
        return "-x86_64.exe"

    def apply(self, new_file: Path, on_before_exec: Callable[[], None]) -> NoReturn:
        # No in-process swap — the running .exe is locked by the OS; the physical
        # move happens in a detached helper AFTER we exit. Spawn the helper FIRST,
        # then wipe the key, then exit. The helper blocks until this .exe image is
        # free (i.e. until this process exits), so it does nothing before the wipe;
        # ordering the wipe AFTER a *successful* spawn means a spawn failure (e.g.
        # AV/AppLocker denies powershell.exe) is non-destructive — the key stays
        # intact, the session usable, the temp cleaned, the error surfaced — instead
        # of stranding a live GUI with a wiped key (INV-4: wiped before the relaunch,
        # which the helper does only after we exit).
        log = _relaunch_log_handle()
        _log_line(
            log,
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} relaunch: staged "
            f"{new_file}; waiting for {self._exe_path} image to free then "
            f"move + relaunch\n",
        )
        stdio: TextIO | int = log if log is not None else subprocess.DEVNULL
        # Never DETACHED_PROCESS: PowerShell spawned with it dies before running a
        # line, so no update ever installs (measured on Windows, FIBR-0444).
        # CREATE_NO_WINDOW + CREATE_NEW_PROCESS_GROUP are Windows-only attributes;
        # getattr(..., 0) keeps this importable + callable off Windows (the Linux CI
        # gate drives apply() through a monkeypatched Popen — FIBR-0131 D3).
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        try:
            # B603: fixed PowerShell waiter, our own argv.
            subprocess.Popen(  # nosec B603
                _windows_relaunch_command(str(self._exe_path), str(new_file)),
                env=_windows_relaunch_env(),
                stdin=subprocess.DEVNULL,
                stdout=stdio,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                close_fds=True,
            )
        except OSError as exc:
            # Spawn failed and nothing is committed (the move lives in the helper):
            # clean up and surface WITHOUT wiping the key, so the session survives.
            # Neither step may replace the UpdateError the user is shown: close()
            # writes any unsaved log line again, so it fails on a full disk.
            with contextlib.suppress(OSError):
                new_file.unlink(missing_ok=True)
            if log is not None:
                with contextlib.suppress(OSError):
                    log.close()
            raise UpdateError(f"could not start the update helper: {exc}") from exc
        # Helper is running (blocked until we exit). Wipe the key, then hard-exit;
        # the helper then swaps + relaunches (INV-4/INV-6).
        _run_before_exec(on_before_exec)
        os._exit(0)


def detect_installer() -> Installer | None:
    """The platform's installer, or ``None`` when self-update can't run here (INV-7).

    A frozen Windows ``.exe`` → ``WindowsInstaller`` (``sys.executable`` is the
    running ``.exe``). Else a real AppImage (``$APPIMAGE`` set + pointing at an
    existing file, AND this process running from inside that image) →
    ``AppImageInstaller``. Else ``None`` — a ``python -m finbreak`` dev run, a
    Flatpak, a future macOS ``.app``, so the feature stays inert.

    ``$APPIMAGE`` alone is not proof: it is inherited. A packaged or source run
    started from inside ANOTHER AppImage (a terminal, an IDE) carries that app's
    variable, and an update would overwrite the other app's file (full audit
    2026-09-27 row 39). So the process must also be frozen and its executable
    must sit under ``$APPDIR``, the image's mount, which is where the AppImage
    runtime puts it (measured on a real 0.1.9 image)."""
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        return WindowsInstaller(Path(sys.executable))
    raw = os.environ.get("APPIMAGE")
    if not raw:
        return None
    path = Path(raw)
    if not path.is_file():
        return None
    appdir = os.environ.get("APPDIR")
    if not getattr(sys, "frozen", False) or not appdir:
        return None
    if not Path(sys.executable).resolve().is_relative_to(Path(appdir).resolve()):
        return None
    return AppImageInstaller(path)


def is_update_supported() -> bool:
    """Whether self-update can run on this package (INV-7) — an installer exists
    AND reports it can run, for the installer this environment detects.

    The running app asks the same two questions of the installer it holds:
    ``MainWindow._update_supported`` gates the Settings checkbox and both
    checks, and ``UpdateService.check_for_update`` refuses on either. Until the
    2026-09-27 audit (FIBR-0392) every gate asked only whether an installer
    existed, so ``can_self_update()`` -- promised by FIBR-0054 D6 -- was never
    consulted.
    """
    installer = detect_installer()
    return installer is not None and installer.can_self_update()
