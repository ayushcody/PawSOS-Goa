# Triage evaluation set

How well does photo triage work, and how consistent is it? `app/triage/evaluation.py` runs the
production triager over the photos listed here, several times each, and writes a report to
`results/`.

```bash
.venv/bin/python -m app.triage.evaluation                              # 3 runs per photo, default effort
.venv/bin/python -m app.triage.evaluation --runs 5 --effort low,medium,high
```

It calls the real Anthropic API. On Claude Haiku 5.5 a run costs a fraction of a cent per photo
(the report prints the exact cost).

## Building the set (the part that needs people)

Aim for 30 to 50 photos. Fewer than about 30 gives a sign, not a measurement.

- **A spread:** mostly dogs, plus cats, cattle and birds; no injury, minor, serious and critical;
  day and night; good and poor photos; a few with no animal at all.
- **Only photos you may use:** your own, or ones the person who took them has agreed to share.
  No real reporters' photos from the live service. No faces, number plates or house numbers.
- **Labels from a vet or a trained rescuer**, made *before* looking at what the model said.
  Put their name or role in `labelled_by`. A label a model wrote is not a label.

## labels.csv

| Column | Values |
|---|---|
| `file` | the file name in `photos/` |
| `animal_visible` | `yes` or `no` |
| `species` | `dog`, `cat`, `cow`, `bird`, `monkey`, `snake`, `other`, `unclear`, or empty if not judged |
| `urgency` | `low`, `medium`, `high`, `critical`, or empty if not judged |
| `labelled_by` | who made the judgement |
| `notes` | anything useful (what is visible, why that urgency) |

A row whose `file` starts with `#` is skipped. Empty `species` or `urgency` means that photo
counts for consistency, failures, speed and cost, but not for accuracy.

## Reading the report

- **Under-triage** (the model said less urgent than the label) is the dangerous error: it can
  delay a rescue. Over-triage only uses a team's time. Watch under-triage first.
- **Consistency:** the same photo should get the same urgency every run. Claude Haiku 5.5 takes
  no fixed temperature, so effort (`--effort`) is the setting to compare; set the winner as
  `TRIAGE_EFFORT` in `.env`.
- Triage never decides routing on its own: a case is routed whatever the urgency, and a person
  can always override it. The evaluation measures how much the guidance can be trusted.
