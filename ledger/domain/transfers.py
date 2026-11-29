"""Pair the two legs of a transfer between own accounts. Pure Python: no Django imports.

A pair is made only when it is unambiguous: an edge is accepted when it is the strictly
best edge for both of its legs. Everything that still has an edge afterwards is returned
as ambiguous, for a human to settle.
"""

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction

MAX_DAY_GAP = 5
_FLOOR = Decimal("0.500")
_PLACES = Decimal("0.001")


@dataclass(frozen=True, slots=True)
class Leg:
    """One transaction as the matcher sees it.

    `amount` is signed minor units in `currency`. `amount_reporting` is the same amount,
    signed, in the reporting currency; it is never missing because the service filters
    out unconverted rows first.
    """

    id: int
    account_id: int
    account_type: str
    booked_on: date
    amount: int
    currency: str
    amount_reporting: int


@dataclass(frozen=True, slots=True)
class Match:
    out_id: int
    in_id: int
    confidence: Decimal


@dataclass(frozen=True, slots=True)
class MatchResult:
    pairs: list[Match]
    ambiguous: set[int]


@dataclass(frozen=True, slots=True)
class _Edge:
    out: Leg
    inflow: Leg
    gap: Fraction  # relative gap in the reporting currency
    days: int

    @property
    def score(self) -> tuple[Fraction, int]:
        return (self.gap, self.days)


def confidence(day_gap: int, gap_ratio: Decimal) -> Decimal:
    """1.000 - 0.050 per day - 10 x the relative gap, floored at 0.500.

    Rounded to three places with ROUND_HALF_EVEN.
    """
    raw = Decimal(1) - Decimal("0.050") * day_gap - 10 * gap_ratio
    return max(raw, _FLOOR).quantize(_PLACES, rounding=ROUND_HALF_EVEN)


def _edge(out: Leg, inflow: Leg) -> _Edge | None:
    if out.account_id == inflow.account_id:
        return None
    days = abs((inflow.booked_on - out.booked_on).days)
    if days > MAX_DAY_GAP:
        return None
    same_currency = out.currency == inflow.currency
    if same_currency:
        if inflow.amount != -out.amount:
            return None
        # Equal by rule, so any difference in reporting amounts is FX drift between
        # booking days and must not decide the score or the confidence.
        gap = Fraction(0)
    else:
        out_rep = abs(out.amount_reporting)
        in_rep = inflow.amount_reporting
        biggest = max(out_rep, in_rep)
        spread = abs(out_rep - in_rep)
        if biggest == 0 or 50 * spread > biggest:
            return None  # nothing to compare: no evidence of a match
        gap = Fraction(spread, biggest)
    return _Edge(out, inflow, gap, days)


def is_edge(out: Leg, inflow: Leg) -> bool:
    """Whether `out` (an outflow) and `inflow` still form a valid candidate edge."""
    return out.amount < 0 < inflow.amount and _edge(out, inflow) is not None


def _interchange_key(leg: Leg) -> tuple[int, date, int, str]:
    return (leg.account_id, leg.booked_on, leg.amount, leg.currency)


def _strictly_best(
    edges: Sequence[_Edge],
    own: Callable[[_Edge], Leg],
    other: Callable[[_Edge], Leg],
) -> dict[int, _Edge]:
    """The best edge per leg. A tie only counts as settled when every tied counterpart is
    interchangeable with the others; then the lowest id wins."""
    by_leg: dict[int, list[_Edge]] = defaultdict(list)
    for e in edges:
        by_leg[own(e).id].append(e)
    best: dict[int, _Edge] = {}
    for leg_id, candidates in by_leg.items():
        top = min(e.score for e in candidates)
        tied = [e for e in candidates if e.score == top]
        if len({_interchange_key(other(e)) for e in tied}) == 1:
            best[leg_id] = min(tied, key=lambda e: other(e).id)
    return best


def match_transfers(legs: Sequence[Leg]) -> MatchResult:
    ordered = sorted((leg for leg in legs if leg.amount != 0), key=lambda leg: leg.id)
    outs = [leg for leg in ordered if leg.amount < 0]
    ins = [leg for leg in ordered if leg.amount > 0]
    edges = [e for o in outs for i in ins if (e := _edge(o, i)) is not None]

    pairs: list[Match] = []
    while True:
        best_out = _strictly_best(edges, lambda e: e.out, lambda e: e.inflow)
        best_in = _strictly_best(edges, lambda e: e.inflow, lambda e: e.out)
        accepted = [e for e in best_out.values() if best_in.get(e.inflow.id) == e]
        if not accepted:
            break
        for e in accepted:
            ratio = Decimal(e.gap.numerator) / Decimal(e.gap.denominator)
            pairs.append(Match(e.out.id, e.inflow.id, confidence(e.days, ratio)))
        used = {e.out.id for e in accepted} | {e.inflow.id for e in accepted}
        edges = [e for e in edges if e.out.id not in used and e.inflow.id not in used]

    pairs.sort(key=lambda m: (m.out_id, m.in_id))
    ambiguous = {e.out.id for e in edges} | {e.inflow.id for e in edges}
    return MatchResult(pairs, ambiguous)
