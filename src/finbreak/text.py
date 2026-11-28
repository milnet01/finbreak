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
# One pattern, compiled once: an alternation tries its branches in the order
# written, so it picks the same prefix the longest-first loop did. Building one
# regex per prefix per call was most of a dashboard refresh (FIBR-0027).
_NOISE_PREFIX = re.compile(
    "(?:" + "|".join(map(re.escape, _NOISE_PREFIXES)) + r")\b\s*", re.IGNORECASE
)
_REF_DIGITS = re.compile(r"\d{3,}")
# Six or more digits, each pair joined by at most one space or dash, so a card
# printed in groups ("4000 1234 5678 9010") is one number, not four short ones.
_LONG_NUMBER = re.compile(r"\d(?:[ -]?\d){5,}")
_NUMBER_MASK = "•" * 4


def mask_long_numbers(text: str) -> str:
    """Replace each number of six or more digits with a mask and its last four
    digits — the ``•••• 7890`` form the Accounts screen shows. For text that
    leaves the vault and may carry an account, card or ID number: a bank
    description in an exported report, a raw cell echoed in an import error
    (FIBR-0497). A shorter number, such as most references, is left alone."""

    def _mask(match: re.Match[str]) -> str:
        digits = [c for c in match.group() if c.isdigit()]
        return f"{_NUMBER_MASK} {''.join(digits[-4:])}"

    return _LONG_NUMBER.sub(_mask, text)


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
    trimmed raw text (never a blank label — a stored description is non-empty). The
    grouping key callers compare is ``normalise_text(merchant_name(desc))``.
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
        if sum(ch.isdigit() for ch in token) * 2 > len(token):  # majority digits
            continue
        token = token.strip(string.punctuation)
        if token:
            tokens.append(token)
    cleaned = " ".join(tokens)
    return _title_case(cleaned) if cleaned else stripped


# A word for title-casing: letters/digits, with an apostrophe allowed INSIDE it.
# ``str.title()`` treats the apostrophe as a word break ("Mcdonald'S").
_TITLE_WORD = re.compile(r"\w+(?:['\u2019]\w+)*")


def _title_case(text: str) -> str:
    """``str.title()`` without capitalising the letter after an apostrophe."""
    return _TITLE_WORD.sub(lambda m: m.group().capitalize(), text)
