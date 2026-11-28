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


class PdfRefusal(ValueError):
    """A refusal of ours, whose message is written for the user. Only these pass
    the untrusted-PDF boundary as they are; any other ``ValueError`` raised inside
    it is the PDF library's own, internal text, and is replaced (FIBR-0405)."""


class _TooBig(PdfRefusal):
    """The decoded-size refusal, told apart from a stream that will not decode."""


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
        (whose own normalise is then a cheap idempotent re-save)."""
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
        raise ValueError(
            UserMessage(
                QT_TRANSLATE_NOOP(
                    "Refusal",
                    "couldn't read this PDF — try your bank's CSV or OFX export",
                )
            )
        ) from exc


def _normalise_to_plaintext(raw: bytes, password: str | None) -> bytes:
    """Open ``raw`` with ``pikepdf`` and re-save it to an in-memory ``BytesIO``,
    stripping any encryption (D3). Raises ``pikepdf.PasswordError`` on a
    user-password PDF opened without the right password (INV-3). The bytes never
    touch disk (INV-2)."""
    with pikepdf.open(io.BytesIO(raw), password=password or "") as pdf:
        _refuse_a_compression_bomb(pdf)
        _refuse_too_much_text(pdf)
        out = io.BytesIO()
        pdf.save(out)
        return out.getvalue()


def _filters(stream: pikepdf.Stream) -> list[tuple[str, pikepdf.Object | None]]:
    """The stream's filters in the order they decode, each with its parameters."""
    flt = stream.get("/Filter")
    parms = stream.get("/DecodeParms")
    if flt is None:
        return []
    if not isinstance(flt, pikepdf.Array):
        return [(str(flt), parms)]
    return [
        (
            str(name),
            parms[i] if isinstance(parms, pikepdf.Array) and i < len(parms) else None,
        )
        for i, name in enumerate(flt)
    ]


def _refuse_a_compression_bomb(pdf: pikepdf.Pdf) -> None:
    """Raise ``ValueError`` before anything inflates a stream past
    ``_MAX_DECODED_BYTES`` in total (FIBR-0405).

    Every PDF path comes through ``_normalise_to_plaintext``, so this is the one
    place it needs to run. Each stream is decoded under the remaining budget,
    never whole, and charged at its decoded size. Two readers decode the same
    streams later, qpdf while saving and pdfminer while reading, and both
    forgive more than a strict decoder does. So each filter is decoded the way
    they decode it, and a stream that still will not decode is refused when a
    filter after the failure could inflate it (FIBR-0494). What this cannot
    reach is qpdf's own decoding while ``pikepdf.open`` parses the file (object
    and cross-reference streams), which happens first.
    """
    remaining = _MAX_DECODED_BYTES
    for obj in pdf.objects:
        if not isinstance(obj, pikepdf.Stream):
            continue
        is_image = obj.get("/Subtype") == pikepdf.Name.Image
        data = _decode_within(obj.read_raw_bytes(), _filters(obj), remaining, is_image)
        remaining -= len(data)
        if remaining < 0:
            raise _TooBig(_TOO_BIG)


_UNREADABLE = UserMessage(
    QT_TRANSLATE_NOOP(
        "Refusal", "couldn't read this PDF — try your bank's CSV or OFX export"
    )
)
# pdfminer passes these through undecoded, so a filter after one would inflate
# data nothing here measured. No real PDF chains a filter after an image filter.
_IMAGE_FILTERS = frozenset({"/DCTDecode", "/DCT", "/JPXDecode", "/JBIG2Decode"})
# An image filter that pdfminer DOES decode, to a size the stream's own
# parameters set. Allowed only on an image, which the table reader never
# decodes.
_CCITT = frozenset({"/CCITTFaxDecode", "/CCF"})


def _decode_within(
    data: bytes,
    filters: list[tuple[str, pikepdf.Object | None]],
    budget: int,
    is_image: bool,
) -> bytes:
    """``data`` decoded as far as it can be measured, within ``budget``."""
    for index, (name, parms) in enumerate(filters):
        last = index == len(filters) - 1
        if name in _IMAGE_FILTERS or (name in _CCITT and is_image):
            if not last:
                raise PdfRefusal(_UNREADABLE)
            return data  # stays at its stored size
        if name in _CCITT:
            raise PdfRefusal(_UNREADABLE)
        try:
            if name in ("/ASCII85Decode", "/A85"):
                data = _ascii85(data)
            elif name in ("/ASCIIHexDecode", "/AHx"):
                data = _ascii_hex(data)
            elif name in ("/FlateDecode", "/Fl"):
                data = _inflate_capped(data, budget)
            elif name in ("/LZWDecode", "/LZW"):
                data = _lzw_capped(data, budget, _early_change(parms))
            elif name in ("/RunLengthDecode", "/RL"):
                data = _run_length_capped(data, budget)
            else:
                return data  # an unknown filter: no reader can decode it
        except PdfRefusal:
            raise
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


def _inflate_capped(data: bytes, cap: int) -> bytes:
    """``data`` inflated, or ``_TooBig`` once it passes ``cap`` bytes. A stream
    that goes bad part-way raises ``zlib.error``: qpdf then keeps it as stored
    and pdfminer reads it as empty, so neither inflates it."""
    out = zlib.decompressobj().decompress(data, cap + 1)
    if len(out) > cap:
        raise _TooBig(_TOO_BIG)
    return out


