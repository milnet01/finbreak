"""Counting what pdfminer would build for a page, by running pdfminer.

The PDF importer refuses a file whose pages would make pdfminer build too
many objects (FIBR-0494, FIBR-0545). The count runs pdfminer's own
interpreter with a device that builds nothing, so it reads every operator,
operand, name, resource and form exactly as the table reader will. Only
``execute`` is copied, so the parser it makes can charge each token it holds:
pdfminer keeps every operand, and every item of an open array, until an
operator takes it.

pdfminer also builds every font a page or form lists, used or not, and one
line of a font can map four billion codes, each an entry pdfminer makes
(FIBR-0562). The count builds no font: ``charge_font`` charges what the
build would cost, running pdfminer's own ToUnicode, Type 1 and TrueType
parsers with maps that charge each entry and keep none.
"""

from __future__ import annotations

import struct
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from io import BytesIO
from typing import Any, cast

from pdfminer import settings
from pdfminer.cmapdb import CMapDB, CMapParser, FileUnicodeMap
from pdfminer.pdfdevice import PDFDevice
from pdfminer.pdffont import (
    FontMetricsDB,
    PDFCIDFont,
    PDFFont,
    TrueTypeFont,
    Type1FontHeaderParser,
)
from pdfminer.pdfinterp import (
    PDFContentParser,
    PDFInterpreterError,
    PDFPageInterpreter,
    PDFResourceManager,
)
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import (
    PDFStream,
    dict_value,
    int_value,
    list_value,
    resolve1,
    stream_value,
)
from pdfminer.psparser import PSEOF, PSKeyword, keyword_name, literal_name
from pdfminer.utils import choplist

# The pdfminer code the count relies on: ``execute`` and the font building,
# copied or followed below, and what the charges hook into. A test fails when
# an upgrade changes any of it, so the copies and the hooks are read against
# it again.
PDFMINER_RELIED_ON = (
    "pdfinterp.PDFPageInterpreter.execute",
    "pdfinterp.PDFPageInterpreter.dup",
    "pdfinterp.PDFPageInterpreter.subinterp",
    "pdfinterp.PDFPageInterpreter.render_contents",
    "pdfinterp.PDFPageInterpreter.process_page",
    "pdfinterp.PDFPageInterpreter.do_Do",
    "pdfinterp.PDFPageInterpreter.do_q",
    "pdfinterp.PDFPageInterpreter.do_TJ",
    "pdfinterp.PDFPageInterpreter.do_EI",
    "pdfinterp.PDFContentParser.fillfp",
    "pdfinterp.PDFContentParser.do_keyword",
    "psparser.PSStackParser.nextobject",
    "psparser.PSStackParser.start_type",
    "psparser.PSStackParser.push",
    "pdfinterp.PDFPageInterpreter.init_resources",
    "pdfinterp.PDFResourceManager.get_font",
    "pdffont.PDFFont.__init__",
    "pdffont.PDFSimpleFont.__init__",
    "pdffont.PDFType1Font.__init__",
    "pdffont.PDFType3Font.__init__",
    "pdffont.PDFCIDFont.__init__",
    "pdffont.PDFCIDFont.get_cmap_from_spec",
    "pdffont.PDFCIDFont._get_cmap_name",
    "pdffont.get_widths",
    "pdffont.get_widths2",
    "pdffont.Type1FontHeaderParser.get_encoding",
    "pdffont.Type1FontHeaderParser.do_keyword",
    "pdffont.TrueTypeFont.__init__",
    "pdffont.TrueTypeFont.create_unicode_map",
    "pdffont.TrueTypeFont.parse_cmap_format_0",
    "pdffont.TrueTypeFont.parse_cmap_format_2",
    "pdffont.TrueTypeFont.parse_cmap_format_4",
    "pdffont.TrueTypeFont.parse_cmap_format_6",
    "pdffont.TrueTypeFont.parse_cmap_format_10",
    "pdffont.TrueTypeFont.parse_cmap_format_12",
    "cmapdb.FileUnicodeMap.add_cid2unichr",
    "cmapdb.CMapParser.__init__",
    "cmapdb.CMapParser.run",
    "cmapdb.CMapParser.do_keyword",
    "encodingdb.EncodingDB.get_encoding",
    "pdftypes.resolve_all",
    "utils.choplist",
)
PDFMINER_RELIED_ON_SHA256 = (
    "4f72143cc78f0e29046c6b7fa943d6cf70af504a3060f96ec81f6b0b0e85b222"
)


