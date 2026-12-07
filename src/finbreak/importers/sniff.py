"""Format detection for a picked statement file (FIBR-0085 §4.1).

``looks_like_ofx`` and ``looks_like_pdf`` were ``@staticmethod``s on
``ImportWizardWidget`` — a ``QWidget`` subclass. Neither touched ``self``, and
the batch import's classify ladder needs both from a **headless** service, so a
call from ``services/batch_import.py`` would have made the service import the UI
layer and inverted the dependency direction ``docs/design.md`` sets. They live
here instead; the wizard calls them from here too, so there is one definition.

Both sniff a **bounded** 512-byte head rather than the whole file, so the
``ImportService`` size cap cannot be bypassed by the sniff, and both map an
unreadable file to ``False`` — the CSV path re-reads it and surfaces the OS
error as a shown message. A caller already holding the file's bytes passes
them as ``data``, so the format is read from those bytes and not from whatever
is on disk now (FIBR-0088 INV-14).
"""

from __future__ import annotations

import os
import stat

_SNIFF_BYTES = 512


def open_regular_file(path: str, flags: int) -> int:
    """An ``open()`` opener that never waits and opens only a regular file.
    ``O_NONBLOCK`` (absent on Windows, which has no named pipes on disk) makes
    opening a FIFO return at once; the check is on the descriptor, so the file
    cannot be swapped between the check and the read (FIBR-0494)."""
    descriptor = os.open(path, flags | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("not a regular file")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _head(path: str, data: bytes | None) -> bytes | None:
    """The first ``_SNIFF_BYTES`` of ``data`` where given, else of ``path``, or
    ``None`` if it cannot be read. Anything but a regular file is unreadable
    here: a named pipe would block a plain open on the GUI thread (FIBR-0548)."""
    if data is not None:
        return data[:_SNIFF_BYTES]
    try:
        with open(path, "rb", opener=open_regular_file) as handle:
            return handle.read(_SNIFF_BYTES)
    except OSError:
        return None


def looks_like_ofx(path: str, data: bytes | None = None) -> bool:
    """OFX detection (FIBR-0008 D10): by extension (``.ofx``/``.qfx``), with a
    bounded content-sniff fallback for a mis-named file. A ``.csv`` extension is
    always CSV."""
    lower = path.lower()
    if lower.endswith((".ofx", ".qfx")):
        return True
    if lower.endswith(".csv"):
        return False
    head = _head(path, data)
    if head is None:
        return False
    head = head.lstrip().upper()
    return head.startswith(b"OFXHEADER") or b"<OFX" in head


def looks_like_pdf(path: str, data: bytes | None = None) -> bool:
    """PDF detection (FIBR-0009 INV-7a): by ``.pdf`` extension, else a bounded
    content-sniff for the ``%PDF-`` magic (an ASCII literal, case-exact). A
    CSV/OFX extension is never PDF."""
    lower = path.lower()
    if lower.endswith(".pdf"):
        return True
    if lower.endswith((".csv", ".ofx", ".qfx")):
        return False
    head = _head(path, data)
    if head is None:
        return False
    return head.lstrip().startswith(b"%PDF-")
