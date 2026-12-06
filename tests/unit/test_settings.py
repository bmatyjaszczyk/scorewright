from __future__ import annotations

import pytest

from scorewright.settings import Settings


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"SCOREWRIGHT_LLM_MAX_CALLS": "many"}, "whole number"),
        ({"SCOREWRIGHT_LLM_MAX_COST_USD": "lots"}, "a number"),
        ({"SCOREWRIGHT_LLM_MAX_COST_USD": "0"}, "above 0"),
    ],
)
def test_bad_values_are_refused(env: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Settings.from_env(env)


def test_values_are_parsed() -> None:
    s = Settings.from_env(
        {"SCOREWRIGHT_LLM_MAX_COST_USD": "2.5", "SCOREWRIGHT_TRUSTED_SOURCES": "a, b,,"}
    )
    assert s.llm_max_cost_usd == 2.5
    assert s.trusted_sources == frozenset({"a", "b"})
    assert Settings.from_env({"SCOREWRIGHT_API_KEY": "  "}).api_key is None
