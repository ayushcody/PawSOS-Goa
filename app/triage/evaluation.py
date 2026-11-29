"""Measure photo triage: how often it is right, how often it agrees with itself, what it costs.

    .venv/bin/python -m app.triage.evaluation                        # every labelled photo, 3 runs each
    .venv/bin/python -m app.triage.evaluation --runs 5 --effort low,medium,high

It runs the production triager (same prompt, schema and model as live cases) over the photos
listed in eval/triage/labels.csv, several times each, and writes a report to eval/triage/results/.
This calls the real Anthropic API and costs money (cents for a few dozen photos on Claude
Haiku 5.5); the tests never run it (tests/test_triage_evaluation.py uses a fake triager).

What it reports, per effort level:
- species accuracy, against the label
- urgency: exact agreement, within one level, and UNDER-triage (the model said less urgent than
  the label: the error that delays a rescue) separately from over-triage
- consistency: for each photo, do repeated runs give the same urgency?
- failures: runs with no usable answer (the case would go to a person)
- speed and cost

The labels are people's judgements, ideally a vet's; the report says who labelled each photo.
Without trustworthy labels, only the consistency, failure, speed and cost figures mean anything.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import statistics
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

URGENCY_ORDER = ["low", "medium", "high", "critical"]
SPECIES = {"dog", "cat", "cow", "bird", "monkey", "snake", "other", "unclear"}
# Claude Haiku 5.5, prompts up to 100K tokens (US dollars per million tokens).
PRICE_PER_MTOK = {"claude-haiku-5-5": (0.10, 0.50)}

ROOT = Path(__file__).resolve().parents[2] / "eval" / "triage"


@dataclass
class Label:
    file: str
    animal_visible: bool
    species: str | None       # None: the labeller did not say
    urgency: str | None
    labelled_by: str = ""
    notes: str = ""


@dataclass
class Run:
    file: str
    effort: str
    ok: bool
    seconds: float
    species: str | None = None
    urgency: str | None = None
    animal_visible: bool | None = None
    first_aid: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    error: str = ""


def read_labels(path: Path) -> list[Label]:
    """labels.csv: file, animal_visible, species, urgency, labelled_by, notes. Bad rows are refused."""
    labels = []
    with path.open(newline="", encoding="utf-8") as f:
        for line, row in enumerate(csv.DictReader(f), start=2):
            name = (row.get("file") or "").strip()
            if not name or name.startswith("#"):
                continue
            visible = (row.get("animal_visible") or "yes").strip().lower()
            species = (row.get("species") or "").strip().lower() or None
            urgency = (row.get("urgency") or "").strip().lower() or None
            if visible not in {"yes", "no"}:
                raise ValueError(f"{path.name} line {line}: animal_visible must be yes or no")
            if species is not None and species not in SPECIES:
                raise ValueError(f"{path.name} line {line}: unknown species {species!r}")
            if urgency is not None and urgency not in URGENCY_ORDER:
                raise ValueError(f"{path.name} line {line}: urgency must be one of {URGENCY_ORDER}")
            labels.append(Label(name, visible == "yes", species, urgency,
                                (row.get("labelled_by") or "").strip(), (row.get("notes") or "").strip()))
    return labels


def _pct(part: int, whole: int) -> float | None:
    return None if whole == 0 else round(100 * part / whole, 1)


def summarise(runs: list[Run], labels: list[Label], model: str = "claude-haiku-5-5") -> dict:
    """The figures for one effort level. Pure: no network, so it is tested directly."""
    by_file = {label.file: label for label in labels}
    done = [r for r in runs if r.ok]

    # Accuracy, run by run, against the labels that say something.
    species_scored = [r for r in done if by_file[r.file].species not in (None, "unclear")]
    species_right = sum(r.species == by_file[r.file].species for r in species_scored)
    urgency_scored = [r for r in done if by_file[r.file].urgency and r.urgency]
    gap = [URGENCY_ORDER.index(r.urgency) - URGENCY_ORDER.index(by_file[r.file].urgency) for r in urgency_scored]
    visible_right = sum(r.animal_visible == by_file[r.file].animal_visible for r in done)

    # Consistency: does the same photo get the same urgency every time?
    per_photo: dict[str, list[str]] = {}
    for r in done:
        if r.urgency:
            per_photo.setdefault(r.file, []).append(r.urgency)
    repeated = {f: u for f, u in per_photo.items() if len(u) >= 2}
    identical = sum(len(set(u)) == 1 for u in repeated.values())
    agreement = [Counter(u).most_common(1)[0][1] / len(u) for u in repeated.values()]

    seconds = sorted(r.seconds for r in done)
    price_in, price_out = PRICE_PER_MTOK.get(model, (None, None))
    tokens_in = sum(r.input_tokens for r in done)
    tokens_out = sum(r.output_tokens for r in done)
    cost = None if price_in is None else (tokens_in * price_in + tokens_out * price_out) / 1_000_000
    return {
        "runs": len(runs),
        "failed_runs": len(runs) - len(done),
        "failure_pct": _pct(len(runs) - len(done), len(runs)),
        "species_accuracy_pct": _pct(species_right, len(species_scored)),
        "species_scored_runs": len(species_scored),
        "urgency_exact_pct": _pct(sum(g == 0 for g in gap), len(gap)),
        "urgency_within_one_pct": _pct(sum(abs(g) <= 1 for g in gap), len(gap)),
        "under_triage_pct": _pct(sum(g < 0 for g in gap), len(gap)),
        "over_triage_pct": _pct(sum(g > 0 for g in gap), len(gap)),
        "urgency_scored_runs": len(gap),
        "animal_visible_accuracy_pct": _pct(visible_right, len(done)),
        "photos_with_identical_urgency_pct": _pct(identical, len(repeated)),
        "mean_run_agreement_pct": None if not agreement else round(100 * statistics.mean(agreement), 1),
        "photos_checked_for_consistency": len(repeated),
        "seconds_p50": None if not seconds else round(statistics.median(seconds), 2),
        "seconds_p90": None if not seconds else round(seconds[min(len(seconds) - 1, int(0.9 * len(seconds)))], 2),
        "cost_usd": None if cost is None else round(cost, 5),
        "cost_per_photo_usd": None if cost is None or not done else round(cost / len(done), 6),
    }


async def _run_one(triager, image: bytes, file: str, effort: str) -> Run:
    from app.triage.service import TriageUnavailable

    started = time.perf_counter()
    try:
        result = await triager.triage(image)
    except TriageUnavailable as error:
        return Run(file, effort, ok=False, seconds=time.perf_counter() - started, error=str(error))
    usage = getattr(triager, "last_usage", None) or (0, 0)
    return Run(file, effort, ok=True, seconds=time.perf_counter() - started,
               species=result.species, urgency=result.urgency, animal_visible=result.animal_visible,
               first_aid=list(result.first_aid), input_tokens=usage[0], output_tokens=usage[1])


async def evaluate(triager_for, labels: list[Label], photos: Path, efforts: list[str], runs: int) -> list[Run]:
    """Every photo, `runs` times, at each effort. One call at a time, to stay inside rate limits."""
    out = []
    for effort in efforts:
        triager = triager_for(effort)
        for label in labels:
            image = (photos / label.file).read_bytes()
            for _ in range(runs):
                out.append(await _run_one(triager, image, label.file, effort))
    return out


def report(results: dict[str, dict], labels: list[Label], model: str, runs: int) -> str:
    """A short Markdown report, one column per effort level."""
    rows = [
        ("Runs (failed)", lambda s: f"{s['runs']} ({s['failed_runs']})"),
        ("Species accuracy", lambda s: _fmt(s["species_accuracy_pct"], s["species_scored_runs"])),
        ("Urgency exact", lambda s: _fmt(s["urgency_exact_pct"], s["urgency_scored_runs"])),
        ("Urgency within one level", lambda s: _fmt(s["urgency_within_one_pct"], s["urgency_scored_runs"])),
        ("**Under-triage** (said less urgent)", lambda s: _fmt(s["under_triage_pct"], s["urgency_scored_runs"])),
        ("Over-triage (said more urgent)", lambda s: _fmt(s["over_triage_pct"], s["urgency_scored_runs"])),
        ("Animal visible: correct", lambda s: _fmt(s["animal_visible_accuracy_pct"], s["runs"] - s["failed_runs"])),
        ("Photos with the same urgency every run", lambda s: _fmt(s["photos_with_identical_urgency_pct"], s["photos_checked_for_consistency"])),
        ("Mean agreement between runs", lambda s: _fmt(s["mean_run_agreement_pct"], None)),
        ("Seconds per photo, median / 90th pct", lambda s: f"{s['seconds_p50']} / {s['seconds_p90']}"),
        ("Cost per photo (USD)", lambda s: "–" if s["cost_per_photo_usd"] is None else f"${s['cost_per_photo_usd']:.5f}"),
    ]
    efforts = list(results)
    labellers = sorted({label.labelled_by or "not stated" for label in labels})
    lines = [
        f"# Triage evaluation, {datetime.now(UTC):%d %b %Y %H:%M} UTC",
        "",
        f"Model `{model}`; {len(labels)} photo(s), {runs} run(s) each. Labelled by: {', '.join(labellers)}.",
        "",
        "| | " + " | ".join(f"effort: {e}" for e in efforts) + " |",
        "|---|" + "---|" * len(efforts),
    ]
    lines += [f"| {name} | " + " | ".join(fn(results[e]) for e in efforts) + " |" for name, fn in rows]
    lines += ["", ("Percentages show the number of runs or photos they are based on in brackets. "
                   "A figure from fewer than about 30 photos is a sign, not a measurement.")]
    return "\n".join(lines) + "\n"


def _fmt(pct: float | None, n: int | None) -> str:
    if pct is None:
        return "–"
    return f"{pct}%" + ("" if n is None else f" ({n})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--labels", type=Path, default=ROOT / "labels.csv")
    parser.add_argument("--photos", type=Path, default=ROOT / "photos")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--effort", default="default", help="comma-separated: default,low,medium,high")
    args = parser.parse_args(argv)

    import anthropic

    from app.config import get_settings
    from app.triage.service import ClaudeTriager

    settings = get_settings()
    if not settings.anthropic_api_key:
        print("ANTHROPIC_API_KEY is not set in .env.")
        return 2
    labels = read_labels(args.labels)
    missing = [label.file for label in labels if not (args.photos / label.file).is_file()]
    if missing:
        print("Missing photos:", ", ".join(missing))
        return 2
    efforts = [e.strip() for e in args.effort.split(",") if e.strip()]
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key,
                                      timeout=settings.triage_timeout_seconds, max_retries=0)

    def triager_for(effort: str) -> ClaudeTriager:
        return ClaudeTriager(client, settings.anthropic_model, timeout=settings.triage_timeout_seconds,
                             effort=None if effort == "default" else effort)

    print(f"{len(labels)} photo(s) x {args.runs} run(s) x {len(efforts)} effort level(s) = "
          f"{len(labels) * args.runs * len(efforts)} calls to {settings.anthropic_model}.")
    runs = asyncio.run(evaluate(triager_for, labels, args.photos, efforts, args.runs))
    results = {e: summarise([r for r in runs if r.effort == e], labels, settings.anthropic_model) for e in efforts}

    out = ROOT / "results"
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    text = report(results, labels, settings.anthropic_model, args.runs)
    (out / f"{stamp}.md").write_text(text)
    (out / f"{stamp}.json").write_text(json.dumps(
        {"model": settings.anthropic_model, "summary": results, "runs": [asdict(r) for r in runs]}, indent=2))
    print(text)
    print(f"Saved eval/triage/results/{stamp}.md and .json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