# What pdfminer's objects cost it (measured 2026-12-03): a painted rectangle
# about 12 KB, a new part of a path about 5 KB, a line or curve about 2 KB, a
# drawn form or image about 2 KB, and an operand it holds about 120 bytes.
# 50 000 rectangles on one page took 589 MB.
_SEGMENT_COST = {"m": 5_120, "l": 2_048, "c": 2_048, "v": 2_048, "y": 2_048, "h": 1_024}
_FIGURE_COST = 2_048
_OPERAND_COST = 128
# A saved graphics state (``q``), about 420 bytes (measured 2026-12-03).
_SAVED_STATE_COST = 512
# How deeply one form may draw another before the file is refused.
_MAX_FORM_DEPTH = 12
# What pdfminer builds for each code a font maps, in a ToUnicode map, a widths
# table, an encoding or a TrueType cmap: up to 383 bytes while building it,
# for a vertical width (measured 2026-12-07 with tracemalloc).
FONT_CODE_COST = 512
# What pdfminer builds for each font besides its codes: 14 KB kept for a
# Type 1 font that is not a standard one, with its default widths and a copy
# of its encoding, and up to 39 KB held while one is built, its parser
# included (measured 2026-12-07 with tracemalloc).
FONT_COST = 48 * 1024
# What setting a code a TrueType cmap has already set costs: time only, so
# about as much as reading the bytes that ask for it.
_REPEAT_COST = 16


class _Budget:
    """One page's running count, shared by every interpreter and parser the
    page's forms start."""

    def __init__(
        self,
        max_glyphs: int,
        max_layout: Callable[[], int],
        refuse_text: Callable[[], Exception],
        refuse_layout: Callable[[], Exception],
        refuse_depth: Callable[[], Exception],
    ) -> None:
        self.max_glyphs = max_glyphs
        self.max_layout = max_layout
        self.refuse_text = refuse_text
        self.refuse_layout = refuse_layout
        self.refuse_depth = refuse_depth
        self.glyphs = 0
        self.layout = 0
        self.depth = 0

    def charge(self, cost: int) -> None:
        self.layout += cost
        if self.layout > self.max_layout():
            raise self.refuse_layout()


class _CountingDevice(PDFDevice):
    """Counts the text, shapes, forms and images pdfminer hands a device."""

    def __init__(self, rsrcmgr: PDFResourceManager, budget: _Budget) -> None:
        super().__init__(rsrcmgr)
        self.budget = budget

    def render_string(
        self, textstate: Any, seq: Any, ncs: Any, graphicstate: Any
    ) -> None:
        budget = self.budget
        budget.glyphs += _text_bytes(seq)
        if budget.glyphs > budget.max_glyphs:
            raise budget.refuse_text()

    def paint_path(
        self, graphicstate: Any, stroke: bool, fill: bool, evenodd: bool, path: Any
    ) -> None:
        self.budget.charge(sum(_SEGMENT_COST.get(segment[0], 0) for segment in path))

    def begin_figure(self, name: str, bbox: Any, matrix: Any) -> None:
        self.budget.charge(_FIGURE_COST)


def _text_bytes(seq: Any) -> int:
    """The bytes of every string in ``seq``, nested lists included: at least
    one per letter pdfminer draws from it."""
    total = 0
    pending = [seq]
    while pending:
        items = pending.pop()
        for item in items if isinstance(items, (list, tuple)) else (items,):
            if isinstance(item, bytes):
                total += len(item)
            elif isinstance(item, (list, tuple)):
                pending.append(item)
    return total


