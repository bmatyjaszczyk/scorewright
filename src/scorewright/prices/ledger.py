"""Decide undecided price observations and update the derived state, in one transaction.

`replay()` rebuilds the state from the decided log; it must equal the stored state.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple

from scorewright.domain import CurrentPrice, PendingSwing, PriceObservation
from scorewright.prices.rules import Decision, Outcome, PricePolicy, decide
from scorewright.storage import repository as repo
from scorewright.storage.db import transaction
from scorewright.timeutil import to_iso

OfferKey = tuple[str, str]  # (product_id, seller)
_CHANGES_OFFER = frozenset({Decision.ACCEPTED, Decision.CONFIRMED, Decision.OUT_OF_STOCK})


@dataclass(frozen=True, slots=True)
class LedgerReport:
    decided: int
    by_decision: dict[str, int]
    large_changes: list[str] = field(default_factory=list)


class Folded(NamedTuple):
    current: dict[OfferKey, CurrentPrice]
    pending: dict[OfferKey, PendingSwing]
    outcomes: list[tuple[PriceObservation, Outcome]]


def fold(
    observations: Iterable[PriceObservation],
    policy: PricePolicy,
    current: dict[OfferKey, CurrentPrice] | None = None,
    pending: dict[OfferKey, PendingSwing] | None = None,
) -> Folded:
    """The state after the observations, and the outcome of each one."""
    current = dict(current or {})
    pending = dict(pending or {})
    outcomes = []
    for obs in observations:
        key = (obs.product_id, obs.seller)
        outcome = decide(
            obs,
            current.get(key),
            pending.get(key),
            policy,
            trusted=obs.source in policy.trusted_sources,
        )
        if outcome.current is not None:
            current[key] = outcome.current
        if outcome.pending is None:
            pending.pop(key, None)
        else:
            pending[key] = outcome.pending
        outcomes.append((obs, outcome))
    return Folded(current, pending, outcomes)


def process(conn: sqlite3.Connection, policy: PricePolicy, now: datetime) -> LedgerReport:
    with transaction(conn):
        before_current = repo.current_prices(conn)
        before_pending = repo.pending_swings(conn)
        current, pending, outcomes = fold(
            repo.undecided_observations(conn), policy, before_current, before_pending
        )
        decided_at = to_iso(now)
        seq = repo.last_decision_seq(conn)
        last_obs: dict[OfferKey, int] = {}  # the observation that set each changed offer
        for obs, outcome in outcomes:
            seq += 1
            if obs.id is None:
                raise RuntimeError("observation without an id: not read from the database")
            repo.record_decision(
                conn,
                obs.id,
                decision=outcome.decision,
                reason=outcome.reason,
                large_change=outcome.large_change,
                decided_at=decided_at,
                seq=seq,
            )
            if outcome.decision in _CHANGES_OFFER:
                last_obs[(obs.product_id, obs.seller)] = obs.id
        for key, obs_id in last_obs.items():
            repo.save_current_price(conn, current[key], obs_id)
        for key in before_pending.keys() - pending.keys():
            repo.delete_pending_swing(conn, *key)
        for key, swing in pending.items():
            if before_pending.get(key) != swing:
                repo.save_pending_swing(conn, swing)

    return LedgerReport(
        decided=len(outcomes),
        by_decision=dict(Counter(o.decision.value for _, o in outcomes)),
        large_changes=[
            f"{obs.product_id} @ {obs.seller}: {o.reason}" for obs, o in outcomes if o.large_change
        ],
    )


def replay(
    conn: sqlite3.Connection, policy: PricePolicy
) -> tuple[dict[OfferKey, CurrentPrice], dict[OfferKey, PendingSwing]]:
    """Rebuild the state from the decided log, in decision order."""
    folded = fold(repo.decided_observations(conn), policy)
    return folded.current, folded.pending
