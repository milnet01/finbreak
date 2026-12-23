"""Every ``tr()`` / ``translate()`` argument lupdate reads is a string literal.

``docs/standards/coding.md`` § Translatable UI strings says so, and until
FIBR-0310 R3 nothing checked it. Four user-facing strings shipped as
module constants passed to ``self.tr(...)``, four more went through a
constant *context*, and eight more through a one-argument ``_tr`` wrapper --
every one of them extracting to nothing, so the strings were permanently
untranslatable while looking translated at the call site.

The three failing shapes are MEASURED rather than assumed. ``pyside6-lupdate``
over a probe file holding all four (2026-08-25) extracted the two literal ones
and neither of the others::

    self.tr("literal")                          -> extracted
    self.tr(MODULE_CONSTANT)                    -> DROPPED
    QCoreApplication.translate("Ctx", "text")   -> extracted
    QCoreApplication.translate(CTX, "text")     -> DROPPED
    helper("text")  # wrapper calling translate -> DROPPED

and a literal call inside an f-string is dropped too (measured 2026-11-04,
FIBR-0311), whatever the quotes::

    f"<h2>{self.tr('text')}</h2>"               -> DROPPED

and so is any argument passed by keyword, literal or not (measured
2026-11-15, FIBR-0348), so a call short of positional arguments fails::

    self.tr(text="text")                        -> DROPPED
    QCoreApplication.translate("Ctx", sourceText="text") -> DROPPED

An AST walk rather than a ``pyside6-lupdate`` run: the rule is about the shape
of the call, the walk needs no tool on PATH, and it names the offending line
instead of reporting an absence from a catalog.

A wrapper FUNCTION is still allowed, and is how a long shared string keeps one
copy -- what matters is that the literal sits inside the ``translate()`` call in
its body, where lupdate reads it (``ui/unlock.py``'s ``_pairing_broken``).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.features

_SRC = Path(__file__).resolve().parents[3] / "src" / "finbreak"

# Which positional arguments lupdate reads, per call shape: `tr(text)` and
# `translate(context, text)`.
_LITERAL_ARGS: dict[str, tuple[int, ...]] = {"tr": (0,), "translate": (0, 1)}

# The one call allowed a non-literal text: ``user_text`` translates a refusal's
# template, which FIBR-0425 INV-2 holds to a marked literal where it is raised.
_NAMED_EXCEPTION = ("user_text.py", "message.template")


def _is_literal_str(node: ast.expr) -> bool:
    """A plain string literal, or the implicit concatenation of several -- which
    the parser has already folded into one ``Constant`` by this point. An
    f-string is a ``JoinedStr`` and is NOT one."""
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _offences(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    in_fstring = {
        id(inner)
        for joined in ast.walk(tree)
        if isinstance(joined, ast.JoinedStr)
        for inner in ast.walk(joined)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        name = node.func.attr
        wanted = _LITERAL_ARGS.get(name)
        if wanted is None:
            continue
        if id(node) in in_fstring:
            found.append(f"{path.name}:{node.lineno}: {name}() inside an f-string")
            continue
        # lupdate reads POSITIONAL arguments only, so a call passing one by
        # keyword extracts nothing even with a literal (FIBR-0348).
        if len(node.args) <= max(wanted):
            found.append(
                f"{path.name}:{node.lineno}: {name}() has too few positional "
                f"arguments for lupdate ({len(node.args)} of {max(wanted) + 1})"
            )
            continue
        for index in wanted:
            if (path.name, ast.unparse(node.args[index])) == _NAMED_EXCEPTION:
                continue
            if not _is_literal_str(node.args[index]):
                found.append(
                    f"{path.name}:{node.lineno}: "
                    f"{name}() argument {index} is "
                    f"{type(node.args[index]).__name__}, not a string literal"
                )
    return found


def test_no_tr_call_takes_a_non_literal_argument() -> None:
    offences = [line for path in sorted(_SRC.rglob("*.py")) for line in _offences(path)]
    assert not offences, (
        "a tr() / translate() argument lupdate reads is not a string literal, so "
        "these strings extract to an EMPTY catalog entry and ship "
        "untranslatable -- while reading at the call site as though they were "
        "handled (coding.md § Translatable UI strings; FIBR-0310 R3).\n"
        "  expected: no offending call\n"
        "  actual:\n    " + "\n    ".join(offences)
    )


def test_the_walk_actually_sees_a_planted_offence(tmp_path: Path) -> None:
    """The leg above asserts an ABSENCE, which is what a walk that quietly
    matches nothing also reports. Plant each dropped shape and require it back."""
    planted = tmp_path / "planted.py"
    planted.write_text(
        "MSG = 'x'\n"
        "CTX = 'C'\n"
        "class W:\n"
        "    def a(self):\n"
        "        self.tr(MSG)\n"
        "    def b(self):\n"
        "        QCoreApplication.translate(CTX, 'literal')\n"
        "    def c(self):\n"
        "        self.tr(f'{MSG} interpolated')\n"
        "    def d(self):\n"
        "        return f'<h2>{self.tr(\"literal\")}</h2>'\n"
        "    def e(self):\n"
        "        QCoreApplication.translate('Ctx', sourceText=MSG)\n"
        "        QCoreApplication.translate(context=CTX, sourceText=MSG)\n"
        "        self.tr(text=MSG)\n"
        "        self.tr(text='a literal')\n"  # lupdate reads no keyword either
        "    def ok(self):\n"
        "        self.tr('a literal')\n"
        "        QCoreApplication.translate('Ctx', 'a literal')\n",
        encoding="utf-8",
    )
    lines = _offences(planted)
    flagged = sorted(int(line.split(":")[1]) for line in lines)
    assert flagged == [5, 7, 9, 11, 13, 14, 15, 16], (
        "the walk must catch each of the eight dropped shapes and neither of the "
        f"two good ones, or a green run above proves nothing.\n  actual: {lines}"
    )
