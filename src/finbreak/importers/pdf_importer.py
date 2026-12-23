"""PdfImporter — an **extractor** (not a second parser) for FIBR-0009.

A PDF statement is a printed page: many banks print transactions as a ruled
table, which ``pdfplumber`` lifts off the page as rows of cells. The design
(D1) is to **extract the transaction table and serialise it to CSV text**, then
feed the *existing, unchanged* CSV pipeline (``read_header`` -> ``match_profile``
-> ``CsvImporter.parse`` -> ``preview`` -> ``commit_import``) verbatim — a PDF is
imported as "a CSV we happened to lift off a page". So there is no PDF money
parser; a PDF amount obeys the identical contract as a manually-typed one.

Every PDF is normalised **in memory only** through ``pikepdf`` (qpdf): opening
the source bytes and re-saving them to a ``BytesIO`` strips any encryption —
owner-only *or* user-password — and yields plaintext bytes handed straight to
``pdfplumber`` (INV-2). The module reads/writes **no** file: the decrypted bytes
never touch disk (security-model INV-4). A **user-password** PDF opened without
the right password raises ``pikepdf.PasswordError`` (re-exported here as the
prompt signal, INV-3); an owner-only or plaintext PDF opens with no prompt (D3).

The extractor is resource-bounded (INV-9): more than ``_MAX_PDF_PAGES`` pages or
a candidate with more than ``_MAX_PDF_ROWS`` data rows is refused with a friendly
``ValueError`` — the byte cap is upstream (``ImportService.read_file_bytes``).
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import itertools
import re
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

import pikepdf

from finbreak.errors import QT_TRANSLATE_NOOP, UserMessage

if TYPE_CHECKING:
    from pdfplumber.pdf import PDF

# Re-exported so callers gate the password prompt on the module's own signal
# rather than importing pikepdf themselves (INV-3). ``PdfError`` is the base qpdf
# error (a corrupt/truncated but %PDF-sniffed file) — re-exported so the wizard's
# error net can catch it without importing pikepdf (``PasswordError`` is NOT a
# subclass of it, so the net must name both).
PasswordError = pikepdf.PasswordError
PdfError = pikepdf.PdfError

# Page + row caps (INV-9, security-model INV-5b). Strict (``>``), matching the
# byte cap. Orders of magnitude above any real personal statement; one-line
# tunable. The byte cap (_MAX_IMPORT_BYTES) lives on the service.
_MAX_PDF_PAGES = 500
_MAX_PDF_ROWS = 100_000
# What the PDF's streams may INFLATE to, all together. Nothing bounded it: a
# 255 KB file whose page content inflated to 256 MB took an import to ~560 MB
# resident, and the 16 MiB input cap allows ~16 GB (FIBR-0405, measured
# 2026-09-29). A real statement's streams come to a few MB.
_MAX_DECODED_BYTES = 64 * 1024 * 1024
_TOO_BIG = UserMessage(
    QT_TRANSLATE_NOOP(
        "Refusal",
        "this PDF expands to far more data than a bank statement — "
        "try your bank's CSV or OFX export",
    )
)


_UNREADABLE = UserMessage(
    QT_TRANSLATE_NOOP(
        "Refusal", "couldn't read this PDF — try your bank's CSV or OFX export"
    )
)


class PdfRefusal(ValueError):
    """A refusal of ours, whose message is written for the user. Only these pass
    the untrusted-PDF boundary as they are; any other ``ValueError`` raised inside
    it is the PDF library's own, internal text, and is replaced (FIBR-0405)."""


# A cell may be an empty ``str`` or ``None`` depending on table settings; both
# are treated as empty. The type is ``str | None`` end-to-end (mypy-0).
type _Table = list[list[str | None]]


def _fold(cell: str | None) -> str:
    """Whitespace-fold a header cell for grouping (D8) — ``None`` -> ``""``."""
    return " ".join((cell or "").split())


