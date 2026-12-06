"""LLM-written product summaries, checked by deterministic rules before publishing.

Summaries are keyed to a hash of their facts, so only products whose facts changed are
rewritten.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from scorewright.domain import Product, Review, Score
from scorewright.llm.client import JSON, Budget, LLMClient
from scorewright.llm.errors import LLMError
from scorewright.storage import repository as repo
from scorewright.storage.db import snapshot, transaction
from scorewright.timeutil import to_iso

MAX_REVIEW_EXCERPTS = 12
MAX_CONSECUTIVE_FAILURES = 3

SYSTEM_PROMPT = (
    "You write short, factual product summaries for a UK comparison site, in British "
    "English. Use only the facts given. Do not mention scores, ratings out of 100, or "
    "rankings. Do not claim that a product prevents, treats or cures anything. Do not use "
    "any number that is not in the facts."
)

Item = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)]


class SummaryOut(BaseModel):
    """The answer's shape, also sent to the model as a JSON schema."""

    model_config = ConfigDict(extra="forbid")

    summary: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=120, max_length=900)
    ]
    pros: list[Item] = Field(min_length=2, max_length=5)
    cons: list[Item] = Field(min_length=1, max_length=5)
    best_for: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=200)
    ]


SCHEMA: JSON = SummaryOut.model_json_schema()

# stems, so "rankings", "preventing" and "healing" match too
_SCORE_TALK = re.compile(
    r"\b\d{1,3}\s*/\s*100\b|\bscor(?:e|es|ed|ing)\b|\brank\w*|\brat(?:ed|ing|ings)\b", re.I
)
_HEALTH_CLAIM = re.compile(r"\b(?:cur(?:e|es|ed|ing)|treat\w*|prevent\w*|heal\w*|remed\w*)\b", re.I)
_NUMBER = re.compile(r"(?<![\w.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


def facts_for(product: Product, score: Score, reviews: list[Review]) -> JSON:
    """What the model may use: no scores, and no prices (they change daily; every change
    would be a paid rewrite)."""
    tags = Counter(r.efficacy for r in reviews if r.efficacy is not None)
    effects = Counter(r.side_effect for r in reviews if r.side_effect not in (None, "none"))
    return {
        "name": product.name,
        "brand": product.brand,
        "category": product.category,
        "units_per_pack": product.units_per_pack,
        "units_per_day": product.units_per_day,
        "label": None
        if product.ingredients is None
        else [
            {"nutrient": i.nutrient, "form": i.compound, "per_day": i.per_day, "unit": i.unit}
            for i in product.ingredients
        ],
        "certifications": list(product.certifications),
        "third_party_tested": product.third_party_tested,
        "composition_notes": {
            k: v
            for k, v in score.breakdown.get("composition", {}).items()
            if k in ("form_why", "dose_why", "covered", "of", "above_upper", "missing")
        },
        "reviews": {
            "count": len(reviews),
            "say_it_works": tags.get(1, 0),
            "mixed": tags.get(0, 0),
            "say_no_effect": tags.get(-1, 0),
            "side_effects_reported": dict(sorted(effects.items())),
            "excerpts": [r.body for r in reviews if r.body][:MAX_REVIEW_EXCERPTS],
        },
    }


def current_facts(conn: sqlite3.Connection, product_id: str | None = None) -> dict[str, JSON]:
    """Facts of every product with an overall score."""
    scores = repo.scores(conn, product_id)
    reviews = repo.reviews_by_product(conn, product_id)
    products = repo.list_products(conn, product_id)
    out = {}
    for product in products:
        score = scores.get(product.id)
        if score is not None and score.score.overall is not None:
            out[product.id] = facts_for(product, score.score, reviews.get(product.id, []))
    return out


def publishable(
    conn: sqlite3.Connection, product_id: str | None = None
) -> dict[str, repo.StoredSummary]:
    """Approved summaries whose facts are still current. Call inside snapshot()."""
    current = {pid: facts_hash(f) for pid, f in current_facts(conn, product_id).items()}
    return {
        pid: s
        for pid, s in repo.summaries(conn, product_id).items()
        if s.status == "approved" and current.get(pid) == s.inputs_sha256
    }


def facts_hash(facts: JSON) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode("utf-8")).hexdigest()