class _PlaceholderFont(PDFFont):
    """A font nothing reads: the interpreter only checks that one is set."""

    def __init__(self) -> None:  # reads no descriptor, so logs no warning
        pass


_PLACEHOLDER_FONT = _PlaceholderFont()


class _FontChargingManager(PDFResourceManager):
    """Charges each font pdfminer would build, and hands out one placeholder
    font: the count never draws a letter, so it needs none.

    pdfminer keeps a font it reaches by reference for the whole read and
    builds it once, so such a font is charged once, to the page that first
    lists it and to the fonts held for the whole document. A font written
    straight into a resources dictionary is built again each time a page or
    form lists it, so it is charged each time."""

    budget: _Budget

    def __init__(self, max_held: int, refuse: Callable[[], Exception]) -> None:
        super().__init__()
        self._max_held = max_held
        self._refuse = refuse
        self._built: set[object] = set()
        self._held = 0

    def get_font(self, objid: object, spec: Any) -> PDFFont:
        if objid and objid in self._built:
            return _PLACEHOLDER_FONT
        before = self.budget.layout
        charge_font(spec, self.budget.charge)
        if objid:
            self._built.add(objid)
            self._held += self.budget.layout - before
            if self._held > self._max_held:
                raise self._refuse()
        return _PLACEHOLDER_FONT


Charge = Callable[[int], None]


def charge_font(spec: Mapping[str, Any], charge: Charge) -> None:
    """Charge what pdfminer's ``PDFResourceManager.get_font`` would build for
    ``spec``, following its choice of font class. Each entry is charged as
    the parser that makes it reaches it, so a font past the limit stops
    there."""
    subtype = literal_name(spec["Subtype"]) if "Subtype" in spec else "Type1"
    if subtype == "Type0":
        subspec = dict_value(list_value(spec["DescendantFonts"])[0]).copy()
        for key in ("Encoding", "ToUnicode"):
            if key in spec:
                subspec[key] = resolve1(spec[key])
        charge_font(subspec, charge)
        return
    charge(FONT_COST)
    if subtype in ("CIDFontType0", "CIDFontType2"):
        _charge_cid_font(spec, charge)
    elif subtype == "Type3":
        _charge_width_list(list_value(spec.get("Widths", [])), charge)
        _charge_simple_font(spec, charge)
    else:  # Type1, MMType1, TrueType, and what pdfminer reads as Type 1
        _charge_type1_font(spec, charge)


def _charge_type1_font(spec: Mapping[str, Any], charge: Charge) -> None:
    """``PDFType1Font.__init__``: the widths of a font that is not one of the
    standard fourteen, and the encoding read from an embedded Type 1 font
    file when the font names none."""
    try:
        basefont = literal_name(spec["BaseFont"])
    except KeyError:
        basefont = "unknown"
    try:
        FontMetricsDB.get_metrics(basefont)
        descriptor: Mapping[str, Any] = {}  # a standard font's has no file
    except KeyError:
        descriptor = dict_value(spec.get("FontDescriptor", {}))
        _charge_width_list(list_value(spec.get("Widths", [])), charge)
    _charge_simple_font(spec, charge)
    if "Encoding" not in spec and "FontFile" in descriptor:
        fontfile = stream_value(descriptor.get("FontFile"))
        data = fontfile.get_data()[: int_value(fontfile["Length1"])]
        charge(len(data))
        _ChargingType1Parser(BytesIO(data), charge).get_encoding()


def _charge_simple_font(spec: Mapping[str, Any], charge: Charge) -> None:
    """``PDFSimpleFont.__init__``: the encoding's differences and the
    ToUnicode map."""
    encoding = resolve1(spec["Encoding"]) if "Encoding" in spec else None
    if isinstance(encoding, dict):
        charge(FONT_CODE_COST * len(list_value(encoding.get("Differences", []))))
    if "ToUnicode" in spec:
        _charge_cmap(stream_value(spec["ToUnicode"]), charge)


