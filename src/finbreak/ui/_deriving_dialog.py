"""The shared half of the two dialogs that derive a key: unlock and first run."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QDialog, QWidget

from finbreak.ui._worker import DeriveWorker, settle


class DerivingDialog(QDialog):
    """A dialog that derives a key on a worker thread it owns.

    Nothing may delete the dialog while the worker runs: that destroys a running
    ``QThread``, which aborts the process (FIBR-0051 INV-2f). So Cancel, Escape and
    the window [X] do nothing until :meth:`_end_derivation`, which every slot
    that hears from the worker calls first."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._worker: DeriveWorker | None = None

    def is_deriving(self) -> bool:
        """True while a derivation runs. The shell's Quit and window close check
        it, and do nothing while it holds."""
        return self._worker is not None

    def reject(self) -> None:
        if self.is_deriving():
            return  # Escape / Cancel
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.is_deriving():
            event.ignore()  # the window [X]
            return
        super().closeEvent(event)

    def _set_busy(self, busy: bool) -> None:
        """Disable every control that could dismiss the dialog or submit again."""
        raise NotImplementedError

    def _start_derivation(
        self,
        worker: DeriveWorker,
        on_derived: Callable[[bytearray], None],
        on_failed: Callable[[object], None],
    ) -> None:
        """Run ``worker``, which must be parented to this dialog so Qt owns it."""
        worker.done.connect(on_derived)
        worker.failed.connect(on_failed)
        worker.finished.connect(worker.deleteLater)  # no leaked QThread per attempt
        self._worker = worker
        worker.start()

    def _end_derivation(self) -> None:
        settle(self._worker)
        self._worker = None
        self._set_busy(False)