def build_prompt(facts: JSON) -> str:
    return (
        "Write the summary, pros, cons and who it is best for, from these facts only.\n\n"
        f"FACTS:\n{json.dumps(facts, indent=2, sort_keys=True, ensure_ascii=False)}"
    )


def quality_issues(out: SummaryOut, facts: JSON) -> list[str]:
    """An empty list means the text may be published."""
    texts = [out.summary, *out.pros, *out.cons, out.best_for]
    joined = " ".join(texts)
    issues = []
    if _SCORE_TALK.search(joined):
        issues.append("mentions scores or rankings")
    if claim := _HEALTH_CLAIM.search(joined):
        issues.append(f"health claim: {claim.group(0)!r}")
    # numbers in review excerpts are opinions, not facts
    allowed = _numbers(json.dumps(_without_excerpts(facts), ensure_ascii=False))
    invented = sorted(n for n in _numbers(joined) if n not in allowed)
    if invented:
        issues.append(f"numbers not in the facts: {', '.join(invented)}")
    if len({t.lower() for t in out.pros}) < len(out.pros):
        issues.append("repeated pros")
    return issues


def _without_excerpts(facts: JSON) -> JSON:
    reviews = facts.get("reviews") or {}
    return {**facts, "reviews": {k: v for k, v in reviews.items() if k != "excerpts"}}


def _numbers(text: str) -> set[str]:
    """Normalised so 1,000, 1000 and 1000.0 compare equal (en-GB thousands separator)."""
    return {f"{float(raw.replace(',', '')):g}" for raw in _NUMBER.findall(text)}


@dataclass
class SummaryReport:
    approved: int = 0
    rejected: int = 0
    unchanged: int = 0
    stopped: str | None = None
    failures: list[str] = field(default_factory=list)


def write_summaries(
    conn: sqlite3.Connection,
    client: LLMClient,
    budget: Budget,
    now: datetime,
) -> SummaryReport:
    """Write the summary of every scored product whose facts changed, one transaction per
    product, so work done before a failure is kept."""
    report = SummaryReport()
    with snapshot(conn):
        stored = repo.summaries(conn)
        current = current_facts(conn)
    consecutive = 0
    for product_id, facts in current.items():
        digest = facts_hash(facts)
        if product_id in stored and stored[product_id].inputs_sha256 == digest:
            report.unchanged += 1
            continue
        try:
            budget.check()
            completion = client.complete(build_prompt(facts), system=SYSTEM_PROMPT, schema=SCHEMA)
            budget.charge(completion)
            out = SummaryOut.model_validate(completion.data)
            why = None
        except LLMError as exc:
            if exc.fatal:
                report.stopped = f"{type(exc).__name__}: {exc}"
                break
            why = f"{type(exc).__name__}: {exc}"
        except ValidationError as exc:
            why = f"answer out of shape ({exc.error_count()} errors)"
        if why is not None:
            report.failures.append(f"{product_id}: {why}")
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                report.stopped = f"{consecutive} failures in a row"
                break
            continue
        consecutive = 0
        issues = quality_issues(out, facts)
        with transaction(conn):
            repo.save_summary(
                conn,
                repo.StoredSummary(
                    product_id=product_id,
                    inputs_sha256=digest,
                    status="rejected" if issues else "approved",
                    summary=out.summary,
                    pros=out.pros,
                    cons=out.cons,
                    best_for=out.best_for,
                    issues=issues,
                    model=completion.model,
                ),
                to_iso(now),
            )
        if issues:
            report.rejected += 1
        else:
            report.approved += 1
    return report
