"""The scoring engine: each component, the profile checks, and whole-catalogue properties."""

from __future__ import annotations

import dataclasses
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from scorewright.domain import CurrentPrice, Ingredient, Product, Review
from scorewright.scoring.certifications import certification_score
from scorewright.scoring.composition import composition_score, dose_score, form_score
from scorewright.scoring.config import ScoringConfig, load_config
from scorewright.scoring.engine import (
    ProductInputs,
    inputs_hash,
    rank,
    score_catalogue,
    unscorable,
)
from scorewright.scoring.price import cost_per_day, price_score
from scorewright.scoring.reviews import raw_efficacy, raw_side_effects, stretch
from scorewright.scoring.satisfaction import mid_percentiles, raw_satisfaction, shrink, star_mapping
from tests.factories import EXAMPLE_CONFIG, T0

H = timedelta(hours=1)


def make(
    pid: str,
    *,
    category: str = "magnesium",
    stars: tuple[int, ...] = (5, 4, 5),
    efficacy: tuple[int, ...] = (1, 1, 0),
    pence: int | None = 1000,
    ingredients: tuple[Ingredient, ...] | None = (Ingredient("magnesium", "citrate", 200, "mg"),),
    **product: Any,
) -> ProductInputs:
    p = Product(
        id=pid,
        name=pid,
        brand="B",
        category=category,
        vertical="supplement",
        units_per_pack=product.pop("units_per_pack", 60),
        units_per_day=product.pop("units_per_day", 2),
        ingredients=ingredients,
        **product,
    )
    reviews = tuple(
        Review(pid, "marketplace", s, efficacy[i] if i < len(efficacy) else None, "none")
        for i, s in enumerate(stars)
    )
    offers = () if pence is None else (CurrentPrice(pid, "shop", pence, True, T0),)
    return ProductInputs(p, reviews, offers)


def catalogue(n: int = 6, **kwargs: Any) -> list[ProductInputs]:
    return [make(f"p{i}", pence=1000 + 100 * i, **kwargs) for i in range(n)]


# --- profile ------------------------------------------------------------------------


def test_example_profile_loads(config: ScoringConfig) -> None:
    assert config.version == 1
    assert config.verticals["supplement"].weights_for("magnesium")["composition"] == 0.40


