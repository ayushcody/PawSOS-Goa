"""The triage evaluation's arithmetic and file handling. No network: a fake triager stands in."""

import asyncio

import pytest

from app.triage import evaluation as ev
from app.triage.schema import TriageResult
from app.triage.service import TriageUnavailable


def _label(file, urgency="high", species="dog", visible=True):
    return ev.Label(file, visible, species, urgency, "vet")


def _run(file, urgency, species="dog", ok=True, seconds=1.0, tokens=(1000, 200)):
    return ev.Run(file, "default", ok=ok, seconds=seconds, species=species if ok else None,
                  urgency=urgency if ok else None, animal_visible=True if ok else None,
                  input_tokens=tokens[0] if ok else 0, output_tokens=tokens[1] if ok else 0)


def test_urgency_split_into_exact_under_and_over():
    labels = [_label("a.jpg", "high"), _label("b.jpg", "medium")]
    runs = [_run("a.jpg", "high"), _run("a.jpg", "medium"),     # exact, then one level under
            _run("b.jpg", "critical"), _run("b.jpg", "low")]    # two over, one under
    s = ev.summarise(runs, labels)
    assert s["urgency_scored_runs"] == 4
    assert s["urgency_exact_pct"] == 25.0
    assert s["urgency_within_one_pct"] == 75.0                  # high, medium, low are within one; critical is not
    assert s["under_triage_pct"] == 50.0                        # the error that delays a rescue
    assert s["over_triage_pct"] == 25.0


def test_consistency_counts_photos_whose_runs_all_agree():
    labels = [_label("a.jpg"), _label("b.jpg")]
    runs = [_run("a.jpg", "high")] * 3 + [_run("b.jpg", "high"), _run("b.jpg", "low"), _run("b.jpg", "high")]
    s = ev.summarise(runs, labels)
    assert s["photos_checked_for_consistency"] == 2
    assert s["photos_with_identical_urgency_pct"] == 50.0
    assert s["mean_run_agreement_pct"] == pytest.approx(83.3)   # (3/3 + 2/3) / 2


def test_failures_are_counted_and_left_out_of_accuracy():
    labels = [_label("a.jpg")]
    s = ev.summarise([_run("a.jpg", "high"), _run("a.jpg", None, ok=False)], labels)
    assert (s["runs"], s["failed_runs"], s["failure_pct"]) == (2, 1, 50.0)
    assert s["urgency_scored_runs"] == 1 and s["urgency_exact_pct"] == 100.0


def test_unlabelled_or_unclear_species_is_not_scored():
    labels = [_label("a.jpg", species=None), _label("b.jpg", species="unclear"), _label("c.jpg", species="cat")]
    runs = [_run("a.jpg", "high"), _run("b.jpg", "high"), _run("c.jpg", "high", species="dog")]
    s = ev.summarise(runs, labels)
    assert s["species_scored_runs"] == 1 and s["species_accuracy_pct"] == 0.0


def test_cost_uses_haiku_prices():
    s = ev.summarise([_run("a.jpg", "high", tokens=(1_000_000, 1_000_000))], [_label("a.jpg")])
    assert s["cost_usd"] == pytest.approx(0.60)                 # $0.10 in + $0.50 out per million


def test_nothing_scored_shows_as_unknown_not_zero():
    s = ev.summarise([_run("a.jpg", None, ok=False)], [_label("a.jpg")])
    assert s["urgency_exact_pct"] is None and s["seconds_p50"] is None and s["mean_run_agreement_pct"] is None


def test_labels_file_is_checked(tmp_path):
    good = tmp_path / "labels.csv"
    good.write_text("file,animal_visible,species,urgency,labelled_by,notes\n"
                    "dog1.jpg,yes,dog,High,Dr A,limping\n"
                    "# a comment row,,,,,\n"
                    "empty.jpg,no,,,Dr A,\n")
    labels = ev.read_labels(good)
    assert [(l.file, l.animal_visible, l.species, l.urgency) for l in labels] == [
        ("dog1.jpg", True, "dog", "high"), ("empty.jpg", False, None, None)]
    bad = tmp_path / "bad.csv"
    bad.write_text("file,animal_visible,species,urgency\nx.jpg,yes,dog,urgent\n")
    with pytest.raises(ValueError, match="urgency"):
        ev.read_labels(bad)


class _FakeTriager:
    """Answers from a list; raises TriageUnavailable on None."""

    def __init__(self, answers):
        self._answers = list(answers)
        self.last_usage = (500, 100)

    async def triage(self, image, language="en"):
        answer = self._answers.pop(0)
        if answer is None:
            raise TriageUnavailable("timed out")
        return TriageResult(animal_visible=True, species="dog", injury_type="limping",
                            urgency=answer, aggression_risk="low", first_aid=["Keep back.", "Wait for the team."])


def test_evaluate_runs_each_photo_the_given_number_of_times(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"x")
    fake = _FakeTriager(["high", None, "medium"])
    runs = asyncio.run(ev.evaluate(lambda effort: fake, [_label("a.jpg")], tmp_path, ["default"], 3))
    assert [(r.ok, r.urgency) for r in runs] == [(True, "high"), (False, None), (True, "medium")]
    assert runs[0].input_tokens == 500 and runs[1].error == "timed out"


def test_report_names_the_labeller_and_marks_small_samples():
    labels = [_label("a.jpg")]
    text = ev.report({"default": ev.summarise([_run("a.jpg", "high")], labels)}, labels, "claude-haiku-5-5", 1)
    assert "Labelled by: vet" in text and "Under-triage" in text and "a sign, not a measurement" in text
