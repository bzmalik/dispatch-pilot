"""Triage pipeline step: run the agent, persist the result, route the request.

Routing rules (spec §6):
- not a service request            -> ESCALATED (human confirms + closes)
- confidence below threshold       -> ESCALATED (human queue, agent output attached as a draft)
- emergency                        -> ESCALATED (M4 adds immediate alerts on this path)
- routine/urgent, high confidence  -> TRIAGED (scheduler picks it up in M2)
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.triage import TriageAgent, TriageOutput
from app.core.config import get_settings
from app.core.lifecycle import RequestStatus, Urgency
from app.core.transitions import transition
from app.messaging.sms import SMSSender
from app.models import ServiceRequest, TriageResult


async def triage_request(
    session: AsyncSession,
    request: ServiceRequest,
    agent: TriageAgent,
    alert_sender: SMSSender | None = None,
) -> TriageOutput:
    """Run triage on a `received` request and route it. Caller owns the commit."""
    output = agent.classify(request.raw_text)

    session.add(
        TriageResult(
            request_id=request.id,
            trade_type=output.trade_type,
            urgency=output.urgency,
            extracted=output.extracted.model_dump(),
            confidence=output.confidence,
            model_version=agent.model_version,
        )
    )

    # DESIGN DECISION: the TriageResult row is stored BEFORE routing, and
    # unconditionally — including for requests the gate then escalates. The
    # model's raw read (right or wrong) is evidence: the dashboard shows it to
    # the human as a draft, and misfires become eval cases. Never discard the
    # thing you'll need to debug the thing.
    threshold = get_settings().triage_confidence_threshold
    payload = {
        "urgency": output.urgency,
        "trade_type": output.trade_type,
        "confidence": output.confidence,
        "reasoning": output.reasoning,
    }

    # Routing order encodes precedence: spam check first (a confident "this is
    # spam" should not be overridden by anything), then the confidence gate
    # (an unconfident emergency call is still a human's call to make — but see
    # the alert path below), then emergency, then the happy path.
    if not output.is_service_request:
        await transition(
            session, request, RequestStatus.ESCALATED, actor="triage_agent",
            payload={**payload, "escalation_reason": "not_a_service_request"},
        )
    elif output.confidence < threshold:
        await transition(
            session, request, RequestStatus.ESCALATED, actor="triage_agent",
            payload={**payload, "escalation_reason": "low_confidence", "threshold": threshold},
        )
    elif output.urgency == Urgency.EMERGENCY:
        await transition(
            session, request, RequestStatus.ESCALATED, actor="triage_agent",
            payload={**payload, "escalation_reason": "emergency"},
        )
        # DESIGN DECISION: emergencies ESCALATE rather than continue to the
        # scheduler. "No heat, newborn, 8°F" should not get a texted menu of
        # slots — it should make phones ring. The human-in-the-loop (manager +
        # on-call tech) owns the response; the system's job is speed of
        # notification, not autonomy. Alert sending lives behind an injectable
        # sender so tests assert on it and the endpoint wires the real one.
        if alert_sender is not None:
            from app.messaging.alerts import send_emergency_alerts

            summary = output.extracted.symptom or request.raw_text
            await send_emergency_alerts(session, request, alert_sender, summary)
    else:
        await transition(session, request, RequestStatus.TRIAGED, actor="triage_agent", payload=payload)

    return output