def broken(path: Path, edit: Any) -> Path:
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text())
    edit(data)
    out = path / "scoring.yaml"
    out.write_text(yaml.safe_dump(data))
    return out


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda d: d["verticals"]["supplement"]["weights"].update(price=0.5), "sum to"),
        (lambda d: d["composition"]["nutrients"]["zinc"].update(good_to=40), "upper level"),
        (lambda d: d["composition"]["nutrients"]["zinc"].update(good_to=1), "below good_from"),
        (lambda d: d["certifications"]["tiers"][0]["patterns"].append("(unclosed"), "bad pattern"),
        (
            lambda d: d["composition"]["categories"].update(x={"rule": "single", "nutrient": "no"}),
            "unknown nutrient",
        ),
        (lambda d: d["price"].update(half_price_score=50), "double_price_score <"),
        (lambda d: d["price"].update(days_per_pack=[30, 7]), "increasing"),
        (lambda d: d["reviews"]["stretch"].update(price=2), "Input should be"),
        (lambda d: d.update(colour="red"), "Extra inputs"),
    ],
)
def test_broken_profiles_fail_on_load(tmp_path: Path, edit: Any, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        load_config(broken(tmp_path, edit))


def test_coverage_needs_an_nrv(tmp_path: Path) -> None:
    def edit(d: dict[str, Any]) -> None:
        del d["composition"]["nutrients"]["zinc"]["nrv"]

    with pytest.raises(ValidationError, match="no nrv"):
        load_config(broken(tmp_path, edit))


# --- satisfaction -------------------------------------------------------------------


def test_mid_percentiles() -> None:
    assert mid_percentiles(Counter({4.0: 1, 5.0: 3})) == {4.0: 0.125, 5.0: 0.625}


def test_generous_source_is_mapped_down(config: ScoringConfig) -> None:
    ratings = [("marketplace", 5.0)] * 50 + [("marketplace", 3.0)] * 50
    ratings += [("generous", 5.0)] * 90 + [("generous", 4.0)] * 10
    mapping = star_mapping(ratings, config.ratings)
    assert mapping["generous"][5.0] < 5.0
    assert mapping["marketplace"][5.0] > mapping["generous"][4.0]


def test_small_and_ignored_sources_are_left_out(config: ScoringConfig) -> None:
    ratings = [("marketplace", 5.0)] * 60 + [("tiny", 5.0)] * 3 + [("forum", 5.0)] * 80
    assert set(star_mapping(ratings, config.ratings)) == {"marketplace"}


def test_no_reference_source_means_no_mapping(config: ScoringConfig) -> None:
    assert star_mapping([("other", 5.0)] * 100, config.ratings) == {}


def test_raw_satisfaction_and_shrink() -> None:
    mapping = {"m": {5.0: 5.0, 1.0: 1.0}}
    assert raw_satisfaction([("m", 5.0), ("m", 1.0), ("x", 5.0)], mapping) == (50.0, 2)
    assert raw_satisfaction([], mapping) == (None, 0)
    assert shrink(100, 0, 50, 10) == 50
    assert shrink(100, 90, 50, 10) == 95


# --- reviews ------------------------------------------------------------------------


def test_review_components() -> None:
    reviews = [Review("p", "m", 5, 1, "none"), Review("p", "m", 4, 0, "mild"), Review("p", "m", 3)]
    assert raw_efficacy(reviews) == (75.0, 2)
    assert raw_side_effects(reviews) == (0.0, 2)
    assert raw_efficacy([Review("p", "m", 5)]) == (None, 0)
    assert raw_side_effects([Review("p", "m", 5)]) == (None, 0)
    assert stretch(90, 4) == 60
    assert stretch(10, 4) == 0


# --- price --------------------------------------------------------------------------


def test_price_score_anchors(config: ScoringConfig) -> None:
    cfg = config.price
    assert price_score(100, 100, cfg) == 70
    assert price_score(50, 100, cfg) == pytest.approx(90)
    assert price_score(200, 100, cfg) == pytest.approx(45)
    assert price_score(1, 100, cfg) == 100
    assert price_score(10_000, 100, cfg) == cfg.min_score


@given(st.floats(min_value=1, max_value=1e4), st.floats(min_value=1, max_value=1e4))
def test_cheaper_never_scores_lower(config: ScoringConfig, a: float, b: float) -> None:
    cheap, dear = sorted((a, b))
    assert price_score(cheap, 100, config.price) >= price_score(dear, 100, config.price)


@pytest.mark.parametrize(
    ("changes", "offers", "why"),
    [
        ({"units_per_day": None}, None, "pack size or daily dose unknown"),
        ({"units_per_pack": 2}, None, "implausible"),
        ({}, [], "no fresh in-stock price"),
        ({}, [CurrentPrice("p", "s", 900, True, T0 - 10 * 24 * H)], "no fresh"),
        ({}, [CurrentPrice("p", "s", 900, False, T0)], "no fresh"),
        (
            {},
            [CurrentPrice("p", "a", 900, True, T0), CurrentPrice("p", "b", 2000, True, T0)],
            "disagree",
        ),
    ],
)
def test_cost_per_day_refuses(
    config: ScoringConfig, changes: dict[str, Any], offers: list[CurrentPrice] | None, why: str
) -> None:
    changed = dataclasses.replace(make("p").product, **changes)
    cost, reason = cost_per_day(changed, offers or [], config.price, T0)
    assert cost is None
    assert why in reason


def test_cost_per_day_uses_the_cheapest_fresh_offer(config: ScoringConfig) -> None:
    offers = [CurrentPrice("p", "a", 1200, True, T0), CurrentPrice("p", "b", 1000, True, T0)]
    cost, why = cost_per_day(make("p").product, offers, config.price, T0)
    assert cost == pytest.approx(1000 / 30)
    assert why == "£10.00 / 30 days"


# --- composition --------------------------------------------------------------------


def test_forms(config: ScoringConfig) -> None:
    mg = config.composition.nutrients["magnesium"]
    assert form_score(mg, "Magnesium Citrate", config.composition) == (90, "citrate")
    assert form_score(mg, "citrate + oxide", config.composition)[0] == 65
    assert form_score(mg, "magnesium hydroxide", config.composition)[1].endswith("(unrated)")
    assert form_score(mg, None, config.composition)[0] == config.composition.form_not_stated


@pytest.mark.parametrize(
    ("per_day", "score", "why"),
    [(50, 60, "below"), (100, 100, "within"), (250, 100, "within"), (500, 40, "upper level")],
)
def test_dose(config: ScoringConfig, per_day: float, score: float, why: str) -> None:
    got, reason = dose_score(config.composition.nutrients["magnesium"], per_day)
    assert got == pytest.approx(score)
    assert why in reason


@pytest.mark.parametrize(
    ("per_day", "score", "why"),
    [
        (50, 100, "within 10-50"),
        (75, 90, "within the 100 ug upper level"),
        (100, 80, "within the 100 ug upper level"),
        (150, 50, "above the 100 ug upper level"),
        (1000, 20, "above the 100 ug upper level"),
    ],
)
def test_dose_between_the_band_and_the_upper_level(
    config: ScoringConfig, per_day: float, score: float, why: str
) -> None:
    """vitamin_d: band ends at 50 ug, upper level 100 ug."""
    got, reason = dose_score(config.composition.nutrients["vitamin_d"], per_day)
    assert got == pytest.approx(score)
    assert why in reason


def test_dose_above_the_band_without_an_upper_level(config: ScoringConfig) -> None:
    data = config.composition.nutrients["magnesium"].model_dump()
    nutrient = type(config.composition.nutrients["magnesium"]).model_validate(
        {**data, "upper": None}
    )
    score, why = dose_score(nutrient, 500)
    assert score == pytest.approx(40.0)
    assert why == "above 250 mg a day"


def test_open_ended_dose(config: ScoringConfig) -> None:
    assert dose_score(config.composition.nutrients["vitamin_b12"], 1000) == (
        100,
        "from 2.5 ug a day",
    )


def test_single_nutrient(config: ScoringConfig) -> None:
    score, why = composition_score(
        "magnesium", [Ingredient("magnesium", "glycinate", 200, "mg")], config.composition
    )
    assert score == pytest.approx(0.5 * 85 + 0.5 * 100)
    assert why["dose_why"] == "within 100-250 mg a day"


def test_dose_only_when_forms_not_compared(config: ScoringConfig) -> None:
    data = config.composition.model_dump()
    data["categories"] = {"c": {"rule": "single", "nutrient": "vitamin_c"}}
    cfg = type(config.composition).model_validate(data)
    score, why = composition_score("c", [Ingredient("vitamin_c", "ascorbic", 500, "mg")], cfg)
    assert score == 100
    assert why["form_why"] == "forms not compared"


@pytest.mark.parametrize(
    ("ingredients", "missing"),
    [
        (None, "no confirmed label"),
        ([Ingredient("zinc", None, 10, "mg")], "no magnesium on the label"),
        ([Ingredient("magnesium", None, 10, "g")], "not known in mg"),
    ],
)
def test_composition_missing(
    config: ScoringConfig, ingredients: list[Ingredient] | None, missing: str
) -> None:
    score, why = composition_score("magnesium", ingredients, config.composition)
    assert score is None
    assert missing in str(why["missing"])


def test_no_table_and_children(config: ScoringConfig) -> None:
    assert composition_score("other", [], config.composition)[1]["no_table"] is True
    kids = composition_score("magnesium", [], config.composition, for_children=True)
    assert kids[1]["no_table"] is True


def test_coverage(config: ScoringConfig) -> None:
    label = [
        Ingredient("vitamin_d", None, 10, "ug"),
        Ingredient("vitamin_c", None, 80, "mg"),
        Ingredient("zinc", None, 40, "mg"),  # above the 25 mg upper level
        Ingredient("iron", None, 1, "mg"),  # below 15% of the NRV
    ]
    score, why = composition_score("multivitamins", label, config.composition)
    assert why == {"covered": 3, "of": 6, "above_upper": ["zinc"]}
    assert score == pytest.approx(50 - 15)
    assert composition_score("multivitamins", [], config.composition)[0] is None


# --- certifications -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("certs", "tested", "score", "tier"),
    [
        ((), False, 30, "none"),
        (("GMP",), False, 40, "manufacturing standard only"),
        (("Organic",), False, 55, "certified organic"),
        ((), True, 72, "third-party tested, programme not named"),
        (("USP Verified",), False, 88, "independent product test"),
        (("Informed Sport", "USP Verified", "IFOS"), False, 100, "banned-substance programme"),
    ],
)
def test_certification_tiers(
    config: ScoringConfig, certs: tuple[str, ...], tested: bool, score: float, tier: str
) -> None:
    p = Product("p", "n", "b", "c", "supplement", certifications=certs, third_party_tested=tested)
    got, why = certification_score(p, config.certifications)
    assert got == score
    assert why["tier"] == tier


