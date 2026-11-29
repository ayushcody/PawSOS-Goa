"""The single entry point for every inbound message, whatever the channel.

A photo and a location open a case. The photo is triaged, the case is merged
into an existing one or placed in a zone, and a rescue team is alerted. Team
button taps come in here too.

Words are tried in this order: the BOOK conversation (it owns a number typed
mid-booking, and CANCEL there only leaves it), then STATUS and CANCEL
(app/citizen.py), then bite words, then everything else.

A message that cannot be sent never stops a case. Every reply goes through
deliver(), which logs a failed send and carries on, and a new case is routed
and its team alerted before the reporter is told anything about it. If the
server dies in between, app/cases/recovery.py moves the case on later.
"""

import logging

from sqlalchemy.orm import Session

from app import citizen, contacts, messages
from app.booking import flow as booking
from app.booking.calendar import CalendarClient
from app.cases import aftercare, bites, intake
from app.cases.geo import in_goa
from app.cases.models import Case
from app.cases.state_machine import InvalidTransition
from app.channels.base import Button, ChannelAdapter, InboundMessage, Outbound, deliver
from app.routing import dedup, dispatch
from app.routing.flow import RoutingOutcome, route_case
from app.triage import text as text_reader
from app.triage.flow import triage_case
from app.triage.service import Triager

log = logging.getLogger(__name__)

GREETINGS = {
    "hi", "hello", "hey", "namaste", "namaskar", "start",
    # Konkani, Marathi and Hindi, in Devanagari (lower() leaves these unchanged).
    "नमस्कार", "नमस्ते", "हॅलो", "हेलो", "हैलो", "हाय",
}


async def _send(
    channel: ChannelAdapter, to: str, text: str, *, request_location: bool = False
) -> None:
    """Send one message. A failure is logged, never raised: it must not stop a case."""
    await deliver(channel, [Outbound(to=to, text=text, request_location=request_location)])


async def _understand(text: str) -> str | None:
    """What free words mean: "person", "animal" or "unclear" (a bite), "emergency", "greeting",
    "other", or None (no bite mentioned, by the keyword rules alone).

    Claude reads the words when it can (app/triage/text.py); the keyword rules are the
    fallback and are never overruled on a bite to a person.
    """
    rule_kind = bites.bite_kind(text)
    reader = text_reader.get_reader()
    if reader is None:
        return rule_kind
    decision = text_reader.interpret(rule_kind, await reader.read(text))
    return rule_kind if decision == "rules" else decision


