"""ClipboardAutoClear — copy a value to the system clipboard, then wipe it after a
configurable timeout, but only if the clipboard still holds *our* value (FIBR-0032).

A tiny reusable ``QObject`` seam: it takes its ``QClipboard`` and a live
``seconds_provider`` by injection, so the caller (the transactions list) never has
to know how the timeout is configured, and tests drive the guard deterministically
against a real or fake clipboard. The single-shot timer's ``timeout`` is wired
**directly** to :meth:`clear_if_ours`, so the guard has exactly one implementation.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QClipboard, QGuiApplication

from finbreak.errors import VaultLockedError
from finbreak.services.auth import DEFAULT_CLIPBOARD_CLEAR_SECONDS


def system_clipboard_guard(
    window: QObject | None,
    seconds_provider: Callable[[], int] = lambda: DEFAULT_CLIPBOARD_CLEAR_SECONDS,
) -> ClipboardAutoClear:
    """A guard on the system clipboard, owned by ``window`` or, where there is
    none, by the application object. Pass the parent of the screen that copies,
    never that screen: a guard dies with its owner, and one destroyed before its
    timer fires leaves the copied value on the clipboard (FIBR-0310 R1)."""
    return ClipboardAutoClear(
        QGuiApplication.clipboard(),
        seconds_provider=seconds_provider,
        parent=window or QGuiApplication.instance(),
    )


class ClipboardAutoClear(QObject):
    def __init__(
        self,
        clipboard: QClipboard,
        *,
        seconds_provider: Callable[[], int],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._clipboard = clipboard
        self._seconds_provider = seconds_provider
        self._pending: str | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.clear_if_ours)

    def copy(self, text: str) -> None:
        """Write ``text`` to the default clipboard and arm the auto-clear timer. The
        timeout is read live (per copy) so a mid-session Settings change takes effect
        on the next copy; ``0`` copies without arming any clear.

        The timeout is read BEFORE the write. The main window's provider reads
        the vault, so after a lock it raises; read after the write, that left
        the value on the clipboard with no clear armed (FIBR-0497). A locked
        vault gets the default timeout instead."""
        try:
            seconds = self._seconds_provider()
        except VaultLockedError:
            seconds = DEFAULT_CLIPBOARD_CLEAR_SECONDS
        self._clipboard.setText(text)
        self._timer.stop()
        if seconds > 0:
            self._pending = text
            self._timer.start(seconds * 1000)
        else:
            self._pending = None

    def retire(self) -> None:
        """Delete this guard once it has no pending clear left to perform.

        For the callers that build a guard PER DIALOG. Such a guard must outlive
        its dialog — one owned by the dialog is destroyed with its timer still
        pending and never clears (FIBR-0310 R1) — but it must not outlive its
        own last job either, or every Add / Replace leaves a ``QObject`` and a
        ``QTimer`` behind for the session (FIBR-0313 L9). A long-lived owner
        (the transactions list) simply never calls this.
        """
        if self._timer.isActive():
            self._timer.timeout.connect(self.deleteLater)
        else:
            self.deleteLater()

    def clear_if_ours(self) -> None:
        """Clear the clipboard **iff** it still holds the exact value we last copied —
        so a value the user copied since (even from another app) is left untouched."""
        if self._pending is not None and self._clipboard.text() == self._pending:
            self._clipboard.clear()
        self._pending = None
