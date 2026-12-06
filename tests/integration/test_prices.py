"""The price ledger against a real database."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from scorewright.intake.service import ConflictingRecordsError, accept
from scorewright.prices import ledger
from scorewright.prices.rules import PricePolicy
from scorewright.storage import repository as repo
from scorewright.storage.db import connect
from scorewright.storage.migrate import apply_pending
from tests.factories import T0, batch, price, product

H = timedelta(hours=1)
RECEIVED = T0 + timedelta(days=60)  # after every reading in these tests
POLICY = PricePolicy()


def test_decisions_are_recorded_once(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product()], prices=[price(value="10.00")]), RECEIVED)
    first = ledger.process(conn, POLICY, T0 + H)
    assert first.by_decision == {"accepted": 1}
    again = ledger.process(conn, POLICY, T0 + 2 * H)
    assert again.decided == 0


def test_a_swing_across_runs(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product()], prices=[price(value="10.00")]), RECEIVED)
    ledger.process(conn, POLICY, T0)
    accept(conn, batch("b2", prices=[price(at=T0 + 24 * H, value="25.00")]), RECEIVED)
    held = ledger.process(conn, POLICY, T0 + 24 * H)
    assert held.by_decision == {"held": 1}
    assert repo.current_prices(conn)[("p1", "shop")].price_pence == 1000
    assert ("p1", "shop") in repo.pending_swings(conn)

    accept(conn, batch("b3", prices=[price(at=T0 + 48 * H, value="25.00")]), RECEIVED)
    confirmed = ledger.process(conn, POLICY, T0 + 48 * H)
    assert confirmed.by_decision == {"confirmed": 1}
    assert confirmed.large_changes == ["p1 @ shop: £10.00 -> £25.00 seen twice"]
    assert repo.current_prices(conn)[("p1", "shop")].price_pence == 2500
    assert repo.pending_swings(conn) == {}


def test_a_late_reading_is_stale(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product()], prices=[price(at=T0 + 5 * H)]), RECEIVED)
    ledger.process(conn, POLICY, T0 + 5 * H)
    accept(conn, batch("b2", prices=[price(at=T0 + H, value="99.00")]), RECEIVED)
    report = ledger.process(conn, POLICY, T0 + 6 * H)
    assert report.by_decision == {"stale": 1}
    assert repo.current_prices(conn)[("p1", "shop")].price_pence == 1000


def test_trusted_sources_come_from_the_batch(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product()], prices=[price()]), RECEIVED)
    ledger.process(conn, POLICY, T0)
    trusted = batch("b2", source="retailer-feed", prices=[price(at=T0 + H, value="30.00")])
    accept(conn, trusted, RECEIVED)
    report = ledger.process(conn, PricePolicy(trusted_sources=frozenset({"retailer-feed"})), T0 + H)
    assert report.by_decision == {"accepted": 1}
    assert report.large_changes


def test_current_price_points_at_the_observation_that_set_it(conn: sqlite3.Connection) -> None:
    accept(
        conn,
        batch(
            "b1",
            products=[product()],
            prices=[price(value="10.00"), price(at=T0 + H, value="11.00")],
        ),
        RECEIVED,
    )
    ledger.process(conn, POLICY, T0 + H)
    row = conn.execute(
        "SELECT o.price_pence FROM current_prices c JOIN price_observations o"
        " ON o.id = c.observation_id"
    ).fetchone()
    assert row[0] == 1100


reading = st.tuples(
    st.integers(min_value=0, max_value=24 * 20),  # hour of the reading
    st.sampled_from(["a", "b"]),  # seller
    st.one_of(st.none(), st.integers(min_value=100, max_value=5000)),  # pence, None = gone
)
run = st.tuples(
    st.lists(reading, min_size=1, max_size=8),
    st.sampled_from(["p1", "p2"]),
    st.sampled_from(["feed", "retailer-feed"]),  # the second is trusted
    st.integers(min_value=0, max_value=24 * 30),  # the run's clock: may repeat or step back
)


@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(run, min_size=1, max_size=6))
def test_stored_state_equals_a_replay_of_the_log(
    runs: list[tuple[list[tuple[int, str, int | None]], str, str, int]],
) -> None:
    policy = PricePolicy(trusted_sources=frozenset({"retailer-feed"}))
    with closing(connect(":memory:")) as conn:
        apply_pending(conn)
        _replay_matches(conn, policy, runs)


def _replay_matches(
    conn: sqlite3.Connection,
    policy: PricePolicy,
    runs: list[tuple[list[tuple[int, str, int | None]], str, str, int]],
) -> None:
    accept(conn, batch("products", products=[product("p1"), product("p2")]), RECEIVED)
    for n, (readings, pid, source, clock) in enumerate(runs):
        unique = {(hour, seller): pence for hour, seller, pence in readings}
        rows = [
            price(pid, at=T0 + hour * H, value=None if p is None else f"{p / 100:.2f}", seller=s)
            for (hour, s), p in unique.items()
        ]
        try:
            accept(conn, batch(f"run{n}", source=source, prices=rows), RECEIVED)
        except ConflictingRecordsError:
            continue  # a contradicting re-send is refused
        ledger.process(conn, policy, T0 + clock * H)
    replayed_current, replayed_pending = ledger.replay(conn, policy)
    assert replayed_current == repo.current_prices(conn)
    assert replayed_pending == repo.pending_swings(conn)


def test_replay_follows_decision_order_not_the_clock(conn: sqlite3.Connection) -> None:
    """Run 2's clock is earlier than run 1's."""
    accept(conn, batch("b1", products=[product()], prices=[price(at=T0 + 10 * H)]), RECEIVED)
    ledger.process(conn, POLICY, T0 + 20 * H)
    accept(conn, batch("b2", prices=[price(at=T0 + 5 * H, value="100.00")]), RECEIVED)
    assert ledger.process(conn, POLICY, T0 + 1 * H).by_decision == {"stale": 1}
    current, _ = ledger.replay(conn, POLICY)
    assert current == repo.current_prices(conn)
    assert current[("p1", "shop")].price_pence == 1000