async def handle_inbound(
    message: InboundMessage,
    channel: ChannelAdapter,
    session: Session,
    triager: Triager | None = None,
    calendar: CalendarClient | None = None,
) -> None:
    number = message.from_number

    async def reply(key: str, **values: object) -> None:
        await _send(channel, number, messages.render(key, contacts.language_for(session, number), **values))

    async def ask_for_location(key: str) -> None:
        # The same words, with a one-tap "Send location" button where the channel has one.
        await _send(
            channel,
            number,
            messages.render(key, contacts.language_for(session, number)),
            request_location=True,
        )

    # Typed words and a voice note's words are treated alike from here on.
    is_words = message.kind in ("text", "voice")
    result: intake.IntakeResult | None = None
    noted = False  # the person described the animal in words just now

    if message.kind == "button" and message.button_id in bites.CHOICES:
        # The answer to "was a person bitten, or is an animal hurt?"
        if message.button_id == bites.CHOICE_PERSON:
            intake.drop_words_only_draft(session, number)  # the words were about a person
            bites.start(session, number)
            session.commit()
            await ask_for_location("bite_first_aid")
            return
        # An animal is hurt: their words are already with the report; ask for what is missing.
        result = intake.draft_status(session, number)
        noted = True
    elif message.kind == "button" and message.button_id:
        if aftercare.is_rating(message.button_id):
            # A reporter tapped Good, OK or Poor after their case was resolved.
            outbox = aftercare.handle_rating(session, number, message.button_id)
        else:
            # A rescue team tapped Accept, Decline, On site or Resolved.
            outbox = dispatch.handle_button(session, number, message.button_id)
        session.commit()
        await deliver(channel, outbox)
        return

    if message.kind == "voice":
        if contacts.adopt_detected(session, number, message.language):
            session.commit()  # spoken in Konkani, Marathi or Hindi: answer in it from now on
        heard = (message.text or "").strip()
        if not heard:
            await reply("voice_not_understood")
            return
        # Say back what we understood, so the person can correct us.
        await reply("voice_heard", text=heard)

    if message.kind == "image" and message.media_name:
        waiting = aftercare.case_awaiting_photo(session, number)
        if waiting is not None:
            # A team's photo just after it resolved a case: the animal after the rescue.
            outbox = aftercare.add_rescue_photo(
                session, *waiting, message.media_name, message.media_mime or "image/jpeg"
            )
            session.commit()
            await deliver(channel, outbox)
            return
        result = intake.add_photo(
            session, number, message.media_name, message.media_mime or "image/jpeg"
        )
    elif (
        message.kind == "location"
        and message.latitude is not None
        and message.longitude is not None
    ):
        if not in_goa(message.latitude, message.longitude):
            # A wrong pin is common: ask again with the one-tap button. Any photo stays waiting.
            await ask_for_location("outside_goa")
            return
        bite = bites.pending_for(session, number)
        if bite is not None:
            # They told us they were bitten, so this location is theirs, not an animal's.
            outcome = bites.add_location(session, bite, message.latitude, message.longitude)
            session.commit()
            if outcome.centre is None:
                await reply("bite_no_centre")
            else:
                centre = outcome.centre
                await reply(
                    "bite_nearest_centre",
                    name=centre.name,
                    km=centre.distance_km,
                    map_link=f"https://maps.google.com/?q={centre.latitude:.5f},{centre.longitude:.5f}",
                )
            if not intake.has_photo_waiting(session, number):
                return
            # They also sent a photo of an animal and it is waiting for a place.
            # One location answers both: the person is standing near the animal.
        result = intake.add_location(session, number, message.latitude, message.longitude)

    if result is None:
        text = (message.text or "").strip()
        kind: str | None = None  # what the words mean, once _understand has read them
        # Speech services add full stops: a spoken "Book." must still mean BOOK.
        command = text.strip(" .!?") if message.kind == "voice" else text
        language_key = contacts.handle_text(session, number, command) if is_words else None
        if language_key is not None:
            # LANGUAGE, or the number they picked from its menu.
            session.commit()
            await reply(language_key)
            return
        outbox = booking.handle_text(session, number, command, calendar) if command else None
        if is_words and command and outbox is None:
            # STATUS, CANCEL, or a number answering the CANCEL list.
            outbox = citizen.handle_text(session, number, command, calendar)
        if is_words and outbox is not None:
            contacts.close_menu(session, number)  # from here on a number is for BOOK
            session.commit()
            await deliver(channel, outbox)
        elif is_words and text and (kind := await _understand(text)) in ("person", "animal", "unclear"):
            spoken = message.kind == "voice"
            language = message.language if spoken else None
            if kind == "person":
                # A person is hurt: answer at once, before anything else.
                bites.start(session, number)
                session.commit()
                await ask_for_location("bite_first_aid")
            elif kind == "animal":
                # An animal was bitten: that is a rescue, and the words describe it.
                result = intake.add_note(session, number, text, language, spoken=spoken)
                noted = True
            else:
                # Not clear who was bitten. Keep the words with the report in case it is
                # an animal, and ask; the answer comes back as one of two buttons.
                intake.add_note(session, number, text, language, spoken=spoken)
                session.commit()
                language_now = contacts.language_for(session, number)
                await deliver(
                    channel,
                    [
                        Outbound(
                            to=number,
                            text=messages.render("bite_which", language_now),
                            buttons=[
                                Button(bites.CHOICE_PERSON, messages.render("bite_choice_person", language_now)),
                                Button(bites.CHOICE_ANIMAL, messages.render("bite_choice_animal", language_now)),
                            ],
                        )
                    ],
                )
        elif is_words and kind == "emergency":
            # An animal in trouble, described in words before any photo or location
            # ("a cow hit by a car near Mapusa market"): start the report with them.
            spoken = message.kind == "voice"
            result = intake.add_note(session, number, text, message.language if spoken else None, spoken=spoken)
            noted = True
        elif is_words and kind == "greeting":
            await reply("welcome")
        elif message.kind == "voice" and text.lower().strip(" .!।") not in GREETINGS:
            # A spoken description of the animal: keep it with the report.
            result = intake.add_note(session, number, text, message.language)
            noted = True
        elif (
            message.kind == "text"
            and text.lower().strip(" .!।") not in GREETINGS
            and intake.has_open_draft(session, number)
        ):
            # Typed words between the photo and the location describe the animal.
            result = intake.add_note(session, number, text, None, spoken=False)
            noted = True
        elif is_words and text:
            await reply("welcome" if text.lower().strip(" .!।") in GREETINGS else "how_to_report")
        else:
            await reply("unsupported")
        if result is None:
            return

    if result.status == "need_both":
        await reply("voice_noted")
    elif result.status == "need_location":
        # After words, thank them for the words: "photo received" would read as if
        # the description had been ignored.
        await ask_for_location("note_ask_location" if noted else "ask_location")
    elif result.status == "need_photo":
        await reply("note_ask_photo" if noted else "ask_photo")
    else:
        # Save the case and tell the citizen straight away. Triage takes a few
        # seconds and must never be able to undo the case.
        session.commit()
        if dedup.might_be_duplicate(session, result.case):
            # Someone may have reported this animal already. Thank them without a
            # case ID, so they never see one that vanishes in a merge a moment later;
            # the ID they should use comes once routing has decided (D-020).
            await reply("case_checking_duplicate")
            await _triage_and_tell(session, result.case, triager, channel, number, id_sent=False)
        else:
            await reply("case_created", case_id=result.case_id)
            await _triage_and_tell(session, result.case, triager, channel, number)


