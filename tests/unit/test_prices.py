"""Price rules, fold properties and price health."""

from __future__ import annotations

from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scorewright.domain import CurrentPrice, PendingSwing, PriceObservation, RunStatus
from scorewright.prices import health
from scorewright.prices.ledger import fold
from scorewright.prices.rules import Decision, PricePolicy, decide
from tests.factories import T0

POLICY = PricePolicy()
H = timedelta(hours=1)


def obs(pence: int | None, hours: float = 0, in_stock: bool | None = None) -> PriceObservation:
    return PriceObservation(
        product_id="p1",
        seller="shop",
        observed_at=T0 + hours * H,
        price_pence=pence,
        in_stock=pence is not None if in_stock is None else in_stock,
    )


def current(pence: int | None, hours: float = 0, in_stock: bool = True) -> CurrentPrice:
    return CurrentPrice("p1", "shop", pence, in_stock, T0 + hours * H)


def swing(pence: int, hours: float = 0) -> PendingSwing:
    return PendingSwing("p1", "shop", pence, T0 + hours * H)


def test_first_price_is_accepted() -> None:
    out = decide(obs(1000), None, None, POLICY)
    assert out.decision is Decision.ACCEPTED
    assert out.current == current(1000)


def test_small_change_is_accepted() -> None:
    out = decide(obs(1500, 1), current(1000), None, POLICY)
    assert out.decision is Decision.ACCEPTED
    assert out.current is not None
    assert out.current.price_pence == 1500


def test_exactly_the_limit_is_accepted() -> None:
    assert decide(obs(1800, 1), current(1000), None, POLICY).decision is Decision.ACCEPTED


def test_large_change_is_held_and_price_kept() -> None:
    out = decide(obs(2500, 1), current(1000), None, POLICY)
    assert out.decision is Decision.HELD
    assert out.current == current(1000)
    assert out.pending == swing(2500, 1)


def test_same_price_later_confirms() -> None:
    out = decide(obs(2500, 13), current(1000), swing(2500, 1), POLICY)
    assert out.decision is Decision.CONFIRMED
    assert out.large_change
    assert out.current == current(2500, 13)
    assert out.pending is None


def test_same_price_too_soon_keeps_the_first_sighting() -> None:
    out = decide(obs(2500, 5), current(1000), swing(2500, 1), POLICY)
    assert out.decision is Decision.HELD
    assert out.pending == swing(2500, 1)


def test_a_different_large_price_restarts_the_wait() -> None:
    out = decide(obs(3000, 20), current(1000), swing(2500, 1), POLICY)
    assert out.decision is Decision.HELD
    assert out.pending == swing(3000, 20)


def test_a_forgotten_swing_does_not_confirm() -> None:
    out = decide(obs(2500, 24 * 8), current(1000), swing(2500, 1), POLICY)
    assert out.decision is Decision.HELD
    assert out.pending == swing(2500, 24 * 8)


def test_a_return_to_normal_clears_the_swing() -> None:
    out = decide(obs(1050, 13), current(1000), swing(2500, 1), POLICY)
    assert out.decision is Decision.ACCEPTED
    assert out.pending is None


def test_trusted_source_skips_the_hold_but_is_flagged() -> None:
    out = decide(obs(2500, 1), current(1000), None, POLICY, trusted=True)
    assert out.decision is Decision.ACCEPTED
    assert out.large_change


@pytest.mark.parametrize(("pence", "in_stock"), [(None, False), (1000, False)])
def test_unavailable_keeps_the_last_price(pence: int | None, in_stock: bool) -> None:
    out = decide(obs(pence, 1, in_stock=in_stock), current(1200), swing(2500), POLICY)
    assert out.decision is Decision.OUT_OF_STOCK
    assert out.current == current(1200, 1, in_stock=False)
    assert out.pending is None


def test_unavailable_first_reading_has_no_price() -> None:
    out = decide(obs(None), None, None, POLICY)
    assert out.current == current(None, in_stock=False)


