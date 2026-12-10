"""Opt-out (STOP handler) tests — the compliance path.

DESIGN DECISION: the keyword matcher is tested as an exhaustive table
including the near-misses that MUST NOT trigger ("please stop calling me at
work", "yes"), because both failure directions are costly: missing a STOP is
a TCPA violation; treating a sentence as a STOP silently kills a real
service conversation. The flow tests then prove the three suppression layers
independently — webhook gate, offer path, booking confirmation — since any
one of them alone passing could mask a hole in another.
"""

import pytest
from sqlalchemy import select

from app.agents.reply_parser import ReplyParser
from app.core.lifecycle import RequestStatus
from app.messaging.offers import handle_reply, offer_request
from app.messaging.optout import handle_opt_message, match_opt_keyword
from app.messaging.sms import ConsoleSender
from app.models import Customer, Job, Message
from tests.test_m3_sms import FakeClient, parsed, seed_offered


# ---------- keyword matching (CTIA exact-match standard) ----------

@pytest.mark.parametrize("body,expected", [
    ("STOP", "stop"),
    ("stop", "stop"),
    ("  Stop.  ", "stop"),
    ("STOP!!!", "stop"),
    ("unsubscribe", "stop"),
    ("CANCEL", "stop"),
    ("quit", "stop"),
    ("end", "stop"),
    ("stopall", "stop"),
    ("START", "start"),
    ("unstop", "start"),
    # MUST NOT trigger: keyword embedded in a sentence is a message, not an opt-out.
    ("please stop calling me at work", None),
    ("can we stop by tomorrow instead", None),
    ("I want to cancel the appointment but keep the estimate", None),
    ("the end of next week works", None),
    ("yes", None),
    ("no", None),
    ("", None),
    ("1", None),
])
def test_keyword_matching(body, expected):
    assert match_opt_keyword(body) == expected


# ---------- STOP flow ----------

async def test_stop_flags_customer_confirms_once_and_escalates_offer(session):
    req = await seed_offered(session)
    sender = ConsoleSender()
    await offer_request(session, req, sender, "Windy City Mechanical")
    customer = (await session.execute(
        select(Customer).where(Customer.id == "c1"))).scalar_one()

    await handle_opt_message(session, customer, "stop", "STOP", sender)
    await session.commit()

    assert customer.sms_opt_out is True
    assert customer.opted_out_at is not None
    # Exactly one final confirmation (the CTIA-sanctioned message), no more.
    stop_confirms = [b for to, b in sender.sent if "unsubscribed" in b]
    assert len(stop_confirms) == 1
    # The pending offer escalates to a human — not cancelled: opting out of
    # texts is not cancelling the service call.
    assert req.status == RequestStatus.ESCALATED


async def test_start_resubscribes(session):
    await seed_offered(session)
    sender = ConsoleSender()
    customer = (await session.execute(
        select(Customer).where(Customer.id == "c1"))).scalar_one()
    await handle_opt_message(session, customer, "stop", "STOP", sender)
    await handle_opt_message(session, customer, "start", "START", sender)
    await session.commit()

    assert customer.sms_opt_out is False
    assert customer.opted_out_at is None
    assert any("re-subscribed" in b for _, b in sender.sent)


# ---------- suppression layers ----------

async def test_offer_to_opted_out_customer_escalates_without_sending(session):
    req = await seed_offered(session)
    customer = (await session.execute(
        select(Customer).where(Customer.id == "c1"))).scalar_one()
    customer.sms_opt_out = True
    sender = ConsoleSender()

    await offer_request(session, req, sender, "Windy City Mechanical")
    await session.commit()

    assert sender.sent == [], "no SMS may be attempted to an opted-out number"
    assert req.status == RequestStatus.ESCALATED
    # The scheduler's work is preserved for the human to book by phone.
    from app.models import SlotProposal
    props = (await session.execute(select(SlotProposal))).scalars().all()
    assert len(props) == 2


async def test_manager_booking_for_opted_out_customer_suppresses_customer_sms(session):
    """Manager books by phone agreement: job books, tech is notified,
    customer SMS is suppressed and the suppression is on the record."""
    req = await seed_offered(session)
    sender = ConsoleSender()
    await offer_request(session, req, sender, "Windy City Mechanical")
    customer = (await session.execute(
        select(Customer).where(Customer.id == "c1"))).scalar_one()
    customer.sms_opt_out = True
    sender.sent.clear()

    await handle_reply(session, req, "1", ReplyParser(FakeClient(parsed())), sender)
    await session.commit()

    assert (await session.execute(select(Job))).scalar_one() is not None
    recipients = [to for to, _ in sender.sent]
    assert "+13125559999" not in recipients, "customer must receive nothing"
    assert "+13125550101" in recipients, "tech notification is unaffected"
    suppressed = (await session.execute(
        select(Message).where(Message.body.like("[suppressed%")))).scalars().all()
    assert suppressed, "suppression must be visible in the message log"


async def test_offer_message_carries_opt_out_notice(session):
    req = await seed_offered(session)
    sender = ConsoleSender()
    body = await offer_request(session, req, sender, "Windy City Mechanical")
    assert "Reply STOP to opt out" in body
