"""Shared text-matching normaliser (FIBR-0010 D2).

``normalise_text`` folds Unicode composition to NFC, collapses runs of whitespace
to single spaces, and casefolds — the one primitive both the import dedup
(``ImportService._normalise``) and the rule matcher
(``services.categorization.categorize``) compare against, so a rule
pattern matches a description the same way the importer dedups it. Extracted here
(coding.md § 1.3, reuse-before-rewrite) once the concept reached a second
call-site; a tiny pure function, no vault, trivially testable.
"""

from __future__ import annotations

import re
import string
import unicodedata

# Leading noise prefixes stripped from a bank description before the shop name
# (FIBR-0138 D3). Ordered **longest-first** so an overlapping future prefix stays
# deterministic; ``DEBIT ORDER`` matches as a two-word phrase. Matched as a whole
# word/phrase at the start (case-insensitive), repeated while any remains — so
# ``POS CARD WOOLWORTHS`` sheds both. A word merely *starting* with a prefix
# (``CARDIFF``) is left alone (the trailing ``\b`` word boundary).
_NOISE_PREFIXES = (
    "DEBIT ORDER",
    "PURCHASE",
    "PAYMENT",
    "CARD",
    "PMT",
    "POS",
    "EFT",
    "DR",
)
# One pattern, compiled once: building one regex per prefix per call was most of a
# dashboard refresh (FIBR-0027). An alternation tries its branches in the order
# written, so the order above decides which prefix wins.
_NOISE_PREFIX = re.compile(
    "(?:" + "|".join(map(re.escape, _NOISE_PREFIXES)) + r")\b\s*", re.IGNORECASE
)
_REF_DIGITS = re.compile(r"\d{3,}")
# Six or more digits joined by any run of grouping characters, so a card printed
# in groups ("4000 1234 5678 9010", "4000.1234.5678.9010", "4000 - 1234") is one
# number, not four short ones. Grouping characters: any whitespace (tab,
# no-break space), a dash of any width, a dot, a slash.
_DASHES = "-\u2010\u2011\u2012\u2013\u2014\u2015"
_DATE_JOIN = _DASHES + "./"
_GROUPING = rf"[\s{re.escape(_DATE_JOIN)}]"
_LONG_NUMBER = re.compile(rf"\d(?:{_GROUPING}*\d){{5,}}")
_LEADING_GROUPING = re.compile(rf"^{_GROUPING}*")
# An amount's decimal part, one or two digits after a dot. A number is cut after
# each one that a space or the end follows, so "100.00 200.00" is two amounts,
# while "12.34.56.78.90", grouped in pairs by dots, stays one number.
_AFTER_DECIMAL = re.compile(r"(?<=\.\d)(?=\s|$)|(?<=\.\d\d)(?=\s|$)")
_DECIMAL_PART = re.compile(r"\.\d{1,2}$")
# A date: day, month and year joined by one dash, dot or slash used twice, or a
# compact YYYYMMDD (FIBR-0146 INV-3, FIBR-0547). _date_spans decides which are
# spared.
_DATE = re.compile(
    r"(?<!\d)(?:(?P<y1>\d{4})(?P<s1>[-./])(?P<m1>\d{1,2})(?P=s1)(?P<d1>\d{1,2})"
    r"|(?P<a2>\d{1,2})(?P<s2>[-./])(?P<b2>\d{1,2})(?P=s2)(?P<y2>\d{4}|\d{2})"
    r"|(?P<y3>\d{4})(?P<m3>\d{2})(?P<d3>\d{2}))(?!\d)"
)
NUMBER_MASK = "•" * 4


def _plausible_date(match: re.Match[str]) -> bool:
    """Day 1-31, month 1-12, a four-digit year in 1900-2099 (a two-digit year
    reads as 20YY). Not a calendar check: "31/02/2024" is the very kind of bad
    date an import error has to name. A day-first or month-first date passes
    if either reading does."""
    if match["y1"]:
        year, readings = match["y1"], [(match["m1"], match["d1"])]
    elif match["y2"]:
        year = match["y2"]
        readings = [(match["b2"], match["a2"]), (match["a2"], match["b2"])]
    else:
        year, readings = match["y3"], [(match["m3"], match["d3"])]
    full_year = int(year) + (2000 if len(year) == 2 else 0)
    return 1900 <= full_year <= 2099 and any(
        1 <= int(month) <= 12 and 1 <= int(day) <= 31 for month, day in readings
    )


