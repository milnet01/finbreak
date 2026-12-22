"""Off-GUI-thread update check + download (FIBR-0054 D7).

Two ``QThread`` workers, mirroring ``DeriveWorker``: the launch **check** and the
**download** both run off the GUI thread so a slow network never freezes the
shell. Each is parented + ``finished``→``deleteLater`` at its call site, and emits
plain ``object``-carrying signals the shell reacts to. ``UpdateService`` already
swallows every network error in the check (INV-11), so ``failed`` there is only for
an unexpected bug; the download surfaces its ``UpdateError`` /
``UpdateVerificationError`` via ``failed`` for the shell to show (INV-11).
"""

from __future__ import annotations

import contextlib

from PySide6.QtCore import QObject, QThread, Signal
from PySide6.QtWidgets import QDialog

from finbreak.services.update import UpdateInfo, UpdateService


class UpdateCheckWorker(QThread):
    found = Signal(object)  # an UpdateInfo
    none = Signal()
    failed = Signal(object)  # an exception (unexpected — the check is fail-safe)

    def __init__(
        self,
        service: UpdateService,
        parent: QObject | None = None,
        *,
        force: bool = False,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._force = force  # a manual Help→Check check bypasses the opt-in gate

    def run(self) -> None:
        try:
            info = self._service.check_for_update(force=self._force)
        except Exception as exc:  # check_for_update is fail-safe; this is defensive
            self.failed.emit(exc)
            return
        if info is None:
            self.none.emit()
        else:
            self.found.emit(info)


class DownloadWorker(QThread):
    """Every signal ends with the *prompt* the download was started from, so its
    receiver can tell this download's result from an older one's (INV-9)."""

    ready = Signal(object, object)  # the verified Path, prompt
    failed = Signal(object, object)  # an UpdateError / UpdateVerificationError, prompt
    progress = Signal(int, int, object)  # received, total (0 = unknown), prompt

    def __init__(
        self,
        service: UpdateService,
        info: UpdateInfo,
        parent: QObject | None = None,
        *,
        prompt: QDialog | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._info = info
        self._prompt = prompt  # handed back untouched, never used on this thread

    def run(self) -> None:
        try:
            # The service reports bytes as they land; re-emitting them as a Qt
            # signal hops them to the GUI thread for the bar (FIBR-0108).
            path = self._service.download_and_verify(
                self._info, on_progress=self._on_progress
            )
        except Exception as exc:  # signature mismatch / oversize / timeout / disk
            if not self.isInterruptionRequested():
                self.failed.emit(exc, self._prompt)
            return
        if self.isInterruptionRequested():
            # Nobody will install it: the shutdown drain asked us to stop, and a
            # worker it detached has its signals blocked (FIBR-0392).
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            return
        self.ready.emit(path, self._prompt)

    def _on_progress(self, received: int, total: int) -> None:
        # Called per chunk from the fetch loop. Raising here aborts the transfer,
        # and download_and_verify then removes every temp it staged (FIBR-0392).
        if self.isInterruptionRequested():
            raise _DownloadInterrupted
        self.progress.emit(received, total, self._prompt)


class _DownloadInterrupted(RuntimeError):
    """The shutdown drain interrupted a download; nothing is reported."""