def test_back_in_stock_after_unlisted_is_compared_with_the_last_price() -> None:
    out = decide(obs(2500, 2), current(1000, 1, in_stock=False), None, POLICY)
    assert out.decision is Decision.HELD


@pytest.mark.parametrize("hours", [-1, 0])
def test_older_reading_is_stale(hours: int) -> None:
    out = decide(obs(5000, hours), current(1000), None, POLICY)
    assert out.decision is Decision.STALE
    assert out.current == current(1000)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_change": 0},
        {"confirm_after": timedelta(days=8)},
        {"confirm_after": timedelta(hours=-1)},
    ],
)
def test_policy_is_checked(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"max_change|confirm_after"):
        PricePolicy(**kwargs)  # type: ignore[arg-type]


# --- properties ---------------------------------------------------------------------

readings = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=24 * 30),  # hour of the reading
        st.one_of(st.none(), st.integers(min_value=1, max_value=20_000)),
    ),
    max_size=40,
)


def as_observations(raw: list[tuple[int, int | None]]) -> list[PriceObservation]:
    unique = sorted(dict(raw).items())  # one reading per hour, in time order
    return [obs(pence, hour) for hour, pence in unique]


@given(readings)
def test_accepted_price_never_jumps_without_confirmation(raw: list[tuple[int, int | None]]) -> None:
    _, _, outcomes = fold(as_observations(raw), POLICY)
    last: int | None = None
    for _, out in outcomes:
        assert out.current is not None
        new = out.current.price_pence
        if last is not None and new is not None and new != last:
            jump = abs(new - last) / last
            assert jump <= POLICY.max_change or out.decision is Decision.CONFIRMED
        last = new


@given(readings)
def test_every_held_price_was_really_read(raw: list[tuple[int, int | None]]) -> None:
    observations = as_observations(raw)
    seen = {o.price_pence for o in observations}
    _, pending, _ = fold(observations, POLICY)
    assert all(s.price_pence in seen for s in pending.values())


@given(readings, st.integers(min_value=1, max_value=39))
def test_folding_in_two_parts_equals_folding_at_once(
    raw: list[tuple[int, int | None]], cut: int
) -> None:
    observations = as_observations(raw)
    whole = fold(observations, POLICY)
    first = fold(observations[:cut], POLICY)
    second = fold(observations[cut:], POLICY, first.current, first.pending)
    assert (second.current, second.pending) == (whole.current, whole.pending)


# --- health -------------------------------------------------------------------------


def test_fresh_prices_are_healthy() -> None:
    current = [CurrentPrice(f"p{i}", "shop", 1000, True, T0) for i in range(10)]
    state = health.assess(current, [], T0 + H)
    assert state.status is RunStatus.OK
    assert state.sellers[0].offers == 10


def test_held_swings_older_than_forget_after_do_not_count() -> None:
    current = [CurrentPrice(f"p{i}", "shop", 1000, True, T0 + 200 * H) for i in range(4)]
    pending = [PendingSwing(f"p{i}", "shop", 3000, T0) for i in range(2)]
    assert health.assess(current, pending, T0 + 200 * H).status is RunStatus.OK


def test_stale_seller_is_degraded() -> None:
    current = [CurrentPrice(f"p{i}", "shop", 1000, True, T0) for i in range(10)]
    current += [CurrentPrice(f"q{i}", "other", 1000, True, T0 + 96 * H) for i in range(10)]
    state = health.assess(current, [], T0 + 100 * H)
    assert state.status is RunStatus.DEGRADED
    assert state.problems == ["shop: 10/10 offers not read for over 3 days"]


def test_many_held_swings_are_degraded() -> None:
    current = [CurrentPrice(f"p{i}", "shop", 1000, True, T0) for i in range(4)]
    pending = [PendingSwing(f"p{i}", "shop", 3000, T0) for i in range(2)]
    state = health.assess(
        current, pending, T0 + H, health.HealthPolicy(max_age=timedelta(hours=12))
    )
    assert state.status is RunStatus.DEGRADED
    assert state.problems == ["shop: 2 price changes held as suspicious"]
