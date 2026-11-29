"""Free words read by Claude, keyword rules as the fallback. A fake reader stands in: no network."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import messages
from app.cases.models import Case
from app.triage import text as text_reader
from app.triage.text import ClaudeTextReader, TextReading, interpret

NUMBER = "+910000000005"
PANAJI = (15.4909, 73.8278)


class FakeReader:
    def __init__(self, intent):
        self.intent, self.seen = intent, []

    async def read(self, text):
        self.seen.append(text)
        return self.intent


@pytest.fixture
def reader(monkeypatch):
    """Put a fake reader in; set .intent per test."""
    fake = FakeReader(None)
    monkeypatch.setattr(text_reader, "get_reader", lambda: fake)
    return fake


def say(client, words, number=NUMBER):
    client.post("/sim/inbound", json={"from_number": number, "kind": "text", "text": words})


def replies(client, number=NUMBER):
    transcript = client.get("/sim/messages", params={"phone": number}).json()
    return [m for m in transcript if m["direction"] == "out"]


def en(key):
    return messages.render(key, "en")


# ---------- merging the rules with the model ----------

@pytest.mark.parametrize(("rules", "model", "decision"), [
    ("person", None, "rules"),                 # model unavailable: rules decide, as before
    (None, None, "rules"),
    (None, "bite_person", "person"),           # a bite the rules missed (Konkani, Roman script)
    ("animal", "bite_person", "person"),
    ("person", "other", "unclear"),            # safety: a person bite the rules saw is never dropped
    ("person", "animal_emergency", "unclear"),
    ("person", "bite_animal", "unclear"),
    ("unclear", "animal_emergency", "emergency"),  # "the dog might bite, it is injured"
    (None, "bite_animal", "animal"),
    (None, "bite_unclear", "unclear"),
    (None, "animal_emergency", "emergency"),
    (None, "greeting", "greeting"),
    (None, "other", "other"),
])
def test_interpret(rules, model, decision):
    assert interpret(rules, model) == decision


# ---------- in the conversation ----------

def test_a_typed_emergency_without_a_photo_starts_a_report(client, seeded, reader):
    reader.intent = "animal_emergency"
    say(client, "There is a cow hit by a car near Mapusa market, it cannot stand")
    assert replies(client)[-1]["text"] == en("voice_noted")      # noted; asks for photo and place
    client.post("/sim/inbound", json={"from_number": NUMBER, "kind": "location",
                                      "latitude": PANAJI[0], "longitude": PANAJI[1]})
    assert replies(client)[-1]["text"] == en("ask_photo")             # the place is in; now the photo


def test_without_a_reader_the_same_words_get_the_how_to_reply(client, seeded):
    say(client, "There is a cow hit by a car near Mapusa market, it cannot stand")
    assert replies(client)[-1]["text"] == en("how_to_report")    # the old behaviour, unchanged


def test_a_bite_the_keyword_rules_miss_gets_first_aid(client, seeded, reader):
    reader.intent = "bite_person"
    say(client, "maka sunyan chavlo")                           # Konkani in Roman letters
    assert replies(client)[-1]["text"] == en("bite_first_aid")


def test_a_person_bite_the_model_misses_is_asked_about(client, seeded, reader):
    reader.intent = "other"
    say(client, "a dog bit me")
    last = replies(client)[-1]
    assert last["text"] == en("bite_which") and len(last["buttons"]) == 2


def test_when_the_reader_fails_the_keyword_rules_answer(client, seeded, reader):
    reader.intent = None                                         # timed out, capped or failed
    say(client, "a dog bit me")
    assert replies(client)[-1]["text"] == en("bite_first_aid")


def test_a_greeting_is_welcomed(client, seeded, reader):
    reader.intent = "greeting"
    say(client, "namaskar")
    assert replies(client)[-1]["text"] == en("welcome")


def test_commands_never_reach_the_reader(client, seeded, reader):
    reader.intent = "animal_emergency"
    say(client, "STATUS")
    assert reader.seen == []


def test_an_emergency_then_photo_and_place_opens_a_case_with_the_words(client, seeded, reader, db):
    reader.intent = "animal_emergency"
    say(client, "injured puppy under a car near the bus stand")
    client.post("/sim/inbound/photo", data={"from_number": NUMBER},
                files={"file": ("dog.jpg", _jpeg(), "image/jpeg")})
    client.post("/sim/inbound", json={"from_number": NUMBER, "kind": "location",
                                      "latitude": PANAJI[0], "longitude": PANAJI[1]})
    case = db.scalars(select(Case)).one()
    assert "injured puppy" in (case.reports[0].text or "")


def _jpeg() -> bytes:
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (64, 64), (120, 90, 60)).save(out, "JPEG")
    return out.getvalue()


# ---------- the reader itself ----------

class _FakeClient:
    def __init__(self, behaviour):
        self.messages = SimpleNamespace(parse=self._parse)
        self._behaviour = behaviour

    async def _parse(self, **kwargs):
        self.kwargs = kwargs
        if self._behaviour == "slow":
            await asyncio.sleep(1)
        if isinstance(self._behaviour, Exception):
            raise self._behaviour
        return SimpleNamespace(stop_reason="end_turn", parsed_output=TextReading(intent=self._behaviour))


def test_reader_returns_the_intent_at_low_effort():
    client = _FakeClient("bite_person")
    assert asyncio.run(ClaudeTextReader(client, "claude-haiku-5-5").read("x" * 2000)) == "bite_person"
    assert client.kwargs["output_config"] == {"effort": "low"}
    assert len(client.kwargs["messages"][0]["content"]) == text_reader.MAX_TEXT   # long text is cut


def test_reader_gives_up_quickly_and_quietly():
    slow = ClaudeTextReader(_FakeClient("slow"), "claude-haiku-5-5", timeout=0.05)
    assert asyncio.run(slow.read("hello")) is None
    broken = ClaudeTextReader(_FakeClient(ValueError("bad json")), "claude-haiku-5-5")
    assert asyncio.run(broken.read("hello")) is None


def test_reader_stops_at_its_daily_cap(monkeypatch):
    monkeypatch.setattr(text_reader, "DAILY_CAP", 2)
    reader = ClaudeTextReader(_FakeClient("other"), "claude-haiku-5-5")
    assert [asyncio.run(reader.read("hi")) for _ in range(3)] == ["other", "other", None]


def test_no_api_key_means_no_reader():
    text_reader.get_reader.cache_clear()
    assert text_reader.get_reader() is None                     # tests run with ANTHROPIC_API_KEY=""
