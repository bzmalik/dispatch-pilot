"""SMS opt-out handling (TCPA/CTIA compliance).

DESIGN DECISION: opt-out is deterministic keyword matching that runs BEFORE
any LLM touches an inbound message. A model interpreting "STOP" as a
frustrated slot rejection would be a compliance violation with statutory
penalties attached — so the reply parser never even sees these messages.
Deterministic code gets the last word over the LLM, and here it also gets
the first.

Matching follows the CTIA short-code standard: the keyword must be the
ENTIRE message (case-insensitive, surrounding whitespace/punctuation
ignored). "stop" opts out; "please stop calling me at work while I'm on
shift" is a sentence for a human, not an opt-out — it flows on to normal
handling, where the reply parser's UNCLEAR path already escalates it.

Twilio applies its own carrier-level opt-out to toll-free/short codes as a
second net, but we keep first-party state so (a) the system never *attempts*
a send to an opted-out customer, (b) the audit trail shows we honored it,
and (c) behavior doesn't depend on which SMS provider is plugged in.
"""

import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.lifecycle import RequestStatus
from app.core.transitions import transition
from app.messaging.sms import SMSSender
from app.models import AuditLog, Customer, Message, ServiceRequest

# CTIA-standard keyword sets. Deliberately NOT included: "no" and "yes"
# (collide with conversational replies to offers) and non-English keywords
# (P1: add Spanish ALTO/PARAR once messages are localized).
STOP_KEYWORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit"}
START_KEYWORDS = {"start", "unstop"}

_STRIP = re.compile(r"^[\s\.\!\?,;:\-]+|[\s\.\!\?,;:\-]+$")


def match_opt_keyword(body: str) -> str | None:
    """Return "stop" or "start" iff the whole message is an opt keyword."""
    word = _STRIP.sub("", (body or "").lower())
    if word in STOP_KEYWORDS:
        return "stop"
    if word in START_KEYWORDS:
        return "start"
    return None


async def handle_opt_message(
    session: AsyncSession, customer: Customer, keyword: str, body: str, sender: SMSSender
) -> None:
    """Apply an opt-out/in. Caller owns the commit.

    On STOP: flag the customer, confirm once (the CTIA-sanctioned final
    message), and escalate any request mid-offer — the SMS channel just
    closed, so a human must reach that customer another way. The request is
    NOT cancelled: opting out of texts is not cancelling the service call.
    """
    if keyword == "stop":
        customer.sms_opt_out = True
        customer.opted_out_at = datetime.now(timezone.utc)
        confirmation = ("You've been unsubscribed and will receive no more texts "
                        "from us. Reply START to re-subscribe.")
    else:
        customer.sms_opt_out = False
        customer.opted_out_at = None
        confirmation = "You're re-subscribed. We'll text you about your service requests."

    sender.send(customer.phone, confirmation)

    active = (
        (await session.execute(
            select(ServiceRequest)
            .where(ServiceRequest.customer_id == customer.id,
                   ServiceRequest.status == RequestStatus.OFFERED)
            .order_by(ServiceRequest.created_at.desc())
        )).scalars().all()
    )
    for req in active:
        session.add(Message(request_id=req.id, direction="inbound", channel="sms", body=body))
        session.add(Message(request_id=req.id, direction="outbound", channel="sms",
                            body=confirmation))
        if keyword == "stop":
            await transition(
                session, req, RequestStatus.ESCALATED, actor="optout_handler",
                payload={"escalation_reason": "customer_opted_out_of_sms",
                         "note": "Offer pending — contact the customer by phone."},
            )

    if not active:
        # No open request to attach the record to; audit on the most recent
        # request if any, so the opt-out is still on a visible timeline.
        recent = (
            (await session.execute(
                select(ServiceRequest)
                .where(ServiceRequest.customer_id == customer.id)
                .order_by(ServiceRequest.created_at.desc())
            )).scalars().first()
        )
        if recent:
            session.add(AuditLog(request_id=recent.id, event=f"sms:{keyword}",
                                 payload={"body": body}, actor="optout_handler"))
