"""What one price observation does to the accepted state. Pure: no I/O, no clock.

The rules, in order:

1. An observation older than the accepted one is *stale*: readings can arrive out of order,
   and a late one must not roll the price back.
2. Not listed or out of stock: the offer becomes unavailable but keeps its last price, so a
   product that comes back is not shown as new.
3. The first price of an offer is accepted.
4. A change within `max_change` is accepted.
5. A larger change is usually a reading error (a multipack, a per-unit price, a wrong page
   element), but sometimes real (a sale has ended). It is *held* until a later observation,
   at least `confirm_after` after the first, reads the same price; then it is *confirmed*.
   A held price not seen again within `forget_after` is dropped.
   Sources in `trusted_sources` (a retailer's own feed) skip the hold, flagged for review.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from scorewright.domain import CurrentPrice, PendingSwing, PriceObservation
from scorewright.money import format_pence


class Decision(StrEnum):
    ACCEPTED = "accepted"
    CONFIRMED = "confirmed"
    HELD = "held"
    OUT_OF_STOCK = "out_of_stock"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class PricePolicy:
    max_change: float = 0.8  # largest relative change accepted without confirmation
    confirm_after: timedelta = timedelta(hours=12)
    forget_after: timedelta = timedelta(days=7)
    trusted_sources: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.max_change <= 0:
            raise ValueError("max_change must be positive")
        if not timedelta(0) <= self.confirm_after < self.forget_after:
            raise ValueError("need 0 <= confirm_after < forget_after")


@dataclass(frozen=True, slots=True)
class Outcome:
    decision: Decision
    reason: str
    current: CurrentPrice | None  # the accepted state after this observation
    pending: PendingSwing | None  # the swing still waiting after this observation
    large_change: bool = False


def decide(
    obs: PriceObservation,
    current: CurrentPrice | None,
    pending: PendingSwing | None,
    policy: PricePolicy,
    *,
    trusted: bool = False,
) -> Outcome:
    if pending is not None and obs.observed_at - pending.first_seen > policy.forget_after:
        pending = None

    if current is not None and obs.observed_at <= current.observed_at:
        return Outcome(Decision.STALE, "older than the accepted reading", current, pending)

    if obs.price_pence is None or not obs.in_stock:
        kept = CurrentPrice(
            obs.product_id,
            obs.seller,
            current.price_pence if current else obs.price_pence,
            in_stock=False,
            observed_at=obs.observed_at,
        )
        why = "not listed" if obs.price_pence is None else "out of stock"
        return Outcome(Decision.OUT_OF_STOCK, f"{why}; last price kept", kept, None)

    accepted = CurrentPrice(
        obs.product_id, obs.seller, obs.price_pence, in_stock=True, observed_at=obs.observed_at
    )
    if current is None or current.price_pence is None:
        return Outcome(Decision.ACCEPTED, "first price", accepted, None)

    change = abs(obs.price_pence - current.price_pence) / current.price_pence
    if change <= policy.max_change:
        return Outcome(Decision.ACCEPTED, f"{change:.0%} change", accepted, None)

    move = f"{format_pence(current.price_pence)} -> {format_pence(obs.price_pence)}"
    if trusted:
        return Outcome(
            Decision.ACCEPTED, f"{move} from a trusted source", accepted, None, large_change=True
        )
    if pending is not None and pending.price_pence == obs.price_pence:
        if obs.observed_at - pending.first_seen >= policy.confirm_after:
            return Outcome(
                Decision.CONFIRMED, f"{move} seen twice", accepted, None, large_change=True
            )
        return Outcome(Decision.HELD, f"{move} seen again too soon", current, pending)
    swing = PendingSwing(obs.product_id, obs.seller, obs.price_pence, obs.observed_at)
    return Outcome(
        Decision.HELD, f"{move} ({change:.0%}) waits for a second reading", current, swing
    )