def _uniquify_header(header: list[str | None]) -> list[str]:
    """Rewrite a table's header row to a **collision-free unique** ``list[str]``
    (D13), so the reused ``signature_for`` / ``match_profile`` never raise their
    duplicate-header ``ValueError`` on a real bank PDF.

    A blank cell, or a later duplicate of an already-kept label, becomes a
    positional placeholder ``"Column {n}"`` (1-based); the **first** occurrence of
    a label keeps it. Each generated placeholder is then checked against **all
    other** final cells (not just earlier ones — so a placeholder colliding with
    an untouched real ``"Column 1"`` label is caught) and re-suffixed ``_2``,
    ``_3``, … until unique. Already-unique non-blank labels are left untouched.
    """
    kept: list[str] = []
    slots: list[tuple[str, bool]] = []  # (value, is_placeholder)
    for position, cell in enumerate(header, start=1):
        label = (cell or "").strip()
        if label and label not in kept:
            kept.append(label)
            slots.append((label, False))
        else:
            slots.append((f"Column {position}", True))

    final = [value for value, _ in slots]
    for index, (value, is_placeholder) in enumerate(slots):
        if not is_placeholder:
            continue
        candidate, suffix = value, 2
        while any(candidate == final[j] for j in range(len(final)) if j != index):
            candidate = f"{value}_{suffix}"
            suffix += 1
        final[index] = candidate
    return final


def group_tables_by_header(tables: list[_Table]) -> list[_Table]:
    """Group raw extracted tables into candidate tables (a **pure** helper —
    raw tables in, grouped + header-uniquified candidates out; unit-testable on
    synthetic ``list[list[list]]`` without a PDF fixture).

    Owns the D8 cross-page grouping **and** the D13 header-uniquify: tables whose
    header row (row 0, whitespace-folded) is identical are grouped into one
    candidate — the first member keeps the (uniquified) header, later members
    contribute their data rows (their repeated header row already excluded, since
    grouping is keyed on it). Distinct headers stay separate candidates, in
    first-occurrence order (page then table).
    """
    groups: dict[tuple[str, ...], _Table] = {}
    order: list[tuple[str, ...]] = []
    for table in tables:
        if not table:
            continue
        key = tuple(_fold(cell) for cell in table[0])
        if key not in groups:
            header: list[str | None] = list(_uniquify_header(table[0]))
            groups[key] = [header]
            order.append(key)
        groups[key].extend(table[1:])  # data rows; the repeated header is row 0
    return [groups[key] for key in order]


