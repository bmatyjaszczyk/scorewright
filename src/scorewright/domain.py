"""Domain types shared by every stage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal

SideEffect = Literal["none", "mild", "serious"]
Unit = Literal["mg", "ug", "g", "cfu"]
Breakdown = dict[str, object]


@dataclass(frozen=True, slots=True)
class Ingredient:
    """One line of a confirmed label, as a daily amount."""

    nutrient: str
    compound: str | None
    per_day: float | None
    unit: Unit


@dataclass(frozen=True, slots=True)
class Product:
    id: str
    name: str
    brand: str
    category: str
    vertical: str
    units_per_pack: int | None = None
    units_per_day: float | None = None
    certifications: tuple[str, ...] = ()
    third_party_tested: bool = False
    for_children: bool = False
    # None: no confirmed label (an empty tuple is an empty label)
    ingredients: tuple[Ingredient, ...] | None = None


@dataclass(frozen=True, slots=True)
class Review:
    product_id: str
    source: str
    stars: float
    # 1 works, 0 mixed, -1 no effect, None not stated
    efficacy: int | None = None
    side_effect: SideEffect | None = None
    body: str = ""


@dataclass(frozen=True, slots=True)
class PriceObservation:
    """One seller's price as delivered; price_pence None means not listed."""

    product_id: str
    seller: str
    observed_at: datetime
    price_pence: int | None
    in_stock: bool
    id: int | None = None
    source: str | None = None  # the batch source


@dataclass(frozen=True, slots=True)
class CurrentPrice:
    """The accepted state of one seller's offer, derived from its observations."""

    product_id: str
    seller: str
    price_pence: int | None
    in_stock: bool
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class PendingSwing:
    """A large price change seen once and waiting for a later observation to confirm it."""

    product_id: str
    seller: str
    price_pence: int
    first_seen: datetime


class RunStatus(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Score:
    overall: float | None
    components: dict[str, float | None]
    breakdown: dict[str, Breakdown]
    profile_version: int
    missing_required: tuple[str, ...] = field(default=())

    @property
    def complete(self) -> bool:
        return self.overall is not None and not self.missing_required