def _early_change(parms: pikepdf.Object | None) -> int:
    """LZW's ``EarlyChange`` parameter: 1 unless the stream says 0."""
    if isinstance(parms, pikepdf.Dictionary):
        try:
            return 0 if int(parms.get("/EarlyChange", 1)) == 0 else 1
        except (TypeError, ValueError):
            return 1
    return 1


def _lzw_capped(data: bytes, cap: int, early_change: int) -> bytes:
    """``data`` LZW-decoded (9- to 12-bit codes), or ``_TooBig`` once it passes
    ``cap`` bytes. A code that cannot be decoded ends the data, as in
    pdfminer."""
    table = [bytes([i]) for i in range(256)] + [b"", b""]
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
            if code == 256:
                del table[258:]
                previous, width = None, 9
                continue
            if code == 257:
                return bytes(out)
            if code < len(table) and code != 256:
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
                raise _TooBig(_TOO_BIG)
            size = len(table) + early_change
            width = (
                9 if size < 512 else 10 if size < 1024 else 11 if size < 2048 else 12
            )
    return bytes(out)


def _run_length_capped(data: bytes, cap: int) -> bytes:
    """``data`` RunLength-decoded, or ``_TooBig`` once it passes ``cap`` bytes."""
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
            raise _TooBig(_TOO_BIG)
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
_SHOWS_TEXT = frozenset({b"Tj", b"TJ", b"'", b'"'})
# How deeply one form may draw another before the file is refused.
_MAX_FORM_DEPTH = 12


class _TextCounter(pikepdf.TokenFilter):
    """Counts the text one content stream shows, and which forms it draws how
    often. It keeps no tokens, so a long stream costs no memory."""

    def __init__(self) -> None:
        super().__init__()
        self.glyphs = 0
        self.forms: dict[str, int] = {}
        self._pending = 0
        self._name: str | None = None

    def handle_token(self, token: pikepdf.Token | None = None) -> None:
        if token is None:
            return None
        kind = token.type_
        if kind == pikepdf.TokenType.string:
            raw = token.raw_value
            # At least the bytes the string holds: an escape or a hex digit
            # pair is one byte, so neither is undercounted.
            self._pending += (len(raw) - 1) // 2 if raw[:1] == b"<" else len(raw) - 2
        elif kind == pikepdf.TokenType.name_:
            self._name = str(token.raw_value, "latin-1")
        elif kind == pikepdf.TokenType.word:
            operator = token.raw_value
            if operator in _SHOWS_TEXT:
                self.glyphs += self._pending
                if self.glyphs > _MAX_PAGE_GLYPHS:
                    raise PdfRefusal(_TOO_MUCH_TEXT)
            elif operator == b"Do" and self._name is not None:
                self.forms[self._name] = self.forms.get(self._name, 0) + 1
            self._pending = 0
        return None


def _refuse_too_much_text(pdf: pikepdf.Pdf) -> None:
    """Raise ``PdfRefusal`` when one page, counting each form as often as it is
    drawn, shows more than ``_MAX_PAGE_GLYPHS`` bytes of text, or the document
    more than ``_MAX_PDF_GLYPHS`` (FIBR-0494). Runs after the decoded-size
    check, so every stream it decodes is already bounded."""
    form_glyphs: dict[tuple[int, int], int] = {}

    def count(page: pikepdf.Page, depth: int) -> int:
        counter = _TextCounter()
        # A stream qpdf cannot decode keeps what was counted before the fault;
        # the table reader then fails on it through its own boundary.
        with suppress(pikepdf.PdfError):
            page.get_filtered_contents(counter)
        total = counter.glyphs
        resources = page.obj.get("/Resources")
        if not isinstance(resources, pikepdf.Dictionary):
            return total
        xobjects = resources.get("/XObject")
        if not isinstance(xobjects, pikepdf.Dictionary):
            return total
        for name, times in counter.forms.items():
            form = xobjects.get(name)
            if (
                isinstance(form, pikepdf.Stream)
                and form.get("/Subtype") == pikepdf.Name.Form
            ):
                total += times * form_count(form, resources, depth + 1)
                if total > _MAX_PAGE_GLYPHS:
                    raise PdfRefusal(_TOO_MUCH_TEXT)
        return total

    def form_count(
        form: pikepdf.Stream, inherited: pikepdf.Dictionary, depth: int
    ) -> int:
        key = form.objgen
        if key in form_glyphs:
            return form_glyphs[key]
        if depth > _MAX_FORM_DEPTH:  # also how a form that draws itself ends
            raise PdfRefusal(_UNREADABLE)
        own = form.get("/Resources")
        resources = own if isinstance(own, pikepdf.Dictionary) else inherited
        as_page = pikepdf.Page(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Page, Contents=form, Resources=resources
            )
        )
        form_glyphs[key] = count(as_page, depth)
        return form_glyphs[key]

    document = 0
    for page in pdf.pages:
        document += count(page, 0)
        if document > _MAX_PDF_GLYPHS:
            raise PdfRefusal(_TOO_MUCH_TEXT)
