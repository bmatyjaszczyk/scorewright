"""Shared test data."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scorewright import demo
from scorewright.intake.schema import Batch
from scorewright.llm.client import JSON, Completion
from scorewright.settings import Settings
from scorewright.timeutil import utcnow

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT / "examples" / "scoring.yaml"
T0 = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
CATALOGUE = json.loads((ROOT / "examples" / "catalogue.json").read_text())
LABEL = [{"nutrient": "magnesium", "compound": "citrate", "per_day": 200, "unit": "mg"}]


def product(pid: str = "p1", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": pid,
        "name": f"Product {pid}",
        "brand": "Brand",
        "category": "magnesium",
        "vertical": "supplement",
        "units_per_pack": 60,
        "units_per_day": 2,
    }
    return {**base, **overrides}


def price(
    pid: str = "p1", at: datetime = T0, value: str | None = "10.00", seller: str = "shop"
) -> dict[str, Any]:
    return {
        "product_id": pid,
        "seller": seller,
        "observed_at": at.isoformat(),
        "price": value,
        "in_stock": value is not None,
    }


def review(pid: str = "p1", rid: str = "r1", stars: float = 5, **extra: Any) -> dict[str, Any]:
    return {
        "product_id": pid,
        "source": "marketplace",
        "source_review_id": rid,
        "stars": stars,
        **extra,
    }


def batch(batch_id: str = "b1", **parts: Any) -> Batch:
    return Batch.model_validate(
        {"batch_id": batch_id, "source": "feed", "submitted_at": T0.isoformat(), **parts}
    )


def demo_batch() -> dict[str, Any]:
    return demo.batches(CATALOGUE, utcnow())[0].model_dump(mode="json")


def settings_for(tmp_path: Path, **overrides: str) -> Settings:
    return Settings.from_env(
        {
            "SCOREWRIGHT_DATA_DIR": str(tmp_path / "var"),
            "SCOREWRIGHT_SCORING_CONFIG": str(EXAMPLE_CONFIG),
            **overrides,
        }
    )


@dataclass
class FakeClient:
    """Answers from a function of the prompt."""

    answer: Callable[[str], JSON]
    model: str = "fake-model"
    prompts: list[str] = field(default_factory=list)

    def complete(self, prompt: str, *, system: str, schema: JSON) -> Completion:
        self.prompts.append(prompt)
        return Completion(self.answer(prompt), self.model, 0.0)
