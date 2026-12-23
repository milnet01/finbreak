"""FIBR-0189 — one finbreak per OS user.

Enforces tests/features/single_instance/spec.md. Exercises the real
``QLocalServer``/``QLocalSocket`` pair (no mocks — the whole point is the socket
handshake), each test on a name derived from ``tmp_path`` so concurrent runs and
a developer's own running finbreak can never collide.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QLockFile
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from conftest import posix_only
from finbreak import single_instance
from finbreak.services.auth import AuthService

pytestmark = pytest.mark.features


@pytest.fixture
def name(tmp_path) -> str:
    """A socket name unique to this test run."""
    return f"finbreak-test-{abs(hash(str(tmp_path))) % 10_000_000}"


@pytest.fixture(autouse=True)
def _cleanup(name):
    yield
    QLocalServer.removeServer(name)
    # listen() leaves its claim file in the shared temp dir.
    Path(single_instance._claim_path(name)).unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# INV-1 — the second launch detects the first and is told to stand down
# --------------------------------------------------------------------------- #
def test_INV1_second_launch_sees_the_running_instance(qapp, name):
    assert single_instance.another_instance_is_running(name) is False, (
        "nothing is listening yet, so a launch must proceed"
    )
    server = single_instance.listen(name)
    assert server is not None

    assert single_instance.another_instance_is_running(name) is True
    server.close()


def test_INV1_after_the_owner_exits_a_launch_proceeds(qapp, name):
    server = single_instance.listen(name)
    assert server is not None
    server.close()
    assert single_instance.another_instance_is_running(name) is False


# --------------------------------------------------------------------------- #
# INV-2 — the owner is woken, so it can raise its window
# --------------------------------------------------------------------------- #
def test_INV2_the_probe_wakes_the_owner(qtbot, name):
    server = single_instance.listen(name)
    assert server is not None
    with qtbot.waitSignal(server.newConnection, timeout=30_000):
        assert single_instance.another_instance_is_running(name) is True
    assert server.nextPendingConnection() is not None
    server.close()


# --------------------------------------------------------------------------- #
# INV-3 — a crash must not make the app permanently unlaunchable
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="stale socket FILES are a Unix concern"
)
def test_INV3_a_stale_socket_does_not_block_a_fresh_start(qapp, name):
    """A SIGKILLed process leaves its socket file behind on Unix. Without the
    removeServer guard, every later listen() fails and the app never opens again.

    Qt's own destructor cleans up, so an orphan cannot be faked by dropping a
    QLocalServer — the file has to be left behind directly, which is what a kill
    -9 actually does: bind (file appears), then vanish with nothing listening.
    """
    probe_server = QLocalServer()
    assert probe_server.listen(name)
    stale_path = probe_server.fullServerName()
    probe_server.close()  # tidy removal, so the bind below owns the path

    orphan = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    orphan.bind(stale_path)  # the file exists...
    orphan.close()  # ...but nothing is listening on it
    assert os.path.exists(stale_path), "the fixture did not leave a stale socket"

    assert single_instance.another_instance_is_running(name) is False, (
        "a stale socket has no listener, so it must not look like a live instance"
    )
    server = single_instance.listen(name)
    assert server is not None, "listen() must clear the stale socket and succeed"
    server.close()


def test_INV3a_a_live_owner_is_never_evicted(qapp, name):
    """The stale-socket clear must not be able to evict a LIVE owner.

    ``listen()`` used to call ``removeServer`` unconditionally, which unlinks
    whatever is at the path — including a running instance's socket. Two
    launches racing between the probe and the listen therefore both ended up
    "listening" on one name, and the first owner's server was left bound to an
    unlinked inode: permanently unreachable. Two processes then write the same
    SQLCipher file, which is the exact hazard this feature exists to prevent.

    This is INV-3's twin: INV-3 says a socket with nobody behind it MUST be
    cleared, this says a socket with somebody behind it must NOT be.
    """
    owner = single_instance.listen(name)
    assert owner is not None, "the first launch must become the owner"

    intruder = single_instance.listen(name)
    assert intruder is None, (
        "a second listen() while the owner is live must fail, not evict it"
    )
    assert owner.isListening(), "the owner must still be listening"
    assert single_instance.another_instance_is_running(name) is True, (
        "the owner must still be REACHABLE — an unlinked socket still reports "
        "isListening() while no probe can ever connect to it again"
    )
    owner.close()


@posix_only
def test_INV3b_two_launches_recovering_one_stale_socket_do_not_both_win(
    qapp, name, monkeypatch
):
    """Two launches clearing ONE stale socket must not both become the owner.

    INV-3a shut the door where a speculative clear evicts a LIVE owner. This is
    the door it left open, and it needs no timing fluke at all: with a genuine
    crash leftover at the path, BOTH launches get ``AddressInUseError``, BOTH
    probe a socket nobody is behind, BOTH conclude "stale, safe to clear" — and
    the second one's ``removeServer`` unlinks the FIRST one's freshly-bound,
    live socket. Two writers on one SQLCipher file, reached from the other side.

    Driven by INTERPOSING the second launch at the moment the first decides the
    path is stale, rather than by starting two processes and hoping they
    collide. A race proved by repetition is a race that passes on a fast
    machine.
    """
    probe_server = QLocalServer()
    assert probe_server.listen(name)
    stale_path = probe_server.fullServerName()
    probe_server.close()  # tidy removal, so the bind below owns the path

    orphan = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    orphan.bind(stale_path)  # the file exists...
    orphan.close()  # ...but nothing is listening on it
    assert os.path.exists(stale_path), "the fixture did not leave a stale socket"

    real_probe = single_instance.another_instance_is_running
    interposed: list[bool] = []
    racer: list[QLocalServer | None] = []

    def _probe_then_race(server_name: str) -> bool:
        answer = real_probe(server_name)
        # The first launch has just been told nobody is home. A second launch
        # reaching the same point reaches the same conclusion on the same
        # evidence — so let it run, right here, before the first one acts on it.
        if not interposed and answer is False:
            interposed.append(True)  # set BEFORE recursing
            racer.append(single_instance.listen(server_name))
        return answer

    with monkeypatch.context() as scoped:
        scoped.setattr(single_instance, "another_instance_is_running", _probe_then_race)
        # The racer cannot get the claim, so do not sit out the full wait.
        scoped.setattr(single_instance, "_CLAIM_WAIT_S", 0.05)
        first = single_instance.listen(name)

    assert interposed, (
        "the second launch was never interposed, so this test proves nothing "
        "about the race it is named for"
    )
    owners = [server for server in [first, *racer] if server is not None]
    try:
        assert len(owners) == 1, (
            "two launches recovering one stale socket both became the owner, so "
            "one of them is bound to an unlinked inode and unreachable forever "
            "— two processes on one vault"
        )
        assert single_instance.another_instance_is_running(name) is True, (
            "the surviving owner must still be REACHABLE: an unlinked socket "
            "still reports isListening() while no probe can ever connect to it"
        )
    finally:
        for server in owners:
            server.close()


# --------------------------------------------------------------------------- #
# INV-4 — the socket is per-user
# --------------------------------------------------------------------------- #
def test_INV4_socket_name_is_scoped_to_the_user(monkeypatch, tmp_path):
    """QLocalServer's socket lives in a SHARED temp dir on Unix, so an unqualified
    name would let one user's launch bounce off another's session — and that second
    user could never open the app at all.

    Two branches. With ``$XDG_RUNTIME_DIR`` set the name is an absolute path under
    it: that directory is specified user-owned and 0700, which also closes the
    FIBR-0204 denial of service — in world-writable /tmp any local account can
    pre-bind the predictable name, and finbreak's probe then reads it as "already
    running" and exits 0 with no window and no message. Without the variable we
    fall back to the uid-suffixed bare name, because refusing to start would be
    worse than a guard a hostile local user can block.
    """
    # Not tmp_path, which can be longer than a socket path may be.
    runtime, real_isdir = "/run/user/1000", os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: p == runtime or real_isdir(p))
    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
    assert single_instance.socket_name() == os.path.join(runtime, "finbreak.sock")

    # An overlong runtime dir must fall back to the short name rather than
    # return a path AF_UNIX cannot bind: past ~107 bytes every listen() fails and
    # the guard would silently disable itself, letting two instances open one
    # vault with nothing shown to the user. Switching to an absolute path is what
    # introduced this mode — a bare name was always short enough (FIBR-0204).
    long_dir = tmp_path / ("d" * 120)
    long_dir.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(long_dir))
    fallback = single_instance.socket_name()
    assert not fallback.startswith(str(long_dir)), (
        f"an unbindable {len(str(long_dir)) + 14}-byte path was returned instead "
        "of falling back to the short name"
    )

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    resolved = single_instance.socket_name()
    if hasattr(os, "getuid"):
        assert resolved == f"finbreak-{os.getuid()}"
    else:
        assert resolved.startswith("finbreak-"), "Windows adds the user's name"


# --------------------------------------------------------------------------- #
# INV-5 — the update relaunch releases the socket before spawning its replacement
# --------------------------------------------------------------------------- #
def test_INV5_relaunch_releases_the_socket_before_wiping_the_key(qapp, name):
    """The replacement process probes this socket as it starts. If the outgoing
    process still held it, the new instance would exit and the update would appear
    to do nothing — the 0.1.2→0.1.3 "closed but didn't reopen" shape."""
    from finbreak.ui.main_window import MainWindow

    order: list[str] = []

    class _Guard:
        def close(self) -> None:
            order.append("released")

    class _Service:
        def on_about_to_quit(self) -> None:
            order.append("key wiped")

    window = MainWindow.__new__(MainWindow)  # no vault needed for this seam
    window._service = cast(AuthService, _Service())  # a stand-in for the seam
    window.set_single_instance_guard(_Guard())
    window._release_for_relaunch()

    assert order == ["released", "key wiped"], (
        "the socket must be freed before the key wipe hands off to the relaunch"
    )


def test_INV5_relaunch_without_a_guard_still_wipes_the_key(qapp):
    """Running unguarded (listen() failed) must not break the update path."""
    from finbreak.ui.main_window import MainWindow

    wiped: list[str] = []

    class _Service:
        def on_about_to_quit(self) -> None:
            wiped.append("key wiped")

    window = MainWindow.__new__(MainWindow)
    window._service = cast(AuthService, _Service())  # a stand-in for the seam
    window.set_single_instance_guard(None)
    window._release_for_relaunch()

    assert wiped == ["key wiped"]


# --------------------------------------------------------------------------- #
# INV-6 — a knock raises the existing window
# --------------------------------------------------------------------------- #
def test_INV6_a_knock_unminimises_and_raises_the_window(qtbot, name):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    from finbreak.app import _raise_existing

    window = QWidget()
    qtbot.addWidget(window)
    window.show()
    window.setWindowState(Qt.WindowState.WindowMinimized)
    assert window.windowState() & Qt.WindowState.WindowMinimized

    server = single_instance.listen(name)
    assert server is not None
    probe = QLocalSocket()
    probe.connectToServer(name)
    assert probe.waitForConnected(2000)
    qtbot.waitUntil(lambda: server.hasPendingConnections(), timeout=30_000)

    _raise_existing(server, window)

    assert not (window.windowState() & Qt.WindowState.WindowMinimized), (
        "a minimised window must be restored, not just re-shown behind others"
    )
    probe.disconnectFromServer()
    server.close()


def test_row27_a_launch_that_loses_the_claim_waits_for_the_new_owner(
    qapp, name, monkeypatch
):
    """The loser of the recovery claim used to return None at once, and app.py
    then re-probed straight away -- while the winner could still be between its
    own re-probe, removeServer and listen, so nothing answered, and the loser ran
    "fail-open": two instances on one SQLCipher file, in exactly the crash-
    leftover case INV-3b was written for (full audit 2026-09-27, row 27).

    The winner is simulated on a thread that holds the claim, binds the socket a
    moment later, and only then lets go -- the order a real winner follows. The
    probe right after listen() returns is app.py's re-probe."""
    fcntl = pytest.importorskip("fcntl")  # Windows has no flock
    import threading
    import time

    probe_server = QLocalServer()
    assert probe_server.listen(name)
    path = probe_server.fullServerName()
    probe_server.close()
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(path)  # a crash leftover: the file exists, nobody listens
    stale.close()

    fd = os.open(single_instance._claim_path(name), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # the winner holds the claim
    owner = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    loser_is_waiting = threading.Event()

    def _claim_poll(seconds: float) -> None:
        loser_is_waiting.set()
        time.sleep(seconds)

    monkeypatch.setattr(
        single_instance,
        "time",
        SimpleNamespace(monotonic=time.monotonic, sleep=_claim_poll),
    )

    def _winner() -> None:
        loser_is_waiting.wait(timeout=5)
        os.unlink(path)
        owner.bind(path)
        owner.listen(1)
        os.close(fd)  # the winner releases the claim once it is bound

    thread = threading.Thread(target=_winner)
    thread.start()
    try:
        assert single_instance.listen(name) is None
        assert single_instance.another_instance_is_running(name) is True, (
            "the losing launch came back before the winner was bound, so app.py's "
            "re-probe finds nobody and this launch runs unguarded beside it"
        )
    finally:
        thread.join()
        owner.close()


def test_FIBR0402_the_claim_does_not_follow_a_planted_symlink(tmp_path):
    """With no ``$XDG_RUNTIME_DIR`` the claim file is a predictable name in a
    shared temp dir. A symlink planted there must not be followed: the open
    would create or lock a file of the attacker's choosing. The claim fails
    open instead, as it does with nowhere to put it."""
    name = str(tmp_path / "finbreak-test")
    target = tmp_path / "elsewhere"
    os.symlink(target, single_instance._claim_path(name))

    with single_instance._claim(name) as held:
        assert held is True
    assert not target.exists(), "the claim followed the planted symlink"


def test_FIBR0402_a_claim_file_owned_by_someone_else_is_not_used(tmp_path, monkeypatch):
    """Another local account can pre-create the claim file and hold its lock
    for ever, so a launch would wait on a stranger. A claim file this user
    does not own is ignored, and the claim fails open."""
    fcntl = pytest.importorskip("fcntl")  # Windows has no flock
    name = str(tmp_path / "finbreak-test")
    fd = os.open(single_instance._claim_path(name), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    someone_else = os.getuid() + 1
    monkeypatch.setattr(single_instance.os, "getuid", lambda: someone_else)
    try:
        with single_instance._claim(name, wait_s=0.0) as held:
            assert held is True, "waited on a claim file another account owns"
    finally:
        os.close(fd)


def test_FIBR0402_a_windows_pipe_name_carries_the_user(monkeypatch):
    """Windows named pipes share one machine-wide namespace, so the bare name
    made two signed-in users collide: the second user's launch either found
    the first user's instance or was refused. The user's name keeps them apart."""
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delattr(single_instance.os, "getuid", raising=False)
    monkeypatch.setattr(single_instance.getpass, "getuser", lambda: "Ann Smith")

    name = single_instance.socket_name()

    assert name != "finbreak"
    assert "Ann" in name and " " not in name and "\\" not in name


# --------------------------------------------------------------------------- #
# INV-7 — the guard is held before anything touches the vault's files
# --------------------------------------------------------------------------- #
def _run_app(monkeypatch, name, build_window, during=lambda: None) -> tuple[int, Any]:
    """Drive the real ``run()`` over real sockets; ``during`` is the event loop."""
    from finbreak import app as app_mod

    service = MagicMock()
    monkeypatch.setattr(app_mod, "MainWindow", build_window)
    monkeypatch.setattr(app_mod, "AuthService", lambda *a, **k: service)
    monkeypatch.setattr(app_mod, "install_log_file", lambda _d: None)
    monkeypatch.setattr(app_mod, "remove_stale_staged_updates", lambda _i: None)
    monkeypatch.setattr(app_mod.single_instance, "socket_name", lambda: name)
    app = QApplication.instance()
    assert app is not None

    def loop() -> int:
        during()
        return 0

    monkeypatch.setattr(app, "exec", loop)
    code = app_mod.run([])
    return code, service


def test_FIBR0579_the_guard_is_held_while_recovery_runs(
    qtbot, name, monkeypatch, app_run_isolation
):
    """Building the window repairs a broken-off restore. Two launches at once both
    did, because each claimed the socket only once its window was up."""
    window = MagicMock()
    seen: list[bool] = []

    def build(*_a, **_k):
        # What a second launch would be told now. It knocks as it asks.
        seen.append(single_instance.another_instance_is_running(name))
        return window

    code, _service = _run_app(
        monkeypatch,
        name,
        build,
        during=lambda: qtbot.waitUntil(lambda: window.raise_.called, timeout=30_000),
    )
    assert code == 0
    assert seen == [True], "a second launch must stand down before it recovers"
    assert window.raise_.called, "and its knock still raises the window"
    window.set_single_instance_guard.call_args.args[0].close()


def test_FIBR0579_a_launch_that_loses_the_race_builds_no_window(
    qapp, name, monkeypatch, app_run_isolation
):
    owner: list[QLocalServer | None] = []
    real = single_instance.another_instance_is_running
    asked: list[bool] = []

    def probe(server_name: str) -> bool:
        answer = real(server_name)
        if not asked:  # the winner binds just after our first look
            owner.append(single_instance.listen(server_name))
        asked.append(answer)
        return answer

    monkeypatch.setattr(single_instance, "another_instance_is_running", probe)
    code, _service = _run_app(
        monkeypatch, name, lambda *a, **k: pytest.fail("it would recover the vault")
    )
    assert code == 0
    assert asked[0] is False and asked[-1] is True, asked
    assert owner[0] is not None
    owner[0].close()


def test_FIBR0579_a_start_that_fails_lets_the_next_one_speak(
    qapp, name, monkeypatch, app_run_isolation
):
    """While the message is up, a second launch must show it too, not exit silently
    because finbreak is "already running"."""
    from finbreak import app as app_mod
    from finbreak.errors import VaultStateError

    def broken(*_a, **_k):
        raise VaultStateError("one file")

    running: list[bool] = []
    monkeypatch.setattr(
        app_mod.QMessageBox,
        "critical",
        lambda *_a: running.append(single_instance.another_instance_is_running(name)),
    )
    code, _service = _run_app(monkeypatch, name, broken)
    assert code == 1 and running == [False]


@pytest.mark.parametrize("fault", ["held by a silent process", "no place for it"])
def test_FIBR0590_without_its_lock_a_launch_can_still_be_found(
    qapp, name, monkeypatch, tmp_path, fault
):
    """The Windows path, run everywhere. A lock that can never be taken must
    not switch the guard off: a later launch still finds this one."""
    monkeypatch.setattr(single_instance, "_CLAIM_WAIT_S", 0.1)
    claim = tmp_path / "x.claim"
    holder = QLockFile(str(claim))
    if fault == "held by a silent process":
        holder.setStaleLockTime(0)
        assert holder.tryLock(0)
    else:
        claim = tmp_path / "no-such-folder" / "x.claim"
    monkeypatch.setattr(single_instance, "_claim_path", lambda _name: str(claim))

    server = single_instance._listen_on_windows(name)
    assert server is not None
    assert single_instance.another_instance_is_running(name) is True
    server.close()