# --- the engine ---------------------------------------------------------------------


def test_scores_have_breakdowns(config: ScoringConfig) -> None:
    scores = score_catalogue(catalogue(), config, T0)
    s = scores["p0"]
    assert s.overall is not None
    assert s.complete
    assert set(s.breakdown) >= {"satisfaction", "efficacy", "price", "composition", "weights_used"}
    assert sum(s.breakdown["weights_used"].values()) == pytest.approx(1, abs=0.01)  # type: ignore[arg-type]


def test_no_review_evidence_no_score(config: ScoringConfig) -> None:
    items = [*catalogue(), make("silent", stars=(), efficacy=())]
    s = score_catalogue(items, config, T0)["silent"]
    assert s.overall is None
    assert s.breakdown["weights_used"] == {}


def test_missing_label_is_scored_but_incomplete(config: ScoringConfig) -> None:
    items = [*catalogue(), make("nolabel", ingredients=None)]
    scores = score_catalogue(items, config, T0)
    assert scores["nolabel"].overall is not None
    assert scores["nolabel"].missing_required == ("composition",)
    ranking = rank(scores, [i.product for i in items])["magnesium"]
    assert ranking.index("nolabel") == len(ranking) - 1


def test_too_few_priced_products_no_price(config: ScoringConfig) -> None:
    scores = score_catalogue(catalogue(3), config, T0)
    assert scores["p0"].components["price"] is None
    assert scores["p0"].breakdown["price"] == {"missing": "too few priced products"}


