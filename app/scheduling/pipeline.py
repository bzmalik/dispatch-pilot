"""Scheduling pipeline step: run the engine on a triaged request and route it.

TRIAGED -> PROPOSED with persisted, ranked slots — or -> ESCALATED with a
typed reason (out of area, no skilled tech, no open slots). Caller commits.
"""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.lifecycle import RequestStatus, Urgency
from app.core.transitions import transition
from app.models import Business, Job, ServiceRequest, SlotProposal, Technician, TriageResult
from app.scheduling.engine import Proposal, SchedulingFailure, propose_slots


async def schedule_request(
    session: AsyncSession, request: ServiceRequest, now: datetime | None = None
) -> list[Proposal] | SchedulingFailure:
    now = now or datetime.now(timezone.utc)

    triage = (
        await session.execute(select(TriageResult).where(TriageResult.request_id == request.id))
    ).scalar_one()
    business = (
        await session.execute(select(Business).where(Business.id == request.business_id))
    ).scalar_one()
    technicians = (
        (await session.execute(
            select(Technician).where(Technician.business_id == request.business_id)
        )).scalars().all()
    )
    existing_jobs = (
        (await session.execute(
            select(Job).where(Job.business_id == request.business_id, Job.status == "scheduled")
        )).scalars().all()
    )

    # DESIGN DECISION: this function is the seam between I/O and logic. It
    # loads everything the engine needs, then calls a pure function with plain
    # values. The engine never sees a session — which is exactly why its
    # invariants can be property-tested with in-memory objects at zero setup
    # cost, and why `now` is a parameter (injectable time = testable time).
    result = propose_slots(
        business=business,
        technicians=list(technicians),
        existing_jobs=list(existing_jobs),
        trade_type=triage.trade_type,
        urgency=Urgency(triage.urgency),
        request_zip=(triage.extracted or {}).get("zip_code"),
        now=now,
    )

    if isinstance(result, SchedulingFailure):
        await transition(
            session, request, RequestStatus.ESCALATED, actor="scheduler",
            payload={"escalation_reason": result.reason, "detail": result.detail},
        )
        return result

    for rank, p in enumerate(result, start=1):
        session.add(
            SlotProposal(
                request_id=request.id,
                technician_id=p.technician_id,
                scheduled_start=p.start,
                scheduled_end=p.end,
                rank=rank,
                score=p.score,
                breakdown=p.breakdown,
            )
        )
    await transition(
        session, request, RequestStatus.PROPOSED, actor="scheduler",
        payload={"proposals": [
            {"rank": i + 1, "tech": p.technician_name, "start": p.start.isoformat(),
             "score": p.score, "breakdown": p.breakdown}
            for i, p in enumerate(result)
        ]},
    )
    return result
