"""Price freshness per seller: degraded when too many offers are old or held."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from scorewright.domain import CurrentPrice, PendingSwing, RunStatus


@dataclass(frozen=True, slots=True)
class HealthPolicy:
    max_age: timedelta = timedelta(days=3)
    max_stale_share: float = 0.2
    max_held_share: float = 0.2
    forget_after: timedelta = timedelta(days=7)  # as PricePolicy: older held swings expire


@dataclass(frozen=True, slots=True)
class SellerHealth:
    seller: str
    offers: int
    stale: int
    held: int
    problems: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PriceHealth:
    status: RunStatus
    sellers: tuple[SellerHealth, ...]

    @property
    def problems(self) -> list[str]:
        return [p for s in self.sellers for p in s.problems]


def assess(
    current: list[CurrentPrice],
    pending: list[PendingSwing],
    now: datetime,
    policy: HealthPolicy | None = None,
) -> PriceHealth:
    policy = policy or HealthPolicy()
    sellers = sorted({c.seller for c in current} | {p.seller for p in pending})
    results = []
    for seller in sellers:
        offers = [c for c in current if c.seller == seller]
        held = sum(
            p.seller == seller and now - p.first_seen <= policy.forget_after for p in pending
        )
        stale = sum(now - c.observed_at > policy.max_age for c in offers)
        problems = []
        if offers and stale / len(offers) > policy.max_stale_share:
            problems.append(
                f"{seller}: {stale}/{len(offers)} offers not read for over {_days(policy.max_age)}"
            )
        if held and held / max(len(offers), 1) > policy.max_held_share:
            problems.append(f"{seller}: {held} price changes held as suspicious")
        results.append(
            SellerHealth(
                seller=seller,
                offers=len(offers),
                stale=stale,
                held=held,
                problems=tuple(problems),
            )
        )
    status = RunStatus.DEGRADED if any(r.problems for r in results) else RunStatus.OK
    return PriceHealth(status, tuple(results))


def _days(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{hours / 24:g} days" if hours >= 24 else f"{hours:g} hours"
