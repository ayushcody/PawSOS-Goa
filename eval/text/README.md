# Text understanding evaluation

Does Claude understand free text better than the keyword rules it replaced?

```bash
.venv/bin/python -m app.triage.text_evaluation                         # phrases.csv
.venv/bin/python -m app.triage.text_evaluation eval/text/heldout.csv   # held-out phrases
```

- `phrases.csv`: 27 phrases in English, Hindi, Marathi and Konkani, including traps ("a bit worried",
  "the dog might bite"). A glossary of Goan words was added to the prompt after a first run on it.
- `heldout.csv`: 15 phrases written *after* that, with different wording, scored once to check the
  glossary did not just fit the first set.
- A **dangerous miss** is a bite to a person answered with neither first aid nor the question
  "who was bitten?".

The phrases were written by the team, not collected from citizens. The Hindi, Marathi and Konkani
ones should be checked by fluent readers; real (anonymised) messages are the next step.