def _charge_cid_font(spec: Mapping[str, Any], charge: Charge) -> None:
    """``PDFCIDFont.__init__``: the embedded TrueType font's table list, each
    entry and each byte read, the
    ToUnicode map or the TrueType cmap where pdfminer reads it instead, and
    the widths for the font's writing direction. The predefined CMaps it
    may load come with pdfminer and are not charged."""
    info = dict_value(spec.get("CIDSystemInfo", {}))
    registry = resolve1(info.get("Registry", b"unknown")).decode("latin1")
    ordering = resolve1(info.get("Ordering", b"unknown")).decode("latin1")
    cidcoding = f"{registry.strip()}-{ordering.strip()}"
    descriptor = dict_value(spec.get("FontDescriptor", {}))
    truetype = None
    if "FontFile2" in descriptor:
        data = stream_value(descriptor.get("FontFile2")).get_data()
        truetype = TrueTypeFont("", _ChargingReader(data, charge))
        charge(len(truetype.tables) * FONT_CODE_COST)
    if "ToUnicode" in spec:
        if isinstance(spec["ToUnicode"], PDFStream):
            _charge_cmap(spec["ToUnicode"], charge)
    elif cidcoding in ("Adobe-Identity", "Adobe-UCS") and truetype:
        with suppress(TrueTypeFont.CMapNotFound):
            _charge_truetype_cmap(truetype, charge)
    try:
        cmap = CMapDB.get_cmap(PDFCIDFont._get_cmap_name(spec, settings.STRICT))
        vertical = cmap.is_vertical()
    except CMapDB.CMapNotFound:
        vertical = False
    if vertical:
        _charge_vertical_widths(list_value(spec.get("W2", [])), charge)
    else:
        _charge_widths(list_value(spec.get("W", [])), charge)


def _charge_value(value: object, charge: Charge) -> int:
    """What one width costs pdfminer: ``PDFFont.__init__`` resolves every
    reference in each width afresh (``resolve_all``), so a width that is a
    nested array costs each item it reaches. Walking it is charged as it
    goes, since nested references can reach far more items than the file
    holds. A width that reaches a dictionary is refused: no font's widths
    hold one, and ``resolve_all`` would expand it in place, inside the
    document, for the rest of the read."""
    cost = FONT_CODE_COST
    pending = [value]
    while pending:
        item = resolve1(pending.pop())
        if isinstance(item, dict):
            raise ValueError("a font width holds a dictionary")
        if isinstance(item, list):
            charge(len(item) * _OPERAND_COST)
            cost += len(item) * _OPERAND_COST
            pending.extend(item)
    return cost


def _charge_width_list(widths: Sequence[object], charge: Charge) -> None:
    """A simple font's ``Widths`` array, one entry per item."""
    for width in widths:
        charge(_charge_value(width, charge))


def _charge_widths(seq: Sequence[object], charge: Charge) -> None:
    """The widths pdfminer's ``get_widths`` sets for ``seq``, a range
    charged without walking it."""
    pending: list[object] = []
    for item in seq:
        item = resolve1(item)
        if isinstance(item, list):
            if pending:
                for width in item:
                    charge(_charge_value(width, charge))
                pending = []
        elif isinstance(item, (int, float)):
            pending.append(item)
            if len(pending) == 3:
                first, last, width = pending
                if isinstance(first, int) and isinstance(last, int):
                    codes = len(range(first, last + 1))
                    if codes:
                        charge(codes * _charge_value(width, charge))
                pending = []


def _charge_vertical_widths(seq: Sequence[object], charge: Charge) -> None:
    """The widths pdfminer's ``get_widths2`` sets for ``seq``, a range
    charged without walking it. Like it, a range that is not whole numbers
    raises."""
    pending: list[Any] = []
    for item in seq:
        if isinstance(item, list):
            if pending:
                for width, _vx, _vy in choplist(3, item):
                    charge(_charge_value(width, charge))
                pending = []
        elif isinstance(item, (int, float)):
            pending.append(item)
            if len(pending) == 5:
                codes = len(range(pending[0], pending[1] + 1))
                if codes:
                    charge(codes * _charge_value(pending[2], charge))
                pending = []


