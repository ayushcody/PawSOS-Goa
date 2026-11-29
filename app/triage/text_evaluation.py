"""Score free-text understanding: the keyword rules alone, and Claude with the rules as fallback.

    .venv/bin/python -m app.triage.text_evaluation

Reads eval/text/phrases.csv (text, expected intent), asks the real model once per phrase, and
prints both scores and every disagreement. Calls the Anthropic API (a fraction of a cent).
The Hindi, Marathi and Konkani phrases were written by the team, not by native speakers:
a fluent reader should check them, as with docs/TRANSLATIONS.md.
"""

from __future__ import annotations

import asyncio
import csv
from collections import Counter
from pathlib import Path

from app.cases import bites

PHRASES = Path(__file__).resolve().parents[2] / "eval" / "text" / "phrases.csv"
# What the conversation does for each expected intent, so rules and model are scored alike.
EXPECTED_ACTION = {
    "bite_person": "person", "bite_animal": "animal", "bite_unclear": "unclear",
    "animal_emergency": "emergency", "greeting": "greeting", "other": "other",
}


def rules_action(text: str) -> str:
    """What the keyword rules alone make of the words (the behaviour before Claude read them)."""
    kind = bites.bite_kind(text)
    if kind is not None:
        return kind
    return "greeting" if text.lower().strip(" .!।") in {"hi", "hello", "hey", "namaskar", "namaste"} else "other"


def score(rows: list[dict], actions: list[str]) -> tuple[int, int, int]:
    """(right, total, dangerous misses).

    A dangerous miss is a bite to a person answered with neither first aid nor the question
    "who was bitten?" (which leads to first aid). "unclear" on a person bite is safe, only slower.
    """
    right = sum(EXPECTED_ACTION[r["expected"]] == a for r, a in zip(rows, actions, strict=True))
    missed = sum(r["expected"] == "bite_person" and a not in ("person", "unclear")
                 for r, a in zip(rows, actions, strict=True))
    return right, len(rows), missed


async def _model_actions(rows: list[dict]) -> list[str]:
    from app.triage.text import get_reader, interpret

    reader = get_reader()
    if reader is None:
        raise SystemExit("No reader: set ANTHROPIC_API_KEY (and TEXT_UNDERSTANDING=claude) in .env.")
    out = []
    for r in rows:
        decision = interpret(bites.bite_kind(r["text"]), await reader.read(r["text"]))
        out.append(rules_action(r["text"]) if decision == "rules" else decision)
    return out


def main(argv: list[str] | None = None) -> int:
    import sys

    args = sys.argv[1:] if argv is None else argv
    path = Path(args[0]) if args else PHRASES
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    rules = [rules_action(r["text"]) for r in rows]
    model = asyncio.run(_model_actions(rows))
    for name, actions in (("Keyword rules alone", rules), ("Claude, rules as fallback", model)):
        right, total, missed = score(rows, actions)
        print(f"{name:28} {right}/{total} right ({100 * right / total:.0f}%), dangerous misses: {missed}")
    print("\nBy language (Claude):", dict(Counter(r["language"] for r, a in zip(rows, model, strict=True)
                                              if EXPECTED_ACTION[r["expected"]] == a)))
    print("\nDisagreements with the expected answer:")
    for r, a_rules, a_model in zip(rows, rules, model, strict=True):
        want = EXPECTED_ACTION[r["expected"]]
        if a_rules != want or a_model != want:
            print(f"  [{r['language']}] {r['text'][:60]!r}: expected {want}, rules {a_rules}, Claude {a_model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