def test_unknown_vertical_is_left_unscored(config: ScoringConfig) -> None:
    item = make("x")
    odd = ProductInputs(Product("x", "x", "b", "magnesium", "garden"), item.reviews, item.offers)
    items = [*catalogue(), odd]
    scores = score_catalogue(items, config, T0)
    assert "x" not in scores
    assert scores == score_catalogue(catalogue(), config, T0)  # not in means or medians either
    assert unscorable(items, config) == ["x"]


def test_rank_orders_complete_then_incomplete_then_unscored(config: ScoringConfig) -> None:
    items = [*catalogue(), make("nolabel", ingredients=None), make("silent", stars=(), efficacy=())]
    scores = score_catalogue(items, config, T0)
    ranking = rank(scores, [i.product for i in items])["magnesium"]
    assert ranking[-2:] == ["nolabel", "silent"]
    complete = [scores[p].overall or 0 for p in ranking[:-2]]
    assert complete == sorted(complete, reverse=True)


def test_inputs_hash_tracks_inputs(config: ScoringConfig) -> None:
    a, b = make("p"), make("p", pence=999)
    assert inputs_hash(a, config) == inputs_hash(make("p"), config)
    assert inputs_hash(a, config) != inputs_hash(b, config)


def test_inputs_hash_tracks_the_profile_not_only_its_version(config: ScoringConfig) -> None:
    data = config.model_dump()
    data["composition"]["nutrients"]["magnesium"]["good_to"] = 240.0
    edited = ScoringConfig.model_validate(data)
    assert edited.version == config.version
    assert inputs_hash(make("p"), edited) != inputs_hash(make("p"), config)


def _wide_profile() -> ScoringConfig:
    """The example profile plus a single-nutrient category for every nutrient."""
    data = load_config(EXAMPLE_CONFIG).model_dump()
    categories = data["composition"]["categories"]
    for nutrient in data["composition"]["nutrients"]:
        categories[f"only-{nutrient}"] = {"rule": "single", "nutrient": nutrient}
    return ScoringConfig.model_validate(data)


WIDE = _wide_profile()
NUTRIENTS = sorted(WIDE.composition.nutrients)

products_strategy = st.lists(
    st.tuples(
        st.lists(st.integers(min_value=1, max_value=5), max_size=15),
        st.lists(st.sampled_from([-1, 0, 1]), max_size=15),
        st.one_of(st.none(), st.integers(min_value=100, max_value=10_000)),
        st.one_of(
            st.none(),
            st.lists(
                st.tuples(st.sampled_from(NUTRIENTS), st.floats(min_value=0.1, max_value=5000)),
                min_size=1,
                max_size=6,
            ),
        ),
        st.sampled_from(["multivitamins", *(f"only-{n}" for n in NUTRIENTS)]),
    ),
    min_size=1,
    max_size=12,
)


@settings(max_examples=80, deadline=None)
@given(products_strategy)
def test_scores_are_bounded_and_deterministic(
    raw: list[tuple[list[int], list[int], int | None, list[tuple[str, float]] | None, str]],
) -> None:
    items = [
        make(
            f"p{i}",
            category=category,
            stars=tuple(stars),
            efficacy=tuple(eff),
            pence=pence,
            ingredients=None
            if label is None
            else tuple(
                Ingredient(n, None, dose, WIDE.composition.nutrients[n].unit) for n, dose in label
            ),
        )
        for i, (stars, eff, pence, label, category) in enumerate(raw)
    ]
    first = score_catalogue(items, WIDE, T0)
    assert first == score_catalogue(list(reversed(items)), WIDE, T0)
    for s in first.values():
        for value in [s.overall, *s.components.values()]:
            assert value is None or 0 <= value <= 100
