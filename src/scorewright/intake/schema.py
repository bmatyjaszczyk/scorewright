"""The batch contract, validated at the edge."""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from scorewright.domain import SideEffect, Unit
from scorewright.money import to_pence

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
NutrientKey = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_]{0,63}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]


EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)
LATEST = datetime(2100, 1, 1, tzinfo=UTC)


def _plausible(moment: datetime) -> datetime:
    """Reject far-off years; near year 1 or 9999, UTC conversion overflows."""
    if not EARLIEST <= moment <= LATEST:
        raise ValueError(f"timestamp outside {EARLIEST.year}-{LATEST.year}")
    return moment


Timestamp = Annotated[AwareDatetime, AfterValidator(_plausible)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class IngredientIn(_Strict):
    nutrient: NutrientKey
    compound: Text | None = None
    per_day: float | None = Field(default=None, gt=0)
    unit: Unit


class ProductIn(_Strict):
    id: Identifier
    name: Text
    brand: Text
    category: Slug
    vertical: Slug
    units_per_pack: int | None = Field(default=None, gt=0, le=10_000)
    units_per_day: float | None = Field(default=None, gt=0, le=100)
    certifications: list[Text] = Field(default_factory=list, max_length=30)
    third_party_tested: bool = False
    for_children: bool = False
    ingredients: list[IngredientIn] | None = Field(default=None, max_length=100)


class PriceIn(_Strict):
    product_id: Identifier
    seller: Slug
    observed_at: Timestamp
    # pounds, e.g. "12.99"; null when not listed
    price: Decimal | None = Field(default=None, gt=0, max_digits=9)
    currency: Literal["GBP"] = "GBP"
    in_stock: bool

    @field_validator("price")
    @classmethod
    def _two_places(cls, value: Decimal | None) -> Decimal | None:
        if value is not None:
            to_pence(value)  # raises on more than two decimal places
        return value

    @model_validator(mode="after")
    def _unlisted_is_out_of_stock(self) -> Self:
        if self.price is None and self.in_stock:
            raise ValueError("an offer without a price cannot be in stock")
        return self

    @property
    def price_pence(self) -> int | None:
        return None if self.price is None else to_pence(self.price)


class ReviewIn(_Strict):
    product_id: Identifier
    source: Slug
    source_review_id: Identifier
    stars: float = Field(ge=1, le=5)
    efficacy: Literal[-1, 0, 1] | None = None
    side_effect: SideEffect | None = None
    body: Annotated[str, StringConstraints(max_length=5000)] = ""


class Batch(_Strict):
    batch_id: Identifier
    source: Slug
    submitted_at: Timestamp
    products: list[ProductIn] = Field(default_factory=list, max_length=5_000)
    prices: list[PriceIn] = Field(default_factory=list, max_length=50_000)
    reviews: list[ReviewIn] = Field(default_factory=list, max_length=50_000)

    @model_validator(mode="after")
    def _no_duplicates(self) -> Self:
        _unique("product id", [p.id for p in self.products])
        _unique("price", [(p.product_id, p.seller, p.observed_at) for p in self.prices])
        _unique("review", [(r.source, r.source_review_id) for r in self.reviews])
        if not (self.products or self.prices or self.reviews):
            raise ValueError("empty batch")
        return self


def _unique(what: str, keys: Sequence[Hashable]) -> None:
    dupes = [k for k, n in Counter(keys).items() if n > 1]
    if dupes:
        raise ValueError(f"duplicate {what} in batch: {dupes[0]}")