async def _triage_and_tell(
    session: Session,
    case: Case,
    triager: Triager | None,
    channel: ChannelAdapter,
    number: str,
    *,
    id_sent: bool = True,
) -> None:
    try:
        await _triage_route_tell(session, case, triager, channel, number, id_sent=id_sent)
    except InvalidTransition as moved:
        # The case changed under us (cancelled by the reporter or staff, or assigned
        # by staff) while the photo was being looked at. That change wins; stop here.
        session.rollback()
        log.info("Case %s moved on during triage or routing: %s", case.public_id, moved)


async def _triage_route_tell(
    session: Session,
    case: Case,
    triager: Triager | None,
    channel: ChannelAdapter,
    number: str,
    *,
    id_sent: bool = True,
) -> None:
    """Triage, route, alert a team, then tell the reporter. id_sent=False: they have no case ID yet.

    The case is routed and its team alert saved before any message to the
    reporter is sent, so a message that cannot be delivered (a closed WhatsApp
    window, a network failure) can never leave a case without a team.

    The triage reply waits until routing has decided, so the only case ID the
    person ever sees is the one that stays open: the earlier case after a merge
    (its message explains why), or this case, announced with "case_created".
    """
    language = contacts.language_for(session, number)
    triage = await triage_case(session, case, triager, language)
    session.commit()

    outcome = route_case(session, case)
    session.commit()
    outbox: list[Outbound] = []
    if outcome.merged_into is None:
        outbox = dispatch.start_dispatch(session, case)
        session.commit()
    # The rescue first: the team's alert goes out before anything to the reporter.
    # A message to the reporter from dispatch ("no team yet") keeps its place after the others.
    await deliver(channel, [m for m in outbox if m.to != number])

    def triage_text(case_id: str) -> str:
        if triage is None:
            return messages.render("triage_needs_review", language, case_id=case_id)
        return messages.triage_message(
            case_id=case_id,
            urgency=triage.urgency,
            first_aid=triage.first_aid,
            aggressive=triage.aggression_risk == "high",
            language=language,
        )

    if id_sent:
        await _send(channel, number, triage_text(case.public_id))
    else:
        if outcome.merged_into is None:
            await _send(channel, number, messages.render("case_created", language, case_id=case.public_id))
        # After a merge the first-aid steps still come from this person's own photo.
        await _send(channel, number, triage_text((outcome.merged_into or case).public_id))
    await _tell_routing_outcome(session, case, outcome, channel, number)
    await deliver(channel, [m for m in outbox if m.to == number])


async def _tell_routing_outcome(
    session: Session,
    case: Case,
    outcome: RoutingOutcome,
    channel: ChannelAdapter,
    number: str,
) -> None:
    """Tell the reporter (and, after a merge, the earlier reporters) where the case stands."""

    async def tell(to: str, key: str, **values: object) -> None:
        await _send(channel, to, messages.render(key, contacts.language_for(session, to), **values))

    primary = outcome.merged_into
    if primary is None:
        if outcome.zone is not None:
            zone = messages.place_name(
                outcome.zone.short_name, contacts.language_for(session, number)
            )
            await tell(number, "zone_assigned", case_id=case.public_id, zone=zone)
        return

    if number in outcome.earlier_reporters:
        await tell(number, "merged_same_reporter", case_id=primary.public_id)
    else:
        await tell(number, "merged_new_reporter", case_id=primary.public_id)
    for other in outcome.earlier_reporters:
        if other != number:
            await tell(
                other, "merged_earlier_reporter", case_id=primary.public_id, count=outcome.report_count
            )
