"""Settings from SCOREWRIGHT_* environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

PREFIX = "SCOREWRIGHT_"


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    scoring_config: Path
    api_key: str | None
    llm_model: str
    llm_max_calls: int
    llm_max_cost_usd: float | None
    trusted_sources: frozenset[str]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "scorewright.db"

    @property
    def history_path(self) -> Path:
        return self.data_dir / "history.db"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "export"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "job.lock"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def get(name: str, default: str) -> str:
            return env.get(PREFIX + name, default).strip() or default

        max_calls = get("LLM_MAX_CALLS", "200")
        if not max_calls.isdigit():
            raise ValueError(f"{PREFIX}LLM_MAX_CALLS must be a whole number, got {max_calls!r}")
        max_cost = get("LLM_MAX_COST_USD", "")
        try:
            cost = float(max_cost) if max_cost else None
        except ValueError:
            raise ValueError(
                f"{PREFIX}LLM_MAX_COST_USD must be a number, got {max_cost!r}"
            ) from None
        if cost is not None and not cost > 0:
            raise ValueError(f"{PREFIX}LLM_MAX_COST_USD must be above 0, got {max_cost!r}")
        return cls(
            data_dir=Path(get("DATA_DIR", "var")),
            scoring_config=Path(get("SCORING_CONFIG", "examples/scoring.yaml")),
            api_key=get("API_KEY", "") or None,
            llm_model=get("LLM_MODEL", "claude-opus-5-5"),
            llm_max_calls=int(max_calls),
            llm_max_cost_usd=cost,
            trusted_sources=frozenset(
                s.strip() for s in get("TRUSTED_SOURCES", "").split(",") if s.strip()
            ),
        )