def _digit_beyond(text: str, index: int, step: int, compact: bool) -> bool:
    """Whether a digit is reached from ``index``, moving by ``step``, across
    only characters that would join it to a date: a dash, dot or slash, and for
    a compact date any grouping character, since its digits have no separator
    of their own to tell it from a group of a longer number."""
    while 0 <= index < len(text) and (
        text[index] in _DATE_JOIN or (compact and text[index].isspace())
    ):
        index += step
    return 0 <= index < len(text) and text[index].isdigit()


def _date_spans(text: str) -> list[tuple[int, int]]:
    """The spans of the dates to leave readable. Dates joined only by dashes,
    dots, slashes or spaces form one chain ("01/01/2024-31/01/2024"); a chain
    with a digit joined to either end is part of a longer number, not a date."""
    dates = [m for m in _DATE.finditer(text) if _plausible_date(m)]
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(dates):
        j = i
        while j + 1 < len(dates) and all(
            c in _DATE_JOIN or c.isspace()
            for c in text[dates[j].end() : dates[j + 1].start()]
        ):
            j += 1
        first, last = dates[i], dates[j]
        if not _digit_beyond(
            text, first.start() - 1, -1, bool(first["y3"])
        ) and not _digit_beyond(text, last.end(), 1, bool(last["y3"])):
            spans.append((first.start(), last.end()))
        i = j + 1
    return spans


def _mask_amount_or_number(piece: str) -> str:
    """Mask one piece of a long number, cut after any decimal part. A one- or
    two-digit decimal part after the only dot is an amount's, and is neither
    counted nor hidden ("1234.56" stays whole); a dot-grouped number such as
    "5555.6666.77" has an earlier dot and is masked whole."""
    number, decimal = piece, ""
    tail = _DECIMAL_PART.search(piece)
    if tail and "." not in piece[: tail.start()]:
        number, decimal = piece[: tail.start()], tail.group()
    digits = [c for c in number if c.isdigit()]
    if len(digits) < 6:
        return piece
    lead = _LEADING_GROUPING.match(number)
    prefix = lead.group() if lead else ""
    return f"{prefix}{NUMBER_MASK} {''.join(digits[-4:])}{decimal}"


def _mask_numbers(text: str) -> str:
    return _LONG_NUMBER.sub(
        lambda m: "".join(map(_mask_amount_or_number, _AFTER_DECIMAL.split(m.group()))),
        text,
    )


def mask_long_numbers(text: str) -> str:
    """Replace each number of six or more digits with a mask and its last four
    digits — the ``•••• 7890`` form the Accounts screen shows. For text that
    leaves the vault and may carry an account, card or ID number: a bank
    description in an exported report, a raw cell echoed in an import error
    (FIBR-0497). Left readable (FIBR-0547): a shorter number, such as most
    references; an amount's decimal part; and a date, so an import error names
    the date it could not read (FIBR-0146 INV-3). The date rule's cost: an
    eight-digit number that reads as YYYYMMDD, or six digits in pairs that read
    as a date ("12-05-24", a sort code's shape), are shown whole."""
    pieces: list[str] = []
    start = 0
    for date_start, date_end in _date_spans(text):
        pieces.append(_mask_numbers(text[start:date_start]))
        pieces.append(text[date_start:date_end])
        start = date_end
    pieces.append(_mask_numbers(text[start:]))
    return "".join(pieces)


