"""LLM client, error classification, budget and the quality gate."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from scorewright.domain import Ingredient, Product, Review, Score
from scorewright.llm import errors
from scorewright.llm.client import Budget, ClaudeCLIClient, Completion
from scorewright.llm.offline import OfflineClient
from scorewright.llm.summaries import (
    SCHEMA,
    SummaryOut,
    build_prompt,
    facts_for,
    quality_issues,
)

# --- classification -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "status", "kind"),
    [
        ("Not logged in", None, errors.AuthError),
        ("", 401, errors.AuthError),
        ("There's an issue with the selected model", None, errors.ModelUnavailableError),
        ("rate_limit_error: usage limit reached", 429, errors.UsageLimitError),
        ("rate limit exceeded", None, errors.RateLimitedError),
        ("", 429, errors.RateLimitedError),
        ("Prompt is too long", None, errors.RequestRejectedError),
        ("", 529, errors.OverloadedError),
        ("Request timed out", None, errors.LLMTimeoutError),
        ("bad schema", 400, errors.RequestRejectedError),
        ("???", None, errors.BadOutputError),
    ],
)
def test_classify_failure(message: str, status: int | None, kind: type[errors.LLMError]) -> None:
    assert type(errors.classify_failure(message, status)) is kind


def test_fatal_and_retryable_do_not_overlap() -> None:
    kinds = [
        c for c in vars(errors).values() if isinstance(c, type) and issubclass(c, errors.LLMError)
    ]
    assert not [k for k in kinds if k.fatal and k.retryable]


# --- the CLI client -----------------------------------------------------------------

Run = Callable[..., subprocess.CompletedProcess[bytes]]


def cli(payload: dict[str, Any] | str, returncode: int = 0, stderr: str = "") -> Run:
    out = payload if isinstance(payload, str) else json.dumps(payload)

    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, returncode, out.encode(), stderr.encode())

    return run


def client(run: Run, **kwargs: Any) -> ClaudeCLIClient:
    return ClaudeCLIClient(
        model="claude-opus-5-5", binary="true", run=run, sleep=lambda _: None, **kwargs
    )


OK = {
    "result": "",
    "structured_output": {"a": 1},
    "modelUsage": {"claude-opus-5-5": {}},
    "total_cost_usd": 0.02,
}


def test_structured_answer() -> None:
    got = client(cli(OK)).complete("p", system="s", schema={})
    assert got == Completion({"a": 1}, "claude-opus-5-5", 0.02)


def test_command_line_is_locked_down() -> None:
    seen: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append(cmd)
        assert "ANTHROPIC_API_KEY" not in kwargs["env"]
        return cli(OK)(cmd)

    client(run).complete("p", system="s", schema={"type": "object"})
    cmd = seen[0]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == {"type": "object"}


@pytest.mark.parametrize(
    ("run", "kind"),
    [
        (cli({"is_error": True, "result": "Not logged in"}, 1), errors.AuthError),
        (cli("not json", 1, "Prompt is too long"), errors.RequestRejectedError),
        (cli("[1, 2]"), errors.BadOutputError),
        (cli({**OK, "modelUsage": {"claude-haiku-4": {}}}), errors.ModelUnavailableError),
    ],
)
def test_failures_are_typed(run: Run, kind: type[errors.LLMError]) -> None:
    with pytest.raises(kind):
        client(run).complete("p", system="s", schema={})


def test_retries_then_succeeds() -> None:
    answers = [cli({"is_error": True, "api_error_status": 529}, 1), cli(OK)]
    waits: list[float] = []

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return answers.pop(0)(cmd, **kwargs)

    c = ClaudeCLIClient(model="claude-opus-5-5", binary="true", run=run, sleep=waits.append)
    assert c.complete("p", system="s", schema={}).data == {"a": 1}
    assert waits == [10.0]


def test_gives_up_after_the_last_retry() -> None:
    with pytest.raises(errors.OverloadedError):
        client(cli({"is_error": True, "api_error_status": 529}, 1)).complete(
            "p", system="s", schema={}
        )


def test_missing_structured_output_raises() -> None:
    with pytest.raises(errors.BadOutputError, match="no structured output"):
        client(cli({**OK, "structured_output": None})).complete("p", system="s", schema={})


def test_timeout() -> None:
    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(errors.LLMTimeoutError):
        client(run, retries=1).complete("p", system="s", schema={})


def test_missing_binary() -> None:
    c = ClaudeCLIClient(model="m", binary="definitely-not-installed-xyz")
    with pytest.raises(errors.NotInstalledError):
        c.complete("p", system="s", schema={})


def test_budget() -> None:
    budget = Budget(max_calls=2, max_cost_usd=0.05)
    budget.check()
    budget.charge(Completion({}, "m", 0.03))
    budget.check()
    budget.charge(Completion({}, "m", 0.03))
    with pytest.raises(errors.BudgetExceededError, match="call budget"):
        budget.check()
    with pytest.raises(errors.BudgetExceededError, match="cost budget"):
        Budget(max_calls=10, max_cost_usd=0.01, cost_usd=0.02).check()


# --- facts and the quality gate -----------------------------------------------------

PRODUCT = Product(
    id="p1",
    name="Magnesium 60",
    brand="Brand",
    category="magnesium",
    vertical="supplement",
    units_per_pack=60,
    units_per_day=2,
    certifications=("Informed Sport",),
    ingredients=(Ingredient("magnesium", "citrate", 200, "mg"),),
)
SCORE = Score(
    overall=81.0,
    components={"composition": 95.0},
    breakdown={
        "composition": {"dose_why": "within 100-250 mg a day", "dose": 100.0},
        "price": {"from": "£12.99 / 30 days"},
    },
    profile_version=1,
)
REVIEWS = [
    Review("p1", "m", 5, 1, "none", "Helped my cramps. I take 5000 mg."),
    Review("p1", "m", 2, -1, "mild", "Upset stomach."),
]


def answer(**overrides: Any) -> SummaryOut:
    base = {
        "summary": "Brand Magnesium 60 gives 200 mg of magnesium a day as citrate, within the "
        "usual range. One reviewer says it helped with cramps, another reports a mild upset.",
        "pros": ["200 mg of magnesium citrate a day", "Informed Sport certified"],
        "cons": ["One reviewer reports a mild stomach upset"],
        "best_for": "Adults who want a tested citrate form",
    }
    return SummaryOut.model_validate({**base, **overrides})


def test_facts_leave_scores_and_prices_out() -> None:
    facts = facts_for(PRODUCT, SCORE, REVIEWS)
    text = json.dumps(facts)
    assert "81" not in text
    assert "overall" not in text
    assert "12.99" not in text
    assert facts["reviews"]["say_it_works"] == 1
    assert facts["reviews"]["side_effects_reported"] == {"mild": 1}
    assert "FACTS:" in build_prompt(facts)


def test_a_factual_answer_passes() -> None:
    assert quality_issues(answer(), facts_for(PRODUCT, SCORE, REVIEWS)) == []


@pytest.mark.parametrize(
    ("overrides", "issue"),
    [
        ({"best_for": "Rated 81/100 by our engine"}, "mentions scores"),
        ({"best_for": "Buyers who want the top-ranked option"}, "mentions scores"),
        ({"best_for": "Buyers who follow the rankings"}, "mentions scores"),
        ({"best_for": "Anyone after the product that ranks first"}, "mentions scores"),
        ({"best_for": "Buyers who trust highly rated products"}, "mentions scores"),
        ({"cons": ["It does not cure insomnia"]}, "health claim"),
        ({"cons": ["Not proven at preventing cramps"]}, "health claim"),
        ({"best_for": "People who are treating insomnia"}, "health claim"),
        ({"cons": ["No healing effect reported"]}, "health claim"),
        ({"best_for": "A remedy for adults who sleep badly"}, "health claim"),
        ({"pros": ["400 mg a day", "Informed Sport certified"]}, "numbers not in the facts: 400"),
        # only in a review excerpt
        ({"pros": ["5000 mg a day", "Informed Sport certified"]}, "numbers not in the facts: 5000"),
        ({"pros": ["Tested product", "tested product"]}, "repeated pros"),
    ],
)
def test_the_gate_rejects(overrides: dict[str, Any], issue: str) -> None:
    issues = quality_issues(answer(**overrides), facts_for(PRODUCT, SCORE, REVIEWS))
    assert any(issue in i for i in issues), issues


def test_numbers_compare_by_value() -> None:
    facts = {"amount": 1000, "label": "£12.99"}
    ok = answer(pros=["Gives 1,000 units", "Costs £12.99"], summary="x" * 120)
    assert quality_issues(ok, facts) == []


def test_offline_client_passes_its_own_gate() -> None:
    facts = facts_for(PRODUCT, SCORE, REVIEWS)
    got = OfflineClient().complete(build_prompt(facts), system="", schema=SCHEMA)
    assert quality_issues(SummaryOut.model_validate(got.data), facts) == []


def test_offline_client_describes_a_multi_nutrient_label() -> None:
    multi = replace(
        PRODUCT,
        category="multivitamins",
        ingredients=tuple(
            Ingredient(n, None, 10, "ug") for n in ("vitamin_d", "vitamin_b12", "zinc", "iodine")
        ),
    )
    facts = facts_for(multi, SCORE, REVIEWS[:1])
    got = SummaryOut.model_validate(
        OfflineClient().complete(build_prompt(facts), system="", schema=SCHEMA).data
    )
    assert got.pros[0] == "Label lists vitamin D, vitamin B12, zinc and more"
    assert quality_issues(got, facts) == []


def test_offline_client_needs_the_facts() -> None:
    with pytest.raises(ValueError, match="facts"):
        OfflineClient().complete("hello", system="", schema=SCHEMA)