class _ChargingUnicodeMap(FileUnicodeMap):
    """A ToUnicode map that charges each entry pdfminer would add, with the
    text it maps to, and keeps none."""

    def __init__(self, charge: Charge) -> None:
        super().__init__()
        self._charge = charge

    def add_cid2unichr(self, cid: int, code: Any) -> None:
        text = len(code) * 2 if isinstance(code, bytes) else 0  # up to 4 per letter
        self._charge(FONT_CODE_COST + text)


class _ChargingCMapParser(CMapParser):
    """pdfminer's ToUnicode parser, charging each object it holds."""

    def __init__(self, cmap: FileUnicodeMap, data: bytes, charge: Charge) -> None:
        self._charge = charge
        super().__init__(cmap, BytesIO(data))

    def push(self, *objs: Any) -> None:
        self._charge(len(objs) * _OPERAND_COST)
        super().push(*objs)

    def start_type(self, pos: int, type: str) -> None:
        self._charge(_OPERAND_COST)
        super().start_type(pos, type)


def _charge_cmap(stream: PDFStream, charge: Charge) -> None:
    """Each byte of the map, as the parser reads each, then what it holds."""
    data = stream.get_data()
    charge(len(data))
    _ChargingCMapParser(_ChargingUnicodeMap(charge), data, charge).run()


class _ChargingType1Parser(Type1FontHeaderParser):
    """pdfminer's Type 1 encoding reader, charging each object it holds; each
    code it maps is two such objects."""

    def __init__(self, data: BytesIO, charge: Charge) -> None:
        self._charge = charge
        super().__init__(data)

    def push(self, *objs: Any) -> None:
        self._charge(len(objs) * _OPERAND_COST)
        super().push(*objs)

    def start_type(self, pos: int, type: str) -> None:
        self._charge(_OPERAND_COST)
        super().start_type(pos, type)


class _ChargingReader(BytesIO):
    """A TrueType font's bytes, charging each byte read: a cmap can send its
    reader over the same table again and again."""

    def __init__(self, data: bytes, charge: Charge) -> None:
        super().__init__(data)
        self._charge = charge

    def read(self, size: int | None = -1, /) -> bytes:
        data = super().read(size)
        self._charge(len(data))
        return data


class _ChargingCodes(dict[int, int]):
    """A TrueType cmap's codes as pdfminer's parsers set them, kept by none.
    A code is charged in full the first time it is set; a font's several
    subtables set the same codes again, and each repeat is charged only the
    time it takes."""

    def __init__(self, charge: Charge) -> None:
        super().__init__()
        self._charge = charge
        self._seen: set[int] = set()

    def __setitem__(self, key: int, value: int) -> None:
        if key in self._seen:
            self._charge(_REPEAT_COST)
        else:
            self._seen.add(key)
            self._charge(FONT_CODE_COST)

    def update(self, *args: Any, **kwargs: Any) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[key] = value


def _charge_truetype_cmap(font: TrueTypeFont, charge: Charge) -> None:
    """pdfminer's ``TrueTypeFont.create_unicode_map``, with a charging map in
    place of the one it fills. Each new code is charged for both the map and
    the Unicode map pdfminer builds from it."""
    if b"cmap" not in font.tables:
        raise TrueTypeFont.CMapNotFound
    (base_offset, _length) = font.tables[b"cmap"]
    fp = font.fp
    fp.seek(base_offset)
    (_version, nsubtables) = struct.unpack(">HH", fp.read(4))
    subtables = [struct.unpack(">HHL", fp.read(8)) for _i in range(nsubtables)]
    codes = _ChargingCodes(charge)
    parsers = {
        0: font.parse_cmap_format_0,
        2: font.parse_cmap_format_2,
        4: font.parse_cmap_format_4,
        6: font.parse_cmap_format_6,
        10: font.parse_cmap_format_10,
        12: font.parse_cmap_format_12,
    }
    for platform_id, encoding_id, st_offset in subtables:
        if not (platform_id == 0 or (platform_id == 3 and encoding_id in [1, 10])):
            continue
        fp.seek(base_offset + st_offset)
        (fmttype,) = struct.unpack(">H", fp.read(2))
        if fmttype not in parsers:
            raise AssertionError(str(("Unhandled", fmttype)))
        parsers[fmttype](fp, codes)


