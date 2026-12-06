"""The scoring profile, loaded from YAML and validated before any product is scored."""

from __future__ import annotations

import hashlib
import math
import re
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal, Self, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from scorewright.domain import Unit

Component = Literal[
    "efficacy", "satisfaction", "composition", "price", "side_effects", "certifications"
]
COMPONENTS: tuple[Component, ...] = get_args(Component)
ReviewComponent = Literal["satisfaction", "efficacy", "side_effects"]
Weights = dict[Component, Annotated[float, Field(ge=0, le=1)]]


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_regexes(patterns: list[str]) -> list[str]:
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"bad pattern {pattern!r}: {exc}") from exc
    return patterns


class RatingsConfig(_Config):
    reference_source: str
    min_source_ratings: int = Field(ge=1)
    ignored_sources: list[str] = Field(default_factory=list)


class ReviewsConfig(_Config):
    stretch: dict[ReviewComponent, Annotated[float, Field(ge=1)]]


class PriceConfig(_Config):
    median_score: float = Field(gt=0, le=100)
    half_price_score: float = Field(gt=0, le=100)
    double_price_score: float = Field(ge=0, le=100)
    min_score: float = Field(ge=0, le=100)
    max_age_days: int = Field(ge=1)
    max_seller_spread: float = Field(gt=1)  # sellers disagree this much: price not trusted
    min_products: int = Field(ge=2)  # fewer priced products in a category: no median
    days_per_pack: tuple[int, int]

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if not self.double_price_score < self.median_score < self.half_price_score:
            raise ValueError("need double_price_score < median_score < half_price_score")
        if not 0 < self.days_per_pack[0] < self.days_per_pack[1]:
            raise ValueError("days_per_pack must be an increasing pair of positive numbers")
        return self


class CertificationTier(_Config):
    name: str
    score: float = Field(ge=0, le=100)
    patterns: list[str] = Field(default_factory=list)
    third_party_tested: bool = False  # matches products that declare third-party testing
    counts_as_programme: bool = False  # further programmes in this tier add a bonus

    _patterns = field_validator("patterns")(_check_regexes)

    @cached_property
    def compiled(self) -> list[re.Pattern[str]]:
        return [re.compile(p, re.IGNORECASE) for p in self.patterns]


class CertificationsConfig(_Config):
    tiers: list[CertificationTier] = Field(min_length=1)  # first match wins
    none_score: float = Field(ge=0, le=100)
    extra_programme_bonus: float = Field(ge=0, le=20)


class Form(_Config):
    score: float = Field(ge=0, le=100)
    patterns: list[str] = Field(min_length=1)

    _patterns = field_validator("patterns")(_check_regexes)


class Upper(_Config):
    value: float = Field(gt=0)
    source: str


class Nutrient(_Config):
    unit: Unit
    nrv: float | None = Field(default=None, gt=0)
    good_from: float = Field(gt=0)
    good_to: float | None = Field(default=None, gt=0)  # None: no limit at the doses sold
    upper: Upper | None = None
    form_share: float = Field(default=0.5, ge=0, le=1)  # 0: forms are not compared
    forms: dict[str, Form] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _band(self) -> Self:
        if self.good_to is not None and self.good_to < self.good_from:
            raise ValueError("good_to below good_from")
        top = self.good_to if self.good_to is not None else self.good_from
        if self.upper is not None and top > self.upper.value:
            raise ValueError("the dose band reaches above the upper level")
        return self


class SingleRule(_Config):
    rule: Literal["single"]
    nutrient: str


class CoverageRule(_Config):
    rule: Literal["coverage"]
    covered: list[str] = Field(min_length=1)
    significant_share: float = Field(gt=0, le=1)  # of the NRV, per day
    upper_penalty: float = Field(ge=0, le=100)  # per nutrient above its upper level


class CompositionConfig(_Config):
    form_not_stated: float = Field(ge=0, le=100)
    unrated_form: float = Field(ge=0, le=100)
    nutrients: dict[str, Nutrient]
    categories: dict[str, Annotated[SingleRule | CoverageRule, Field(discriminator="rule")]]

    @model_validator(mode="after")
    def _known_nutrients(self) -> Self:
        for category, rule in self.categories.items():
            names = [rule.nutrient] if isinstance(rule, SingleRule) else rule.covered
            for name in names:
                if name not in self.nutrients:
                    raise ValueError(f"category {category}: unknown nutrient {name}")
                if isinstance(rule, CoverageRule) and self.nutrients[name].nrv is None:
                    raise ValueError(f"category {category}: {name} has no nrv to cover")
        return self


class Vertical(_Config):
    weights: Weights
    category_weights: dict[str, Weights] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _sum_to_one(self) -> Self:
        for name, weights in {"weights": self.weights, **self.category_weights}.items():
            total = sum(weights.values())
            if not math.isclose(total, 1.0, abs_tol=1e-6):
                raise ValueError(f"{name}: weights sum to {total:g}, not 1")
        return self

    def weights_for(self, category: str) -> Weights:
        return self.category_weights.get(category, self.weights)


class ScoringConfig(_Config):
    version: int = Field(ge=1)
    shrink_k: float = Field(gt=0)  # pseudo-count pulling few reviews to the category mean
    ratings: RatingsConfig
    reviews: ReviewsConfig
    price: PriceConfig
    certifications: CertificationsConfig
    composition: CompositionConfig
    verticals: dict[str, Vertical]

    @cached_property
    def fingerprint(self) -> str:
        """Changes even when the version is not bumped."""
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()


def load_config(path: Path) -> ScoringConfig:
    return ScoringConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
