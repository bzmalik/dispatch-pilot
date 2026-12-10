"""M3 tests — the SMS confirmation loop, no Twilio or API key needed.

DESIGN DECISION: both external boundaries are stand-ins, everything between
them is production code. FakeClient supplies parser outputs (the LLM
boundary); ConsoleSender records outbound SMS (the Twilio boundary — it's a
spy by design, see messaging/sms.py). What runs for real: offer composition,
proposal status flips, the state machine, the booking transaction, and the
race guard.

The two tests that earn their keep most:
- test_slot_taken_between_offer_and_reply_escalates constructs the actual
  race (a conflicting Job appears after the offer) and proves the guard
  escalates rather than double-books — the one bug that would destroy a
  shop's trust on day one.
- the parametrized non-booking table asserts, for EVERY unhappy route, both
  the terminal status AND that no Job leaked AND that the customer still got
  a reply (>= 2 sends) — the "customer always hears back" rule as a test.

Timezone note: TUE_330 is a Chicago-aware datetime on purpose; these tests
are what caught SQLite stripping tzinfo (now fixed by TZDateTime in models).
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from zoneinfo import ZoneInfo

from app.agents.reply_parser import ReplyIntent, ReplyParser
from app.core.lifecycle import RequestStatus
from app.messaging.offers import compose_offer_text, handle_reply, offer_request
from app.messaging.sms import ConsoleSender
from app.models import (
    Business, Customer, Job, Message, ServiceRequest, SlotProposal, Technician, TriageResult,
)

TZ = ZoneInfo("America/Chicago")
TUE_330 = datetime(2026, 7, 7, 15, 30, tzinfo=TZ)


class FakeClient:
    def __init__(self, payload):
        self.payload = payload

    def classify(self, system, user_text, tool):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def parsed(**overrides) -> dict:
    return {
        "intent": "accept", "selected_slot_rank": 1, "constraint_note": None,
        "confidence": 0.95, "reasoning": "Customer picked slot 1.", **overrides,
    }



async def seed_offered(session) -> ServiceRequest:
    """A request in PROPOSED state with two proposals and everything around it."""
    session.add_all([
        Business(id="b1", name="Windy City Mechanical", config={}),
        Technician(id="t1", business_id="b1", name="Marcus", phone="+13125550101",
                   skills=["hvac"], working_hours={}),
        Customer(id="c1", business_id="b1", name="Pat", phone="+13125559999"),
    ])
    req = ServiceRequest(id="r1", business_id="b1", customer_id="c1",
                         channel="web", raw_text="no heat", status=RequestStatus.PROPOSED)
    session.add(req)
    session.add(TriageResult(request_id="r1", trade_type="hvac", urgency="urgent",
                             extracted={"symptom": "no heat", "address": "123 W Foo"},
                             confidence=0.9, model_version="fake"))
    for rank, start in [(1, TUE_330), (2, TUE_330 + timedelta(days=1))]:
        session.add(SlotProposal(id=f"p{rank}", request_id="r1", technician_id="t1",
                                 scheduled_start=start,
                                 scheduled_end=start + timedelta(minutes=90),
                                 rank=rank, score=0.8, breakdown={}))
    await session.flush()
    return req


async def offer(session, req) -> ConsoleSender:
    sender = ConsoleSender()
    await offer_request(session, req, sender, "Windy City Mechanical")
    return sender


def test_offer_text_is_numbered_and_actionable():
    techs = {"t1": Technician(id="t1", business_id="b", name="Marcus", phone="x",
                              skills=[], working_hours={})}
    props = [
        SlotProposal(id="p1", request_id="r", technician_id="t1", rank=1, score=0.9,
                     scheduled_start=TUE_330,
                     scheduled_end=TUE_330 + timedelta(minutes=90), breakdown={}),
    ]
    text = compose_offer_text("Windy City Mechanical", props, techs)
    assert "1)" in text and "Marcus" in text and "Reply" in text
    assert "3:30 PM" in text  # Chicago-local, human-readable


async def test_offer_transitions_and_sends(session):
    req = await seed_offered(session)
    sender = await offer(session, req)
    await session.commit()

    assert req.status == RequestStatus.OFFERED
    assert sender.sent and sender.sent[0][0] == "+13125559999"
    outbound = (await session.execute(select(Message))).scalars().all()
    assert any(m.direction == "outbound" for m in outbound)
    props = (await session.execute(select(SlotProposal))).scalars().all()
    assert all(p.status == "offered" for p in props)


async def test_accept_books_job_and_confirms_both_sides(session):
    req = await seed_offered(session)
    sender = await offer(session, req)
    await handle_reply(session, req, "yeah tuesday works if he can come after 3",
                       ReplyParser(FakeClient(parsed())), sender)
    await session.commit()

    assert req.status == RequestStatus.CONFIRMED
    booked = (await session.execute(select(Job))).scalar_one()
    assert booked.technician_id == "t1"
    assert booked.scheduled_start == TUE_330
    recipients = [to for to, _ in sender.sent]
    assert "+13125559999" in recipients          # customer confirmation
    assert "+13125550101" in recipients          # tech notification
    accepted = (await session.execute(
        select(SlotProposal).where(SlotProposal.rank == 1))).scalar_one()
    assert accepted.status == "accepted"


async def test_slot_taken_between_offer_and_reply_escalates(session):
    req = await seed_offered(session)
    sender = await offer(session, req)
    # Someone else books Marcus for an overlapping window before Pat replies.
    session.add(Job(id="jX", business_id="b1", request_id="rX", technician_id="t1",
                    scheduled_start=TUE_330 + timedelta(minutes=30),
                    scheduled_end=TUE_330 + timedelta(minutes=120),
                    status="scheduled", address="elsewhere"))
    await session.flush()

    await handle_reply(session, req, "1", ReplyParser(FakeClient(parsed())), sender)
    await session.commit()

    assert req.status == RequestStatus.ESCALATED
    jobs = (await session.execute(select(Job).where(Job.request_id == "r1"))).scalars().all()
    assert jobs == [], "must never double-book, even on accept"


@pytest.mark.parametrize(
    "payload,expected_status",
    [
        (parsed(intent="cancel", selected_slot_rank=None), RequestStatus.CANCELLED),
        (parsed(intent="reschedule", selected_slot_rank=None,
                constraint_note="only weekends"), RequestStatus.ESCALATED),
        (parsed(intent="unclear", selected_slot_rank=None, confidence=0.2),
         RequestStatus.ESCALATED),
        (parsed(confidence=0.5), RequestStatus.ESCALATED),  # accept but under threshold
        (parsed(selected_slot_rank=7), RequestStatus.ESCALATED),  # rank not offered
    ],
)
async def test_non_booking_intents_route_correctly(session, payload, expected_status):
    req = await seed_offered(session)
    sender = await offer(session, req)
    await handle_reply(session, req, "some reply", ReplyParser(FakeClient(payload)), sender)
    await session.commit()

    assert req.status == expected_status
    assert (await session.execute(select(Job))).scalars().all() == []
    # Customer always hears back, whatever the route.
    assert len(sender.sent) >= 2


def test_accept_without_slot_degrades_to_unclear():
    out = ReplyParser(FakeClient(parsed(selected_slot_rank=None))).parse("slots", "ok")
    assert out.intent == ReplyIntent.UNCLEAR
    assert out.confidence == 0.0


def test_parser_exception_degrades_to_unclear():
    out = ReplyParser(FakeClient(ValueError("boom"))).parse("slots", "ok")
    assert out.intent == ReplyIntent.UNCLEAR
    assert out.confidence == 0.0
