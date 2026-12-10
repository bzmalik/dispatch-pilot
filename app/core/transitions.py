"""Transition a request's status with validation + audit logging in one place.

DESIGN DECISION: a single choke point for status changes. Every mutation of
ServiceRequest.status flows through transition(), which (a) validates the move
against the state machine and (b) writes an audit row atomically alongside it,
in the same session. Because the audit write and the status change share a
transaction, the decision record can never drift from reality — there is no
code path where a request changes state without leaving evidence, and no
audit row for a change that rolled back.

The `actor` string ("triage_agent", "scheduler", "manager", "system") makes
accountability queryable: the dashboard's timeline and any future analytics
("how often do humans override the scheduler?") fall out of this one column.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.lifecycle import RequestStatus, validate_transition
from app.models import AuditLog, ServiceRequest


async def transition(
    session: AsyncSession,
    request: ServiceRequest,
    target: RequestStatus,
    actor: str,
    payload: dict | None = None,
) -> ServiceRequest:
    """Validate and apply a status transition, writing an audit row.

    Raises InvalidTransition if the move isn't allowed by the state machine.

    DESIGN DECISION: caller owns the commit. Pipeline steps often bundle
    several writes (a TriageResult + a transition, or a Job + a proposal
    update + a transition) that must succeed or fail together. Committing
    here would split those into separate transactions and reintroduce
    partial-failure states the whole design exists to prevent.
    """
    current = RequestStatus(request.status)
    validate_transition(current, target)

    request.status = target
    session.add(
        AuditLog(
            request_id=request.id,
            event=f"status:{current}->{target}",
            payload=payload or {},
            actor=actor,
        )
    )
    return request
