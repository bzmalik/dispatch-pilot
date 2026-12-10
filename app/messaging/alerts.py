"""Emergency alerting (M4, spec P0-6).

When triage flags an emergency, the manager and the on-call technician are
notified immediately — this path bypasses the booking flow entirely. A
missing manager phone is itself logged loudly rather than swallowed.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.messaging.sms import SMSSender
from app.models import AuditLog, Business, ServiceRequest, Technician


async def send_emergency_alerts(
    session: AsyncSession, request: ServiceRequest, sender: SMSSender, summary: str
) -> list[str]:
    """Alert manager + on-call techs. Returns the list of numbers notified."""
    business = (
        await session.execute(select(Business).where(Business.id == request.business_id))
    ).scalar_one()
    on_call = (
        (await session.execute(
            select(Technician).where(
                Technician.business_id == request.business_id,
                Technician.on_call == True,  # noqa: E712
            )
        )).scalars().all()
    )

    body = f"🚨 EMERGENCY request #{request.id[:8]}: {summary[:300]}"
    notified: list[str] = []

    manager_phone = (business.config or {}).get("manager_phone")
    if manager_phone:
        sender.send(manager_phone, body)
        notified.append(manager_phone)
    for tech in on_call:
        sender.send(tech.phone, body + " (you are on call)")
        notified.append(tech.phone)

    # DESIGN DECISION: zero recipients is itself an audited event, in caps.
    # The worst failure mode for an emergency path is succeeding silently at
    # notifying nobody (unconfigured manager phone, no one on call). The
    # system can't fix that config, but it can make the gap impossible to
    # miss on the dashboard timeline.
    session.add(
        AuditLog(
            request_id=request.id,
            event="emergency:alerts_sent" if notified else "emergency:NO_ALERT_RECIPIENTS",
            payload={"notified": notified, "manager_phone_configured": bool(manager_phone),
                     "on_call_count": len(on_call)},
            actor="escalation_agent",
        )
    )
    return notified