def table_to_text(table: _Table) -> str:
    """Serialise one candidate table to CSV text (D1): ``csv.writer``, an empty
    or ``None`` cell -> ``""``. Row 0 is the already-uniquified header (D13), so
    the reused ``read_header`` / ``signature_for`` consume it directly."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for row in table:
        writer.writerow(["" if cell is None else cell for cell in row])
    return buffer.getvalue()


def default_table_index(candidates: list[_Table]) -> int:
    """The candidate to import when nobody picks one (FIBR-0009 D7): the table
    with the most **data** rows (the transactions table dwarfs a summary table);
    ties break by first-occurrence order — page then table — which ``max`` keeps.

    Module-level rather than a wizard ``@staticmethod`` because the batch import
    has no table chooser and must apply the identical rule from a headless
    service (FIBR-0085 §4.3)."""
    return max(range(len(candidates)), key=lambda i: len(candidates[i]) - 1)


class PdfImporter:
    def candidate_tables(
        self, pdf_bytes: bytes, password: str | None = None
    ) -> list[_Table]:
        """The candidate transaction tables in ``pdf_bytes`` (named to avoid
        colliding with ``pdfplumber``'s own ``page.extract_tables()`` it wraps).

        Opens the PDF through ``open_pdf`` (normalise, decrypt, page cap), then
        reads it with ``tables_in``. Raises ``pikepdf.PasswordError`` on a
        bad/absent **user** password (INV-3), and a friendly ``ValueError`` on no
        usable table (INV-5) or an over-large page/row count (INV-9).
        """
        with open_pdf(pdf_bytes, password) as pdf:
            return self.tables_in(pdf)

    def tables_in(self, pdf: PDF) -> list[_Table]:
        """The candidate tables in an already-opened PDF: every page's
        ``extract_tables()``, grouped (D8) with uniquified headers (D13),
        header-only (0-data-row) tables dropped, and the row cap applied (INV-9).
        Takes the document so a caller that already read it another way does
        not open it again (FIBR-0470)."""

        def extract() -> list[_Table]:
            raw: list[_Table] = []
            for page in pdf.pages:  # iterate, never index .pages[0] (INV-5)
                raw.extend(page.extract_tables())
                page.close()  # else every page's objects stay cached (FIBR-0494)
            return raw

        raw_tables = read_untrusted(extract)
        candidates = [c for c in group_tables_by_header(raw_tables) if len(c) > 1]
        for candidate in candidates:
            if len(candidate) - 1 > _MAX_PDF_ROWS:
                raise ValueError(
                    UserMessage(
                        QT_TRANSLATE_NOOP(
                            "Refusal",
                            "a table in this PDF has too many rows to import — "
                            "try your bank's CSV or OFX export",
                        )
                    )
                )
        if not candidates:
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "couldn't read a table from this PDF — "
                        "try your bank's CSV or OFX export",
                    )
                )
            )
        return candidates

    @staticmethod
    def decrypt_to_plaintext(data: bytes, password: str | None = None) -> bytes:
        """In-memory-decrypt ``data`` to plaintext PDF bytes (FIBR-0050 D6), re-raising
        ``pikepdf.PasswordError`` on a bad/absent user password. A thin public wrapper
        over ``_normalise_to_plaintext`` so the wizard can decrypt **once** and hand
        the plaintext to both the Standard Bank reader and the generic extractor
        (whose own normalise re-saves already-plaintext bytes and runs the
        checks again)."""
        return _normalise_to_plaintext(data, password)


@contextmanager
def open_pdf(pdf_bytes: bytes, password: str | None = None) -> Iterator[PDF]:
    """``pdf_bytes`` normalised (decrypted, decoded size checked) and opened with
    ``pdfplumber``, refused past ``_MAX_PDF_PAGES`` (INV-9). Both PDF readers
    open through here, so neither can skip a check. Use it with ``with``.
    ``pikepdf.PasswordError`` passes through for the prompt (INV-3)."""
    import pdfplumber

    plaintext = _normalise_to_plaintext(pdf_bytes, password)
    pdf = read_untrusted(lambda: pdfplumber.open(io.BytesIO(plaintext)))
    try:
        if read_untrusted(lambda: len(pdf.pages)) > _MAX_PDF_PAGES:
            raise PdfRefusal(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "this PDF has too many pages to import — "
                        "try your bank's CSV or OFX export",
                    )
                )
            )
        yield pdf
    finally:
        # pdfplumber's close() builds every page again, so a page that broke
        # the read raises the library's raw error a second time, replacing the
        # friendly one (FIBR-0470 review). The document is in memory, and the
        # read has already succeeded or failed by now, so a close error is
        # dropped.
        with suppress(Exception):
            pdf.close()


def read_untrusted[T](read: Callable[[], T]) -> T:
    """``read()``, with any error the PDF library raises replaced by a friendly
    ``ValueError`` (the untrusted-PDF boundary; mirrors OFX D7, indie-review
    H-D). pdfplumber/pdfminer raise a broad, non-ValueError exception tree on a
    content stream, font table or encoding they cannot handle, and their own
    ``ValueError`` text is internal (FIBR-0405). Our ``PdfRefusal`` passes as it
    is."""
    try:
        return read()
    except PdfRefusal:
        raise
    except Exception as exc:
        raise ValueError(_UNREADABLE) from exc


def _normalise_to_plaintext(raw: bytes, password: str | None) -> bytes:
    """Open ``raw`` with ``pikepdf`` and re-save it to an in-memory ``BytesIO``,
    stripping any encryption (D3). Raises ``pikepdf.PasswordError`` on a
    user-password PDF opened without the right password (INV-3). The bytes never
    touch disk (INV-2)."""
    with pikepdf.open(io.BytesIO(raw), password=password or "") as pdf:
        _refuse_a_compression_bomb(pdf)
        out = io.BytesIO()
        pdf.save(out)
    plain = out.getvalue()
    _refuse_too_much_content(plain)
    return plain


def _filters(stream: pikepdf.Stream) -> list[tuple[str, pikepdf.Object | None]]:
    """The stream's filters in the order they decode, each with its parameters.
    One parameters dictionary beside an array of filters applies to each of
    them, as qpdf and pdfminer read it."""
    flt = stream.get("/Filter")
    parms = stream.get("/DecodeParms")
    if flt is None:
        return []
    names = list(flt) if isinstance(flt, pikepdf.Array) else [flt]
    if isinstance(parms, pikepdf.Array):
        each = [parms[i] if i < len(parms) else None for i in range(len(names))]
    else:
        each = [parms] * len(names)
    return [(str(name), p) for name, p in zip(names, each, strict=True)]


def _refuse_a_compression_bomb(pdf: pikepdf.Pdf) -> None:
    """Raise ``ValueError`` before anything inflates a stream past
    ``_MAX_DECODED_BYTES`` in total (FIBR-0405).

    Every PDF path comes through ``_normalise_to_plaintext``, so this is the one
    place it needs to run. Each stream is decoded under the remaining budget,
    never whole, and charged at its decoded size. Two readers decode the same
    streams later, qpdf while saving and pdfminer while reading, and both
    forgive more than a strict decoder does. So each filter is decoded the way
    they decode it, and a stream that still will not decode is refused when any
    filter follows the failure (FIBR-0494). What this cannot reach is qpdf's
    own decoding while ``pikepdf.open`` parses the file (object and
    cross-reference streams), which happens first.
    """
    remaining = _MAX_DECODED_BYTES
    images = _read_only_as_images(pdf)
    for obj in pdf.objects:
        if not isinstance(obj, pikepdf.Stream):
            continue
        data = _decode_within(
            obj.read_raw_bytes(), _filters(obj), remaining, obj.objgen in images
        )
        remaining -= len(data)
        if remaining < 0:
            raise PdfRefusal(_TOO_BIG)


_CONTAINERS = (pikepdf.Dictionary, pikepdf.Array, pikepdf.Stream)
# Keys under which a stream is read only as an image, never decoded by the
# table reader.
_IMAGE_KEYS = frozenset({"/SMask", "/Mask", "/Thumb"})


def _children(node: pikepdf.Object) -> Iterator[tuple[object, pikepdf.Object]]:
    """Each key or index of a dictionary, stream or array, with its value."""
    if isinstance(node, pikepdf.Array):
        yield from enumerate(node)
    else:
        yield from node.items()


def _read_only_as_images(pdf: pikepdf.Pdf) -> set[tuple[int, int]]:
    """The streams marked ``/Subtype /Image`` that nothing reaches except as an
    image: through an ``/XObject`` dictionary used for nothing else, or as a
    mask or thumbnail. The mark is whatever the file says: pdfminer decodes a
    stream it reads as page content, or for a font, however it is marked, and
    decodes an image only to draw it, which the table reader never does
    (FIBR-0545)."""
    as_image: set[tuple[int, int]] = set()
    otherwise: set[tuple[int, int]] = set()
    xobject_maps: set[tuple[int, int]] = set()
    used_elsewhere: set[tuple[int, int]] = set()
    # Streams an indirect object holds as a direct value: an image use when
    # that object is an /XObject dictionary and nothing else.
    held: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for owner in (pdf.trailer, *pdf.objects):
        if not isinstance(owner, _CONTAINERS):
            continue
        if owner.get("/Type") == pikepdf.Name.Page and owner.is_indirect:
            used_elsewhere.add(owner.objgen)  # pdfminer may read any as a page
        pending: list[tuple[pikepdf.Object, bool, bool]] = [(owner, False, True)]
        while pending:
            node, is_map, top = pending.pop()
            for key, child in _children(node):
                if not isinstance(child, _CONTAINERS):
                    continue
                if not child.is_indirect:
                    pending.append((child, key == "/XObject", False))
                    continue
                if isinstance(child, pikepdf.Dictionary):
                    is_xobjects = key == "/XObject"
                    (xobject_maps if is_xobjects else used_elsewhere).add(child.objgen)
                if not isinstance(child, pikepdf.Stream):
                    continue
                if is_map or key in _IMAGE_KEYS:
                    as_image.add(child.objgen)
                elif top and owner.is_indirect:
                    held.append((owner.objgen, child.objgen))
                else:
                    otherwise.add(child.objgen)
    only_maps = xobject_maps - used_elsewhere
    for owner_id, stream_id in held:
        (as_image if owner_id in only_maps else otherwise).add(stream_id)
    return {
        objgen
        for objgen in as_image - otherwise
        if pdf.get_object(objgen).get("/Subtype") == pikepdf.Name.Image
    }


# pdfminer passes these through undecoded, so a filter after one would inflate
# data nothing here measured. No real PDF chains a filter after an image filter.
_IMAGE_FILTERS = frozenset({"/DCTDecode", "/DCT", "/JPXDecode", "/JBIG2Decode"})
# An image filter that pdfminer DOES decode, to a size the stream's own
# parameters set. Allowed only on an image, which the table reader never
# decodes.
_CCITT = frozenset({"/CCITTFaxDecode", "/CCF"})


class _BrokenFlate(Exception):
    """A Flate stream that went bad, with what it inflated to before the
    fault."""

    def __init__(self, decoded: bytes) -> None:
        super().__init__()
        self.decoded = decoded


def _decode_within(
    data: bytes,
    filters: list[tuple[str, pikepdf.Object | None]],
    budget: int,
    is_image: bool,
) -> bytes:
    """``data`` decoded as far as it can be measured. Refused past ``budget``,
    when any filter follows an image filter, an unknown one or a decode failure,
    and for a CCITT filter on a stream that is not read only as an image."""
    for index, (name, parms) in enumerate(filters):
        last = index == len(filters) - 1
        if name in _IMAGE_FILTERS or (name in _CCITT and is_image):
            if not last:
                raise PdfRefusal(_UNREADABLE)
            return data  # stays at its stored size
        if name in _CCITT:
            raise PdfRefusal(_UNREADABLE)
        if name == "/Crypt":
            continue  # qpdf passes the data on to the filters after it
        try:
            if name in ("/ASCII85Decode", "/A85"):
                data = _ascii85(data)
            elif name in ("/ASCIIHexDecode", "/AHx"):
                data = _ascii_hex(data)
            elif name in ("/FlateDecode", "/Fl"):
                data = _inflate_capped(data, budget)
            elif name in ("/LZWDecode", "/LZW"):
                data = _lzw_as_read(data, budget, _early_change(parms))
            elif name in ("/RunLengthDecode", "/RL"):
                data = _run_length_capped(data, budget)
            elif last:
                return data  # an unknown filter: no reader can decode it
            else:
                raise PdfRefusal(_UNREADABLE)  # nothing measures what follows
        except PdfRefusal:
            raise
        except _BrokenFlate as broken:
            if last:  # the readers keep what inflated before the fault
                return max(data, broken.decoded, key=len)
            raise PdfRefusal(_UNREADABLE) from None
        except (ValueError, zlib.error):
            if last:
                return data  # nothing after it could inflate what will not decode
            raise PdfRefusal(_UNREADABLE) from None
    return data


_A85_START = re.compile(rb"^\s*<?\s*~\s*")
_A85_END = re.compile(rb"\s*~\s*>?\s*$")


def _ascii85(data: bytes) -> bytes:
    """ASCII85 decoded as pdfminer decodes it: a leading ``<~`` or ``~`` and a
    trailing ``~`` or ``~>`` are both optional."""
    data = _A85_END.sub(b"", _A85_START.sub(b"", data))
    return base64.a85decode(data, ignorechars=b" \t\n\r\x0b\x0c\x00")


def _ascii_hex(data: bytes) -> bytes:
    """ASCIIHex decoded per the PDF spec: white space ignored, ``>`` ends the
    data, and an odd last digit is read as if a 0 followed it."""
    digits = re.sub(rb"\s", b"", data).split(b">")[0]
    if len(digits) % 2:
        digits += b"0"
    return binascii.unhexlify(digits)


# How much stored data one step of the inflate feeds in at once.
_INFLATE_STEP = 64 * 1024


def _inflate_capped(data: bytes, cap: int) -> bytes:
    """``data`` inflated, or refused once it passes ``cap`` bytes. A stream
    that goes bad raises ``_BrokenFlate`` with what it inflated to before the
    fault: qpdf reads that much, and pdfminer keeps all of it when the fault is
    in the checksum at the end (FIBR-0545)."""
    inflater = zlib.decompressobj()
    out = bytearray()
    for start in range(0, len(data), _INFLATE_STEP):
        step = data[start : start + _INFLATE_STEP]
        before = inflater.copy()
        try:
            out += _inflate_step(inflater, step, cap - len(out))
        except zlib.error:
            # Again a byte at a time, to keep the output before the fault.
            for offset in range(len(step)):
                try:
                    out += _inflate_step(
                        before, step[offset : offset + 1], cap - len(out)
                    )
                except zlib.error:
                    raise _BrokenFlate(bytes(out)) from None
        if inflater.eof:
            break
    return bytes(out)


def _inflate_step(inflater: zlib._Decompress, data: bytes, room: int) -> bytes:
    """What ``data`` inflates to, or a refusal once that passes ``room``."""
    out = bytearray()
    while data and not inflater.eof:
        out += inflater.decompress(data, room - len(out) + 1)
        if len(out) > room:
            raise PdfRefusal(_TOO_BIG)
        data = inflater.unconsumed_tail
    return bytes(out)


def _early_change(parms: pikepdf.Object | None) -> int:
    """LZW's ``EarlyChange`` parameter: 1 unless the stream says 0."""
    if isinstance(parms, pikepdf.Dictionary):
        try:
            return 0 if int(parms.get("/EarlyChange", 1)) == 0 else 1
        except (TypeError, ValueError):
            return 1
    return 1


# LZW codes above the 256 byte values: two controls, then the table's entries.
_LZW_CLEAR = 256
_LZW_END = 257
_LZW_FIRST_ENTRY = 258


def _lzw_capped(data: bytes, cap: int, early_change: int) -> bytes:
    """``data`` LZW-decoded (9- to 12-bit codes), or refused once it
    passes ``cap`` bytes. A code that cannot be decoded ends the data, as in
    pdfminer."""
    table = [bytes([i]) for i in range(256)] + [b"", b""]  # the controls' slots
    out = bytearray()
    previous: bytes | None = None
    width, buffer, held = 9, 0, 0
    for byte in data:
        buffer = (buffer << 8) | byte
        held += 8
        while held >= width:
            held -= width
            code = buffer >> held
            buffer &= (1 << held) - 1
            if code == _LZW_CLEAR:
                del table[_LZW_FIRST_ENTRY:]
                previous, width = None, 9
                continue
            if code == _LZW_END:
                return bytes(out)
            if code < len(table):
                entry = table[code]
            elif code == len(table) and previous is not None:
                entry = previous + previous[:1]
            else:
                return bytes(out)
            if previous is not None and len(table) < 4096:
                table.append(previous + entry[:1])
            previous = entry
            out += entry
            if len(out) > cap:
                raise PdfRefusal(_TOO_BIG)
            size = len(table) + early_change
            width = (
                9 if size < 512 else 10 if size < 1024 else 11 if size < 2048 else 12
            )
    return bytes(out)


def _lzw_as_read(data: bytes, cap: int, early_change: int) -> bytes:
    """LZW decoded as the readers decode it: qpdf honours ``EarlyChange 0``,
    and pdfminer, reading a stream qpdf could not decode, ignores it. So a
    stream that says 0 is charged the larger of the two."""
    as_read = _lzw_capped(data, cap, 1)
    if early_change == 0:
        as_read = max(as_read, _lzw_capped(data, cap, 0), key=len)
    return as_read


def _run_length_capped(data: bytes, cap: int) -> bytes:
    """``data`` RunLength-decoded, or refused once it passes ``cap`` bytes."""
    out = bytearray()
    index = 0
    while index < len(data):
        length = data[index]
        index += 1
        if length == 128:
            break
        if length < 128:
            out += data[index : index + length + 1]
            index += length + 1
        else:
            out += data[index : index + 1] * (257 - length)
            index += 1
        if len(out) > cap:
            raise PdfRefusal(_TOO_BIG)
    return bytes(out)


# What one page, and the whole document, may show. pdfminer builds an object of
# about 2 KB for each letter it reads, so a 1 KB file showing 400 000 letters on
# one page took 817 MB (measured 2026-11-28), well inside the decoded-size
# budget. A dense statement page shows under 20 000. Counted in bytes of shown
# text, which is at least one per letter.
_MAX_PAGE_GLYPHS = 100_000
_MAX_PDF_GLYPHS = 2_000_000
_TOO_MUCH_TEXT = UserMessage(
    QT_TRANSLATE_NOOP(
        "Refusal",
        "this PDF holds far more text than a bank statement — "
        "try your bank's CSV or OFX export",
    )
)
# What pdfminer's other objects for one page, and for the whole document, may
# come to, estimated by ``_pdf_count``, which also charges each byte of
# content it reads. A page may come to what the text limit allows, 200 MB.
# Pages are released once read, so the document limit bounds the work a whole
# read does rather than its memory.
_MAX_PAGE_LAYOUT_BYTES = 200 * 1024 * 1024
_MAX_PDF_LAYOUT_BYTES = 50 * _MAX_PAGE_LAYOUT_BYTES
# What the fonts pdfminer keeps for the whole read may come to: it keeps each
# font it reaches by reference until the read ends (FIBR-0562).
_MAX_PDF_FONT_BYTES = _MAX_PAGE_LAYOUT_BYTES


def _refuse_too_much_content(plain: bytes) -> None:
    """Raise ``PdfRefusal`` when one page, counting each form as often as it is
    drawn, shows more than ``_MAX_PAGE_GLYPHS`` bytes of text, or the document
    more than ``_MAX_PDF_GLYPHS`` (FIBR-0494); or when the page's other objects
    would pass ``_MAX_PAGE_LAYOUT_BYTES``, or the document's
    ``_MAX_PDF_LAYOUT_BYTES`` (FIBR-0545). Each font pdfminer builds is
    charged, and the fonts it keeps for the whole read may not pass
    ``_MAX_PDF_FONT_BYTES`` (FIBR-0562).

    ``plain`` is the file as qpdf saved it, which is what the table reader
    reads, and pdfminer's own interpreter runs over it with a device that
    builds nothing and counts. So the count reads each operator, operand, name
    and form exactly as the reader will. A model of pdfminer read some
    content differently and was got past (FIBR-0545 review). A file pdfminer
    cannot read is refused here, as the reader would fail on it."""
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser

    from finbreak.importers._pdf_count import CountingInterpreter

    document_glyphs = document_layout = 0
    try:
        interpreter = CountingInterpreter(
            _MAX_PAGE_GLYPHS,
            lambda: _MAX_PAGE_LAYOUT_BYTES,
            refuse_text=lambda: PdfRefusal(_TOO_MUCH_TEXT),
            refuse_layout=lambda: PdfRefusal(_TOO_BIG),
            refuse_depth=lambda: PdfRefusal(_UNREADABLE),
            max_held_fonts=_MAX_PDF_FONT_BYTES,
        )
        pages = PDFPage.create_pages(PDFDocument(PDFParser(io.BytesIO(plain))))
        # The reader refuses a file past the page limit without reading it.
        for page in itertools.islice(pages, _MAX_PDF_PAGES):
            glyphs, layout = interpreter.count(page)
            document_glyphs += glyphs
            document_layout += layout
            if document_glyphs > _MAX_PDF_GLYPHS:
                raise PdfRefusal(_TOO_MUCH_TEXT)
            if document_layout > _MAX_PDF_LAYOUT_BYTES:
                raise PdfRefusal(_TOO_BIG)
    except PdfRefusal:
        raise
    except Exception as exc:
        raise PdfRefusal(_UNREADABLE) from exc
