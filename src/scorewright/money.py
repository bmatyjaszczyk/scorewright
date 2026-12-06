"""Money as integer pence."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_PENCE = Decimal("0.01")


def to_pence(amount: Decimal | str) -> int:
    """Pounds to pence. More than two decimal places is an error, not rounded."""
    try:
        value = Decimal(amount)
    except InvalidOperation as exc:
        raise ValueError(f"not a money amount: {amount!r}") from exc
    if not value.is_finite():
        raise ValueError(f"not a money amount: {amount!r}")
    if value != value.quantize(_PENCE):
        raise ValueError(f"more than two decimal places: {amount}")
    return int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))


def format_pence(pence: int) -> str:
    sign = "-" if pence < 0 else ""
    pounds, rest = divmod(abs(pence), 100)
    return f"{sign}£{pounds:,}.{rest:02d}"
