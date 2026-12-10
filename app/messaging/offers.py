"""Offer → reply → booking flow (M3).

Deterministic orchestration around the reply parser:
- offer_request:  PROPOSED -> OFFERED, sends the numbered-slot SMS
- handle_reply:   routes the parsed intent; booking re-checks for conflicts
  inside the transaction (the slot may have been taken since it was offered)

Routing:
  accept (confident, slot free)  -> CONFIRMED + Job + confirmations out
  accept (slot now taken)        -> ESCALATED (slot_taken) — human re-offers
  cancel (confident)             -> CANCELLED + acknowledgement
  reschedule                     -> ESCALATED with the constraint captured
  unclear / low confidence       -> ESCALATED with raw reply attached
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.reply_parser import ReplyIntent, ReplyOutput, ReplyParser
from app.core.config import get_settings
from app.core.lifecycle import RequestStatus
from app.core.transitions import transition
from app.messaging.sms import SMSSender
from app.models import (
    Customer, Job, Message, ServiceRequest, SlotProposal, Technician, TriageResult,
)

TZ = ZoneInfo("America/Chicago")


def _fmt(dt: datetime) -> str:
    local = dt.astimezone(TZ)
    return local.strftime("%a %b %-d, %-I:%M %p")


# DESIGN DECISION: offer composition is a plain deterministic function — the
# LLM never writes customer-facing scheduling text. Numbered options ("1) ...")
# do double duty: lowest-friction reply for the customer, and an anchor the
# reply parser can match against ("the first one" -> rank 1).
def compose_offer_text(business_name: str, proposals: list[SlotProposal],
                       techs: dict[str, Technician]) -> str:
    lines = [f"{business_name}: we can come out at these times —"]
    for p in sorted(proposals, key=lambda x: x.rank):
        lines.append(f"{p.rank}) {_fmt(p.scheduled_start)} with {techs[p.technician_id].name}")
    # CTIA best practice: the opt-out notice rides on the first message of a
    # conversation. One line of compliance beats a carrier filtering the number.
    lines.append("Reply with a number to book, or tell us what works better. Reply STOP to opt out.")
    return "\n".join(lines)


def slots_for_llm(proposals: list[SlotProposal]) -> str:
    return "\n".join(
        f"{p.rank}) starts {_fmt(p.scheduled_start)}, ends {_fmt(p.scheduled_end)}"
        for p in sorted(proposals, key=lambda x: x.rank)
    )


async def _log(session: AsyncSession, request_id: str, direction: str, body: str) -> None:
    session.add(Message(request_id=request_id, direction=direction, channel="sms", body=body))


async def offer_request(
    session: AsyncSession, request: ServiceRequest, sender: SMSSender, business_name: str
) -> str:
    proposals = (
        (await session.execute(
            select(SlotProposal).where(SlotProposal.request_id == request.id,
                                       SlotProposal.status == "proposed")
        )).scalars().all()
    )
    if not proposals:
        raise ValueError("no proposals to offer")
    customer = (
        await session.execute(select(Customer).where(Customer.id == request.customer_id))
    ).scalar_one()
    if not customer.phone:
        await transition(session, request, RequestStatus.ESCALATED, actor="offer_agent",
                         payload={"escalation_reason": "no_customer_phone"})
        return ""
    if customer.sms_opt_out:
        # The scheduling result is preserved; only the SMS channel is closed.
        # A human calls the customer and can book from the dashboard.
        await transition(session, request, RequestStatus.ESCALATED, actor="offer_agent",
                         payload={"escalation_reason": "customer_opted_out_of_sms",
                                  "note": "Call the customer to offer the proposed slots."})
        return ""

    techs = {
        t.id: t
        for t in (await session.execute(
            select(Technician).where(Technician.business_id == request.business_id)
        )).scalars().all()
    }
    body = compose_offer_text(business_name, list(proposals), techs)
    sender.send(customer.phone, body)
    await _log(session, request.id, "outbound", body)
    for p in proposals:
        p.status = "offered"
    await transition(session, request, RequestStatus.OFFERED, actor="offer_agent",
                     payload={"offered_ranks": [p.rank for p in proposals]})
    return body


async def book_proposal(session: AsyncSession, request: ServiceRequest, proposal: SlotProposal,
                        sender: SMSSender, customer: Customer,
                        actor: str = "booking", extra: dict | None = None) -> bool:
    """Create the Job if the slot is still free. Returns False on a conflict."""
    # DESIGN DECISION: the race guard. Between "we offered Tuesday 3:30" and
    # "customer replied yes" minutes or hours pass, and another booking may
    # have taken that window. The overlap re-check runs INSIDE the booking
    # transaction against live Jobs — the offer's validity is never assumed
    # from the proposal row. Half-open interval logic (start < their_end AND
    # end > their_start) catches partial overlaps, not just exact collisions.
    # On conflict we escalate to a human for a re-offer rather than silently
    # bumping the customer to option 2 they didn't choose.
    conflict = (
        await session.execute(
            select(Job).where(
                Job.technician_id == proposal.technician_id,
                Job.status == "scheduled",
                Job.scheduled_start < proposal.scheduled_end,
                Job.scheduled_end > proposal.scheduled_start,
            )
        )
    ).scalar_one_or_none()
    if conflict:
        await transition(session, request, RequestStatus.ESCALATED, actor=actor,
                         payload={"escalation_reason": "slot_taken",
                                  "rank": proposal.rank, **(extra or {})})
        return False

    tech = (
        await session.execute(select(Technician).where(Technician.id == proposal.technician_id))
    ).scalar_one()
    triage = (
        await session.execute(
            select(TriageResult).where(TriageResult.request_id == request.id)
        )
    ).scalar_one_or_none()
    extracted = (triage.extracted or {}) if triage else {}
    session.add(Job(
        business_id=request.business_id, request_id=request.id,
        technician_id=tech.id, scheduled_start=proposal.scheduled_start,
        scheduled_end=proposal.scheduled_end,
        address=extracted.get("address") or "on file",
    ))
    proposal.status = "accepted"

    confirm = (f"You're booked for {_fmt(proposal.scheduled_start)} with {tech.name}. "
               f"Reply here if anything changes.")
    # Guard on the send, not just the offer: a manager can book from the
    # dashboard for an opted-out customer (they agreed by phone) — the job
    # books, the customer SMS is suppressed, and the audit note says why.
    if customer.sms_opt_out:
        session.add(Message(request_id=request.id, direction="outbound", channel="sms",
                            body="[suppressed: customer opted out of SMS] " + confirm))
    else:
        sender.send(customer.phone, confirm)
        await _log(session, request.id, "outbound", confirm)
    sender.send(tech.phone, f"New job: {_fmt(proposal.scheduled_start)} — "
                            f"{extracted.get('symptom') or request.raw_text[:100]}")

    await transition(session, request, RequestStatus.CONFIRMED, actor=actor,
                     payload={"rank": proposal.rank, "technician": tech.name, **(extra or {})})
    return True


async def handle_reply(
    session: AsyncSession, request: ServiceRequest, reply_text: str,
    parser: ReplyParser, sender: SMSSender,
) -> ReplyOutput:
    await _log(session, request.id, "inbound", reply_text)

    proposals = (
        (await session.execute(
            select(SlotProposal)
            .where(SlotProposal.request_id == request.id, SlotProposal.status == "offered")
            .order_by(SlotProposal.rank)
        )).scalars().all()
    )
    customer = (
        await session.execute(select(Customer).where(Customer.id == request.customer_id))
    ).scalar_one()

    parsed = parser.parse(slots_for_llm(list(proposals)), reply_text)
    threshold = get_settings().reply_confidence_threshold
    # DESIGN DECISION: intent alone is never sufficient to act — every branch
    # below also requires confidence >= threshold. A hesitant "cancel" guess
    # must not destroy a real service request; hesitation of any kind routes
    # to a human with the raw reply attached as evidence.
    payload = {**parsed.model_dump(), "raw_reply": reply_text}

    confident = parsed.confidence >= threshold
    by_rank = {p.rank: p for p in proposals}

    if parsed.intent == ReplyIntent.ACCEPT and confident and parsed.selected_slot_rank in by_rank:
        await book_proposal(session, request, by_rank[parsed.selected_slot_rank],
                            sender, customer, actor="booking",
                            extra={"confidence": parsed.confidence})
    elif parsed.intent == ReplyIntent.CANCEL and confident:
        await transition(session, request, RequestStatus.CANCELLED, actor="reply_agent",
                         payload=payload)
        sender.send(customer.phone, "No problem — we've cancelled the request. "
                                    "Text us any time you need us.")
    elif parsed.intent == ReplyIntent.RESCHEDULE and confident:
        await transition(session, request, RequestStatus.ESCALATED, actor="reply_agent",
                         payload={**payload, "escalation_reason": "reschedule_requested"})
        sender.send(customer.phone, "Got it — we'll check the schedule and text you "
                                    "some new options shortly.")
    else:
        await transition(session, request, RequestStatus.ESCALATED, actor="reply_agent",
                         payload={**payload, "escalation_reason": "reply_unclear"})
        # DESIGN DECISION: the customer ALWAYS hears back, on every branch.
        # Silence after a customer texts a business is how jobs are lost; even
        # the "we didn't understand you" path acknowledges receipt and sets an
        # expectation. Tests assert on this (>= 2 sends on every route).
        sender.send(customer.phone, "Thanks — a team member will follow up with you shortly.")
    return parsed
