"""Money and timestamps."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scorewright.money import format_pence, to_pence
from scorewright.timeutil import from_iso, to_iso


@pytest.mark.parametrize(
    ("amount", "pence"),
    [("12.99", 1299), ("0.01", 1), ("100", 10000), (Decimal("7.5"), 750), ("1e2", 10000)],
)
def test_to_pence(amount: str | Decimal, pence: int) -> None:
    assert to_pence(amount) == pence


@pytest.mark.parametrize("bad", ["12.345", "abc", "NaN", "Infinity", ""])
def test_to_pence_refuses(bad: str) -> None:
    with pytest.raises(ValueError, match=r"money amount|decimal places"):
        to_pence(bad)


@given(st.integers(min_value=0, max_value=10**9))
def test_pence_round_trip(pence: int) -> None:
    text = format_pence(pence).removeprefix("£").replace(",", "")
    assert to_pence(text) == pence


def test_format_pence() -> None:
    assert format_pence(123456) == "£1,234.56"
    assert format_pence(-5) == "-£0.05"


def test_iso_is_utc_and_fixed_width() -> None:
    local = datetime(2026, 6, 1, 12, 0, tzinfo=timezone(timedelta(hours=1)))
    assert to_iso(local) == "2026-06-01T11:00:00.000000+00:00"
    assert from_iso(to_iso(local)) == local


@given(st.datetimes(timezones=st.just(UTC)), st.datetimes(timezones=st.just(UTC)))
def test_text_order_is_time_order(a: datetime, b: datetime) -> None:
    assert (to_iso(a) < to_iso(b)) == (a < b)


def test_naive_datetimes_are_refused() -> None:
    with pytest.raises(ValueError, match="naive"):
        to_iso(datetime(2026, 1, 1))  # noqa: DTZ001
    with pytest.raises(ValueError, match="no timezone"):
        from_iso("2026-01-01T00:00:00")
