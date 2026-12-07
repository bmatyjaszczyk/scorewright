"""A template-based stand-in for the LLM, for the demo and for runs without an account.

Its output goes through the same validation and quality gate as a model's.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from scorewright.llm.client import JSON, Completion

_FACTS = re.compile(r"FACTS:\n(\{.*\})\s*$", re.DOTALL)


@dataclass(frozen=True, slots=True)
class OfflineClient:
    model: str = "offline-template"

    def complete(self, prompt: str, *, system: str, schema: JSON) -> Completion:
        match = _FACTS.search(prompt)
        if match is None:
            raise ValueError("prompt does not contain the facts block")
        return Completion(write(json.loads(match[1])), self.model, 0.0)


def write(facts: JSON) -> JSON:
    reviews = facts["reviews"]
    label = facts.get("label") or []
    notes = facts.get("composition_notes") or {}
    name = f"{facts['brand']} {facts['name']}"
    category = facts["category"].replace("-", " ")
    works, total = reviews["say_it_works"], reviews["count"]

    pros = []
    if len(label) == 1:
        only = label[0]
        form = f" as {only['form']}" if only.get("form") else ""
        amount = f"{only['per_day']:g} {_unit(only['unit'])}" if only.get("per_day") else "some"
        pros.append(f"Gives {amount} of {_nutrient(only['nutrient'])} a day{form}")
    elif label:
        names = [_nutrient(i["nutrient"]) for i in label]
        listed = ", ".join(names[:3]) + (" and more" if len(names) > 3 else "")
        pros.append(f"Label lists {listed}")
        if notes.get("covered") and notes.get("of"):
            pros.append(f"Covers {notes['covered']} of {notes['of']} reference nutrients")
    if facts.get("certifications"):
        pros.append(f"Certified: {', '.join(facts['certifications'])}")
    if works:
        pros.append(f"{works} of {total} reviewers say it works for them")
    while len(pros) < 2:
        pros.append(f"Sold by {facts['brand']}")

    cons = []
    effects = reviews["side_effects_reported"]
    if effects:
        cons.append(
            "Some reviewers report side effects ("
            + ", ".join(f"{n} {kind}" for kind, n in effects.items())
            + ")"
        )
    if reviews["say_no_effect"]:
        cons.append(_count(reviews["say_no_effect"], "reviewer") + " noticed no effect")
    if not label:
        cons.append("No confirmed label, so the dose cannot be checked")
    if not cons:
        cons.append("Few downsides stand out in the reviews so far")

    sentences = [
        f"{name} is listed under {category}.",
        "Its label has been checked." if label else "Its label has not been confirmed.",
    ]
    if facts.get("units_per_pack") and facts.get("units_per_day"):
        sentences.append(
            f"A pack holds {facts['units_per_pack']} units, taken {facts['units_per_day']:g} a day."
        )
    sentences.append(f"Of {total} reviews on record, {works} say it works for them.")
    if facts.get("third_party_tested"):
        sentences.append("The brand says it is tested by an independent laboratory.")
    if effects:
        sentences.append("Some reviewers mention side effects.")
    return {
        "summary": " ".join(sentences),
        "pros": pros,
        "cons": cons,
        "best_for": f"Buyers comparing {category} on the evidence",
    }


def _nutrient(key: str) -> str:
    """vitamin_b12 -> vitamin B12"""
    head, _, tail = key.partition("_")
    return f"{head} {tail.upper()}" if head == "vitamin" and tail else key.replace("_", " ")


def _unit(unit: str) -> str:
    return "\N{MICRO SIGN}g" if unit == "ug" else unit


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")
