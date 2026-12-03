"""Counting what pdfminer would build for a page, by running pdfminer.

The PDF importer refuses a file whose pages would make pdfminer build too
many objects (FIBR-0494, FIBR-0545). The count runs pdfminer's own
interpreter with a device that builds nothing, so it reads every operator,
operand, name, resource and form exactly as the table reader will. Only
``execute`` is copied, so the parser it makes can charge each token it holds:
pdfminer keeps every operand, and every item of an open array, until an
operator takes it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from io import BytesIO
from typing import Any, cast

from pdfminer import settings
from pdfminer.pdfdevice import PDFDevice
from pdfminer.pdffont import PDFFont
from pdfminer.pdfinterp import (
    PDFContentParser,
    PDFInterpreterError,
    PDFPageInterpreter,
    PDFResourceManager,
)
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import PDFStream, stream_value
from pdfminer.psparser import PSEOF, PSKeyword, keyword_name

# The pdfminer code the count relies on: ``execute``, copied below, and what
# the charges hook into. A test fails when an upgrade changes any of it, so
# the copy and the hooks are read against it again.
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
)
PDFMINER_RELIED_ON_SHA256 = (
    "7236929fbfb0048f12f32d7bccecc91d834a79f975129fd679a7c87d449725ab"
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


class _NoFontsManager(PDFResourceManager):
    """Hands out one placeholder font: the count never draws a letter, so it
    reads no font."""

    def get_font(self, objid: object, spec: Any) -> PDFFont:
        return _PLACEHOLDER_FONT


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
    ) -> None:
        self._limits = (
            max_glyphs,
            max_layout,
            refuse_text,
            refuse_layout,
            refuse_depth,
        )
        self._manager = _NoFontsManager()

    def count(self, page: PDFPage) -> tuple[int, int]:
        """The page's bytes of text and estimated layout bytes."""
        budget = _Budget(*self._limits)
        interpreter = _Interpreter(
            self._manager, _CountingDevice(self._manager, budget)
        )
        interpreter.budget = budget
        interpreter.process_page(page)
        return budget.glyphs, budget.layout
