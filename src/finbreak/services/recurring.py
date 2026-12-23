"""Recurring-money detection (FIBR-0142).

A pure ``detect_recurring`` groups transactions by ``(direction, merchant_key)``,
qualifies each group under the Balanced rule (≥3 members; every magnitude within
±10% of the integer ``median_low``; ≥2 non-zero day-gaps all in one cadence
band), and returns the *active* recurring items sorted biggest-first. It takes no
clock (``today`` is a parameter) and does no I/O. ``RecurringService`` persists
confirm/dismiss decisions and partitions the output. No network.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from statistics import median_low
from typing import assert_never

from sqlcipher3 import dbapi2

from finbreak.models import Cadence, Direction, RecurringItem, RecurringSummary
from finbreak.repositories.recurring import RecurringRepository, _RecurRow
from finbreak.services.currency import accounts_in
from finbreak.services.transactions import read_minor_unit_exponent, to_display_decimal
from finbreak.services.transfer_detection import TransferDetectionService
from finbreak.text import merchant_name, normalise_text
from finbreak.vault import Vault

# Stored recurring_decisions statuses (INV-8). The repository takes/returns these
# as plain strings; the service is their one producer.
_CONFIRMED = "confirmed"
_DISMISSED = "dismissed"

_MIN_OCCURRENCES = 3
# ±10% band as an integer cross-multiply: 100·maxdev ≤ 10·med (no float).
_TOL_NUM = 10
_TOL_DEN = 100
# A group is surfaced only while a charge landed within GRACE × its nominal
# interval of ``today`` (one missed period tolerated).
_ACTIVE_GRACE = 2

_NOMINAL: dict[Cadence, int] = {
    Cadence.WEEKLY: 7,
    Cadence.FORTNIGHTLY: 14,
    Cadence.MONTHLY: 30,
    Cadence.YEARLY: 365,
}
# Non-overlapping accept bands (inclusive day-gap ranges); a gap outside every
# band is a dead zone that disqualifies the group.
_BANDS: tuple[tuple[int, int, Cadence], ...] = (
    (5, 10, Cadence.WEEKLY),
    (11, 18, Cadence.FORTNIGHTLY),
    (25, 35, Cadence.MONTHLY),
    (330, 400, Cadence.YEARLY),
)
# Periods-per-year numerator for the D8 monthly-equivalent (all over 12). Kept as
# an INTEGER so the division is deferred to one expression ``amount × N / 12``
# (spec D8): pre-dividing e.g. 26/12 rounds the *factor* at the 28-sig-fig context
# and pushes exact half-way values off ROUND_HALF_EVEN for fortnightly — a
# one-minor-unit error on ~2.9% of fortnightly amounts (review-fix FIBR-0142).
_MONTHLY_NUM: dict[Cadence, int] = {
    Cadence.WEEKLY: 52,
    Cadence.FORTNIGHTLY: 26,
    Cadence.MONTHLY: 12,
    Cadence.YEARLY: 1,
}


def nominal_interval_days(cadence: Cadence) -> int:
    """The nominal cadence length in days (D6 Nominal column); activeness grace."""
    return _NOMINAL[cadence]


def _add_months(d: date, months: int, day: int | None = None) -> date:
    """``d`` plus ``months`` calendar months, clamping the day to the target
    month's length (Jan 31 + 1 → Feb 28/29). ``day`` overrides ``d.day`` as the
    day to aim for — see :func:`intended_day`. ``None`` or ``0`` means ``d``'s own
    day: ``ForecastInput.day_of_month`` stores "no override" as ``0``."""
    total = d.month - 1 + months
    year = d.year + total // 12
    month = total % 12 + 1
    day = min(day or d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def intended_day(dates: list[date]) -> int:
    """The day of the month a month-cadence item is really aimed at.

    ``last_seen.day`` is right unless ``last_seen`` was itself clamped: a debit
    order for the 31st lands on Feb 28 or Apr 30, and stepping from that date
    projects the 28th or 30th for ever (full audit 2026-09-27, row 12). So when
    the last date is its month's last day, the item aims at the latest day any
    member landed on; otherwise at ``last_seen``'s own day.
    """
    last = dates[-1]
    if last.day == calendar.monthrange(last.year, last.month)[1]:
        return max(d.day for d in dates)
    return last.day


def _add_cadence_n(
    anchor: date, cadence: Cadence, n: int, day: int | None = None
) -> date:
    """The ``n``-th occurrence after ``anchor`` — computed from the anchor, never by
    chaining single steps.

    The distinction is load-bearing for the month cadences. ``_add_months`` clamps
    the day to the target month's length, so chaining turns a Jan-31 item into
    Feb-28 and then keeps *28* as the input for March: the anchor day is lost after
    the first short month and never returns. That made a month-end debit order land
    on the 28th for the rest of the projection in a common year and the 29th in a
    leap one — the same standing order on a different day depending on February.
    Anchoring instead gives 31 → 28/29 → 31 → 30, which is what the bank does.

    ``day`` is the day of the month to aim for on the month cadences, where the
    anchor itself was clamped (:func:`intended_day`); ignored for week/fortnight.
    ``None`` or ``0`` means the anchor's own day, as in :func:`_add_months`.

    Strictly increasing in ``n`` for every cadence, so callers can loop on it.

    Shared with ``services/forecast.py``, which imports it despite the
    underscore: the two services must step dates identically.
    """
    if cadence is Cadence.WEEKLY:
        return anchor + timedelta(days=7 * n)
    if cadence is Cadence.FORTNIGHTLY:
        return anchor + timedelta(days=14 * n)
    if cadence is Cadence.MONTHLY:
        return _add_months(anchor, n, day)
    if cadence is Cadence.YEARLY:
        return _add_months(anchor, 12 * n, day)
    assert_never(cadence)  # a new Cadence member fails mypy here


def _classify(gaps: list[int]) -> Cadence | None:
    """The single cadence every gap shares, or ``None`` — needs ≥2 gaps, each in a
    band, all the **same** band (FIBR-0142 INV-6c)."""
    if len(gaps) < 2:
        return None
    band: Cadence | None = None
    for gap in gaps:
        matched: Cadence | None = None
        for low, high, cadence in _BANDS:
            if low <= gap <= high:
                matched = cadence
                break
        if matched is None:
            return None
        if band is None:
            band = matched
        elif matched is not band:
            return None
    return band


def _monthly_equivalent(amount: Decimal, cadence: Cadence, exponent: int) -> Decimal:
    """``amount`` normalised to per-month by cadence (D8: ``amount × N / 12``, the
    division kept in-line so ``amount × N`` stays exact), quantized to the minor
    unit with ``ROUND_HALF_EVEN`` (the one pinned money-rounding op)."""
    unit = Decimal(1).scaleb(-exponent)
    monthly = amount * _MONTHLY_NUM[cadence] / Decimal(12)
    return monthly.quantize(unit, rounding=ROUND_HALF_EVEN)


def detect_recurring(
    rows: list[_RecurRow],
    today: date,
    exponent: int,
    excluded_ids: frozenset[int],
    *,
    currency: str,
) -> list[RecurringItem]:
    """All active, qualifying recurring groups (both directions), sorted (D10).

    Decision-agnostic: returns every group that passes the Balanced rule and the
    activeness filter; applying user confirm/dismiss decisions is the service's
    job. ``excluded_ids`` (confirmed-transfer ids) and zero-amount rows are dropped
    before grouping.

    **Known limit — two charges from one merchant on the SAME day collapse into one
    item (FIBR-0216, documented not fixed).** The group key is
    ``(direction, merchant_key)`` with no date component, and the amount is a
    ``median_low`` of the members, so two R199 charges from one merchant on one day
    project as a single R199/month rather than the true R398. It also inflates the
    "Seen" count, which can push a group's occurrence count past the
    new-recurring alert threshold and so silently suppress that alert.

    Not fixed here because the alternatives all cost more than the case is worth
    today: de-duplicating same-day members would break a genuinely twice-billed
    subscription, and summing them would break a merchant who legitimately bills
    twice on one day for different things. It needs a real decision about which is
    the common case, on evidence rather than by construction, so it is recorded
    where the grouping happens instead of guessed at.
    """
    groups: dict[tuple[Direction, str], list[_RecurRow]] = defaultdict(list)
    # One bank text repeats across many rows, and folding it is most of this
    # function's cost. Kept for this call only: a longer-lived cache would hold
    # decrypted descriptions after a lock.
    keys: dict[str, str] = {}
    for row in rows:
        if row.id in excluded_ids or row.amount_minor == 0:
            continue
        direction = Direction.OUT if row.amount_minor < 0 else Direction.IN
        key = keys.get(row.description)
        if key is None:
            key = normalise_text(merchant_name(row.description))
            keys[row.description] = key
        groups[(direction, key)].append(row)

    items: list[RecurringItem] = []
    for (direction, key), members in groups.items():
        if len(members) < _MIN_OCCURRENCES:
            continue
        magnitudes = [abs(m.amount_minor) for m in members]
        med = median_low(magnitudes)
        if _TOL_DEN * max(abs(mag - med) for mag in magnitudes) > _TOL_NUM * med:
            continue
        # By the parsed date, not the text: a basic-format "20260105" is the same
        # day as "2026-01-05" and sorts elsewhere (FIBR-0142 D3).
        dated = sorted(
            ((date.fromisoformat(m.occurred_on), m) for m in members),
            key=lambda pair: (pair[0], pair[1].id),
        )
        dates = [when for when, _ in dated]
        ordered = [member for _, member in dated]
        gaps = [
            gap
            for earlier, later in zip(dates, dates[1:], strict=False)
            if (gap := (later - earlier).days) != 0
        ]
        cadence = _classify(gaps)
        if cadence is None:
            continue
        last_seen = dates[-1]
        if (today - last_seen).days > _ACTIVE_GRACE * nominal_interval_days(cadence):
            continue
        amount = to_display_decimal(med, exponent)
        day_of_month = intended_day(dates)
        items.append(
            RecurringItem(
                merchant=merchant_name(ordered[0].description),
                merchant_key=key,
                direction=direction,
                cadence=cadence,
                amount=amount,
                monthly_equivalent=_monthly_equivalent(amount, cadence, exponent),
                occurrences=len(members),
                first_seen=dates[0],
                last_seen=last_seen,
                next_expected=_add_cadence_n(last_seen, cadence, 1, day_of_month),
                txn_ids=tuple(m.id for m in ordered),
                day_of_month=day_of_month,
                currency=currency,
            )
        )
    items.sort(
        key=lambda it: (-it.monthly_equivalent, it.merchant_key, it.direction.value)
    )
    return items


class RecurringService:
    """The suggest-then-confirm recurring engine (FIBR-0142).

    Wraps the pure ``detect_recurring`` with the vault's minor-unit exponent and the
    confirmed-transfer exclusion set (INV-3), then partitions its already-sorted
    (D10) output by the stored ``recurring_decisions``: **suggested** = detected &
    undecided, **confirmed** = detected & confirmed, **dismissed** = hidden from both
    (INV-8/D9). Decisions key on ``(direction, merchant_key)``, so a confirm/dismiss
    outlives the specific transactions that formed the group (INV-9). Never touches a
    ``transactions`` row.
    """

    def __init__(self, vault: Vault) -> None:
        self._vault = vault

    @property
    def _conn(self) -> dbapi2.Connection:
        return self._vault.connection

    def _recurring(self) -> RecurringRepository:
        return RecurringRepository(self._conn)

    # -- reads (each partitions ONE detection pass) ---------------------------
    def snapshot(
        self, today: date, currency: str
    ) -> tuple[list[RecurringItem], list[RecurringItem], RecurringSummary]:
        """One detection pass over ``currency``'s accounts → ``(suggested,
        confirmed, summary)`` (D9 perf) — the widget's refresh path.
        ``candidates``/``confirmed``/``summary`` are thin single-value wrappers
        over this. One currency per pass, so no item or total mixes two
        (FIBR-0087 INV-8)."""
        repo = self._recurring()
        exponent = read_minor_unit_exponent(self._conn)
        excluded = frozenset(
            TransferDetectionService(self._vault).confirmed_transfer_txn_ids()
        )
        rows = repo.recurring_rows(accounts_in(self._conn, currency))
        detected = detect_recurring(rows, today, exponent, excluded, currency=currency)
        decisions = repo.decisions()
        suggested: list[RecurringItem] = []
        confirmed: list[RecurringItem] = []
        for item in detected:  # detector order preserved within each partition
            status = decisions.get((item.direction.value, item.merchant_key))
            if status is None:
                suggested.append(item)
            elif status == _CONFIRMED:
                confirmed.append(item)
            # _DISMISSED → shown in neither list
        return suggested, confirmed, self._summarise(confirmed, exponent)

    def candidates(self, today: date, currency: str) -> list[RecurringItem]:
        """The Suggested list — detected but undecided."""
        return self.snapshot(today, currency)[0]

    def confirmed(self, today: date, currency: str) -> list[RecurringItem]:
        """The Confirmed list — a confirmed decision that still detects today."""
        return self.snapshot(today, currency)[1]

    def summary(self, today: date, currency: str) -> RecurringSummary:
        """The per-month totals over ``confirmed`` (for the FIBR-0143 card)."""
        return self.snapshot(today, currency)[2]

    # -- decisions (each write is one repository commit) ----------------------
    def confirm(self, direction: Direction, merchant_key: str) -> None:
        self._recurring().set_decision(direction.value, merchant_key, _CONFIRMED)

    def dismiss(self, direction: Direction, merchant_key: str) -> None:
        self._recurring().set_decision(direction.value, merchant_key, _DISMISSED)

    def reset(self, direction: Direction, merchant_key: str) -> None:
        self._recurring().clear_decision(direction.value, merchant_key)

    # -- helpers --------------------------------------------------------------
    def _summarise(
        self, confirmed: list[RecurringItem], exponent: int
    ) -> RecurringSummary:
        """Sum the confirmed items' already-quantized ``monthly_equivalent``s by
        direction (INV-1: the rows a user sees add up to the shown total); ``net =
        in − out``. The empty sum is a zero at the currency's scale."""
        zero = Decimal(0).scaleb(-exponent)
        monthly_in = sum(
            (it.monthly_equivalent for it in confirmed if it.direction is Direction.IN),
            zero,
        )
        monthly_out = sum(
            (
                it.monthly_equivalent
                for it in confirmed
                if it.direction is Direction.OUT
            ),
            zero,
        )
        return RecurringSummary(monthly_in, monthly_out, monthly_in - monthly_out)