class _ChargingParser(PDFContentParser):
    """pdfminer's content parser, charging each object it holds."""

    def __init__(self, streams: Sequence[object], budget: _Budget) -> None:
        self.budget = budget
        super().__init__(streams)

    def push(self, *objs: Any) -> None:
        cost = len(objs) * _OPERAND_COST
        for _pos, obj in objs:
            if isinstance(obj, PDFStream):  # an inline image, with its data
                cost += len(obj.rawdata or b"")
        self.budget.charge(cost)
        super().push(*objs)

    def start_type(self, pos: int, type: str) -> None:
        self.budget.charge(_OPERAND_COST)  # each open array or dictionary
        super().start_type(pos, type)

    def fillfp(self) -> bool:
        opened = super().fillfp()
        if opened:  # each byte read, so a stream read again costs again
            self.budget.charge(len(cast(BytesIO, self.fp).getbuffer()))
        return opened


class _Interpreter(PDFPageInterpreter):
    budget: _Budget

    def dup(self) -> _Interpreter:
        interp = _Interpreter(self.rsrcmgr, self.device)
        interp.budget = self.budget
        return interp

    def render_contents(self, *args: Any, **kwargs: Any) -> None:
        budget = self.budget
        budget.depth += 1  # the page is 1, each form it draws one more
        if budget.depth > _MAX_FORM_DEPTH + 1:
            raise budget.refuse_depth()
        try:
            super().render_contents(*args, **kwargs)
        finally:
            budget.depth -= 1

    def do_q(self) -> None:
        self.budget.charge(_SAVED_STATE_COST)
        super().do_q()

    def execute(self, streams: Sequence[object]) -> None:
        # pdfminer's PDFPageInterpreter.execute, with its logging left out and
        # _ChargingParser in place of PDFContentParser.
        valid_streams: list[PDFStream] = []
        self.stream_ids.clear()
        for obj in streams:
            stream = stream_value(obj)
            if stream.objid is None:
                continue
            if stream.objid in self.parent_stream_ids:
                continue
            valid_streams.append(stream)
            self.stream_ids.add(stream.objid)
        try:
            parser = _ChargingParser(valid_streams, self.budget)
        except PSEOF:
            return
        while True:
            try:
                (_, obj) = parser.nextobject()
            except PSEOF:
                break
            if isinstance(obj, PSKeyword):
                name = keyword_name(obj)
                method = "do_{}".format(
                    name.replace("*", "_a").replace('"', "_w").replace("'", "_q")
                )
                if hasattr(self, method):
                    func = getattr(self, method)
                    nargs = func.__code__.co_argcount - 1
                    if nargs:
                        args = self.pop(nargs)
                        if len(args) == nargs:
                            func(*args)
                    else:
                        func()
                elif settings.STRICT:
                    raise PDFInterpreterError(f"Unknown operator: {name!r}")
            else:
                self.push(obj)


class CountingInterpreter:
    """Counts each page pdfminer would read, refusing through the callables
    it is given once a page passes its limits."""

    def __init__(
        self,
        max_glyphs: int,
        max_layout: Callable[[], int],
        *,
        refuse_text: Callable[[], Exception],
        refuse_layout: Callable[[], Exception],
        refuse_depth: Callable[[], Exception],
        max_held_fonts: int,
    ) -> None:
        self._limits = (
            max_glyphs,
            max_layout,
            refuse_text,
            refuse_layout,
            refuse_depth,
        )
        self._manager = _FontChargingManager(max_held_fonts, refuse_layout)

    def count(self, page: PDFPage) -> tuple[int, int]:
        """The page's bytes of text and estimated layout bytes."""
        budget = _Budget(*self._limits)
        self._manager.budget = budget
        interpreter = _Interpreter(
            self._manager, _CountingDevice(self._manager, budget)
        )
        interpreter.budget = budget
        interpreter.process_page(page)
        return budget.glyphs, budget.layout