def normalise_text(text: str) -> str:
    """Fold Unicode composition to NFC, whitespace to single spaces, then casefold.

    The NFC step matters because this is the **import dedup key** as well as the
    rule matcher: "Café" spelled with U+00E9 and the same word spelled "e" +
    U+0301 are visually identical and casefold to *different* strings, so a
    statement period imported once from a PDF (pdfplumber emits whatever the
    font encoding produced, frequently decomposed) and again from the bank's CSV
    (composed) would not recognise its own rows and would double-count them.

    Pure ASCII input is unaffected, which is the overwhelming majority of bank
    descriptions on this project's target market — so in practice this changes
    almost no existing vault's dedup outcome. It is a behaviour change all the
    same, and deliberately made in one place so the dedup key and the merchant
    grouping key cannot drift apart.
    """
    return unicodedata.normalize("NFC", " ".join(text.split())).casefold()


def fold_name(name: str) -> str:
    """Fold a user-entered NAME for a case-insensitive uniqueness check.

    Two names a user cannot tell apart on screen fold to one key. "Café" with a
    precomposed U+00E9 and "Café" spelled "e" + U+0301 are visually identical
    and casefold to DIFFERENT strings, so the key normalises to NFC first, as
    ``normalise_text`` does. A run of whitespace inside the name — a doubled
    space, a no-break space — reads as one space, so it folds to one too
    (FIBR-0389 B11; the user chose this on 2026-10-01). Only the KEY folds: the
    stored name keeps exactly what was typed.

    Here so the category and account checks cannot drift apart (FIBR-0328).
    """
    return " ".join(unicodedata.normalize("NFC", name).split()).casefold()


def merchant_name(description: str) -> str:
    """A best-guess shop name from a free-text bank ``description`` (FIBR-0138 D3).

    Pure and **total** — never raises for any ``str``. Fuzzy by design and refined
    per release (like the category library). A mis-grouped shop is cosmetic **in
    the drill-down**, which sums the real stored amounts (INV-1) — but it is *not*
    cosmetic in ``services.recurring``, where the same key is a **filter**: a
    merchant split across two groups can drop each below ``_MIN_OCCURRENCES`` and
    vanish from the recurring list, and so from the forecast that projects it.

    ``services.month_summary`` (FIBR-0231) is the **third** consumer and the
    **second** filter case, and the sharpest of the three: the key groups a
    month's spend rows into merchant families, and the cause clause names the
    family whose spend most exceeds its own baseline. Both directions bite — a
    merchant split across two keys halves its excess and can drop it under the
    60% gate, and two shops folding to one key manufacture an excess and can name
    the wrong payee. So a change here can gain, lose or change a user's cause
    *sentence* with no change to their data.

    Steps: strip; shed leading
    noise prefixes; drop digit-heavy reference tokens (a run of ≥ 3 digits, or a
    majority-digit token); strip edge punctuation; title-case, else fall back to the
    trimmed raw text (never a blank label — a stored description is non-empty).
    Callers group by ``merchant_key(desc)``, not by this display name.
    """
    stripped = description.strip()
    if not stripped:
        return ""
    working = stripped
    # A non-empty prefix always consumes ≥ 1 char, so each match makes progress.
    while match := _NOISE_PREFIX.match(working):
        working = working[match.end() :]
    tokens: list[str] = []
    for token in working.split():
        if _REF_DIGITS.search(token):  # a ref/card/date fragment
            continue
        # isalpha() first: it rules out digits without counting, and most words are.
        if not token.isalpha() and sum(map(str.isdigit, token)) * 2 > len(token):
            continue  # majority digits
        token = token.strip(string.punctuation)
        if token:
            tokens.append(token)
    cleaned = " ".join(tokens)
    return _title_case(cleaned) if cleaned else stripped


def merchant_key(description: str) -> str:
    """The key that groups a description's shop: ``merchant_name``, folded.

    Recurring detection, the month summary and the dashboard drill-down share it,
    so the three agree on what counts as one shop."""
    return normalise_text(merchant_name(description))


# A word for title-casing: letters/digits, with an apostrophe allowed INSIDE it.
# ``str.title()`` treats the apostrophe as a word break ("Mcdonald'S").
_TITLE_WORD = re.compile(r"\w+(?:['\u2019]\w+)*")


def _title_case(text: str) -> str:
    """``str.title()`` without capitalising the letter after an apostrophe."""
    return _TITLE_WORD.sub(lambda m: m.group().capitalize(), text)
