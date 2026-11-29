"""Understand a free-text or spoken message: is it a bite, an animal emergency, a greeting?

Commands (BOOK, STATUS, CANCEL, LANGUAGE) are matched exactly elsewhere and never reach this.
What reaches it is free text such as "there is a cow hit by a car near Mapusa market" or
"maka sunyan chavlo" (Konkani: a dog bit me), which keyword rules handle poorly.

Claude reads the message and returns one of a few intents, checked against a schema. It is an
aid, never a gate: it has a short time limit and no retry, and when it is slow, fails, is over
its daily cap or has no API key, the conversation falls back to the keyword rules in
app/cases/bites.py exactly as before. `interpret` merges the two so that a possible bite to a
person is never dropped: when the rules see one and the model does not, the person is asked.
"""

from __future__ import annotations

import asyncio
import logging
from functools import lru_cache
from typing import Literal, Protocol

import anthropic
from pydantic import BaseModel, Field, ValidationError

from app.config import get_settings
from app.triage.limits import SlidingWindow

log = logging.getLogger(__name__)

Intent = Literal["bite_person", "bite_animal", "bite_unclear", "animal_emergency", "greeting", "other"]
# What the conversation does next. "rules" means: use the keyword rules, as before.
Decision = Literal["person", "animal", "unclear", "emergency", "greeting", "other", "rules"]

TIMEOUT_SECONDS = 6.0
DAILY_CAP = 3000          # a public demo must not be able to run up the bill
MAX_TEXT = 600            # longer messages are cut before sending (they are notes, not essays)


class TextReading(BaseModel):
    intent: Intent = Field(
        description=(
            "bite_person: a person (the writer or someone else) was bitten or scratched by an animal. "
            "bite_animal: an animal was bitten by another animal. "
            "bite_unclear: a bite is mentioned but it is not clear who was bitten. "
            "animal_emergency: an animal needs help (injured, sick, trapped, hit by a vehicle, "
            "aggressive and loose, in danger, dead on the road). "
            "greeting: only a greeting or thanks. "
            "other: anything else (questions, chit-chat, complaints with no animal in need)."
        )
    )


SYSTEM_PROMPT = """You read one WhatsApp message sent to PawSOS Goa, a helpline for animal \
emergencies in Goa, India. Messages may be in English, Hindi, Marathi or Konkani (in Devanagari \
or Roman letters), often mixed, informal and misspelt. Decide what the message is, using only the \
categories given. Judge what the writer means, not keywords: "the dog might bite" is not a bite; \
"bit" in "I am a bit worried" is not a bite. If a person may have been bitten, prefer bite_person \
or bite_unclear over anything else: a bite to a person needs first aid at once.

Words people in Goa use (spellings vary):
- dog: kutta, kutra (Hindi, Marathi); sunno, sunem, sunnem, sunyan, सुणें (Konkani)
- cat: billi, manjar (Marathi, Konkani); cow: gaay, gai; snake: saap, saanp, sorop (Konkani)
- bit / bitten: kaat liya, kaata (Hindi); chavla, chavli (Marathi); chavlo, chavli, chablo (Konkani)
- injured: ghayal, zakhmi, jakhmi; road: sadak, rasta; me / to me: mujhe, mala, maka, म्हाका"""


class TextReader(Protocol):
    async def read(self, text: str) -> Intent | None:
        """The message's intent, or None when no usable answer came back in time."""
        ...


class ClaudeTextReader:
    def __init__(self, client: anthropic.AsyncAnthropic, model: str, timeout: float = TIMEOUT_SECONDS) -> None:
        self._client = client
        self._model = model
        self._timeout = timeout
        self._calls = SlidingWindow()

    async def read(self, text: str) -> Intent | None:
        if not self._calls.allow("all", DAILY_CAP, 86400):
            log.warning("Text reading: daily cap of %s reached; using the keyword rules.", DAILY_CAP)
            return None
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._client.messages.parse(
                    model=self._model,
                    max_tokens=1024,
                    system=SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": text[:MAX_TEXT]}],
                    output_format=TextReading,
                    output_config={"effort": "low"},  # a short classification: speed over depth
                )
        except (TimeoutError, anthropic.APIError, ValidationError, ValueError) as error:
            log.warning("Text reading failed (%s); using the keyword rules.", type(error).__name__)
            return None
        if response.stop_reason == "refusal" or response.parsed_output is None:
            log.warning("Text reading gave no usable answer; using the keyword rules.")
            return None
        return response.parsed_output.intent


@lru_cache
def get_reader() -> TextReader | None:
    """The app's text reader, or None (keyword rules only) when there is no API key or it is off."""
    settings = get_settings()
    if not settings.anthropic_api_key or settings.text_understanding == "off":
        return None
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=TIMEOUT_SECONDS, max_retries=0)
    return ClaudeTextReader(client, settings.anthropic_model)


def interpret(rule_kind: str | None, intent: Intent | None) -> Decision:
    """Merge the keyword rules' answer (bites.bite_kind) with the model's.

    The model decides, except that a bite to a person the rules saw is never silently dropped:
    if the model disagrees, the person is asked who was bitten.
    """
    if intent is None:
        return "rules"
    if intent == "bite_person":
        return "person"
    if rule_kind == "person":
        return "unclear"  # the rules saw a person bitten and the model did not: ask
    if intent == "bite_animal":
        return "animal"
    if intent == "bite_unclear":
        return "unclear"
    return {"animal_emergency": "emergency", "greeting": "greeting"}.get(intent, "other")
