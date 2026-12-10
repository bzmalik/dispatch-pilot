"""Dashboard API (M4, spec P0-5 + P0-7).

Read endpoints feed the manager console; action endpoints are the human
half of the loop — approve a proposal, cancel, edit business config. Every
manager action goes through the same state machine and audit log as the
agents, so the trail stays complete regardless of who acted.
"""

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.lifecycle import RequestStatus
from app.core.transitions import transition
from app.messaging.offers import book_proposal
from app.messaging.sms import default_sender
from app.models import (
    AuditLog, Business, Customer, Message, ServiceRequest, SlotProposal, Technician, TriageResult,
)

router = APIRouter()


async def _get_request(session: AsyncSession, request_id: str) -> ServiceRequest | None:
    return (
        await session.execute(select(ServiceRequest).where(ServiceRequest.id == request_id))
    ).scalar_one_or_none()


@router.get("/dashboard/queue")
async def queue(business_id: str, session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(
            select(ServiceRequest, TriageResult, Customer)
            .outerjoin(TriageResult, TriageResult.request_id == ServiceRequest.id)
            .outerjoin(Customer, Customer.id == ServiceRequest.customer_id)
            .where(ServiceRequest.business_id == business_id)
            .order_by(ServiceRequest.created_at.desc())
        )
    ).all()
    return [
        {
            "id": req.id,
            "status": req.status,
            "channel": req.channel,
            "raw_text": req.raw_text,
            "created_at": req.created_at.isoformat(),
            "customer": {"name": c.name, "phone": c.phone} if c else None,
            "triage": {
                "urgency": t.urgency, "trade_type": t.trade_type,
                "confidence": t.confidence,
            } if t else None,
        }
        for req, t, c in rows
    ]


@router.get("/requests/{request_id}/detail")
async def detail(request_id: str, session: AsyncSession = Depends(get_session)):
    req = await _get_request(session, request_id)
    if req is None:
        return JSONResponse(status_code=404, content={"error": "request not found"})

    triage = (await session.execute(
        select(TriageResult).where(TriageResult.request_id == request_id))).scalar_one_or_none()
    proposals = (await session.execute(
        select(SlotProposal, Technician)
        .join(Technician, Technician.id == SlotProposal.technician_id)
        .where(SlotProposal.request_id == request_id)
        .order_by(SlotProposal.rank))).all()
    messages = (await session.execute(
        select(Message).where(Message.request_id == request_id)
        .order_by(Message.sent_at))).scalars().all()
    audit = (await session.execute(
        select(AuditLog).where(AuditLog.request_id == request_id)
        .order_by(AuditLog.created_at))).scalars().all()
    customer = None
    if req.customer_id:
        customer = (await session.execute(
            select(Customer).where(Customer.id == req.customer_id))).scalar_one_or_none()

    return {
        "id": req.id, "status": req.status, "channel": req.channel,
        "raw_text": req.raw_text, "created_at": req.created_at.isoformat(),
        "customer": {"name": customer.name, "phone": customer.phone} if customer else None,
        "triage": {
            "urgency": triage.urgency, "trade_type": triage.trade_type,
            "confidence": triage.confidence, "extracted": triage.extracted,
        } if triage else None,
        "proposals": [
            {"rank": p.rank, "technician": t.name, "status": p.status, "score": p.score,
             "start": p.scheduled_start.isoformat(), "end": p.scheduled_end.isoformat(),
             "breakdown": p.breakdown}
            for p, t in proposals
        ],
        "messages": [
            {"direction": m.direction, "channel": m.channel, "body": m.body,
             "sent_at": m.sent_at.isoformat()}
            for m in messages
        ],
        "audit": [
            {"event": a.event, "actor": a.actor, "payload": a.payload,
             "at": a.created_at.isoformat()}
            for a in audit
        ],
    }


class BookBody(BaseModel):
    rank: int


# DESIGN DECISION: manager actions reuse the agents' machinery — book_proposal
# with actor="manager", the same race guard, the same state machine. Humans
# don't get a side door that bypasses the invariants; they get the same rails
# with their name on the audit row. This is what makes "how often do humans
# override the scheduler?" a one-query question later.
@router.post("/requests/{request_id}/manager/book")
async def manager_book(request_id: str, body: BookBody,
                       session: AsyncSession = Depends(get_session)):
    """Manager approves a specific proposal — the human override (P0-5)."""
    req = await _get_request(session, request_id)
    if req is None:
        return JSONResponse(status_code=404, content={"error": "request not found"})
    proposal = (await session.execute(
        select(SlotProposal).where(SlotProposal.request_id == request_id,
                                   SlotProposal.rank == body.rank))).scalar_one_or_none()
    if proposal is None:
        return JSONResponse(status_code=404, content={"error": f"no proposal rank {body.rank}"})
    customer = (await session.execute(
        select(Customer).where(Customer.id == req.customer_id))).scalar_one()

    booked = await book_proposal(session, req, proposal, default_sender(), customer,
                                 actor="manager", extra={"approved_rank": body.rank})
    await session.commit()
    return {"request_id": req.id, "status": req.status, "booked": booked}


@router.post("/requests/{request_id}/manager/cancel")
async def manager_cancel(request_id: str, session: AsyncSession = Depends(get_session)):
    req = await _get_request(session, request_id)
    if req is None:
        return JSONResponse(status_code=404, content={"error": "request not found"})
    await transition(session, req, RequestStatus.CANCELLED, actor="manager", payload={})
    await session.commit()
    return {"request_id": req.id, "status": req.status}


class ConfigBody(BaseModel):
    config: dict


@router.get("/businesses/{business_id}/config")
async def get_config(business_id: str, session: AsyncSession = Depends(get_session)):
    biz = (await session.execute(
        select(Business).where(Business.id == business_id))).scalar_one_or_none()
    if biz is None:
        return JSONResponse(status_code=404, content={"error": "business not found"})
    return {"id": biz.id, "name": biz.name, "config": biz.config}


@router.patch("/businesses/{business_id}/config")
async def patch_config(business_id: str, body: ConfigBody,
                       session: AsyncSession = Depends(get_session)):
    """Merge config keys (P0-7). Takes effect on the next scheduling run — the
    engine reads config per-request, so no redeploy or restart is needed.

    DESIGN DECISION: shallow merge, not replace. The dashboard sends only the
    keys it changed; replacing the whole blob would make two admins editing
    different settings clobber each other. (Deep merge is deliberately NOT
    implemented — nested keys like hours are edited as whole units in the UI,
    and a partial deep merge is harder to reason about than it is useful.)"""
    biz = (await session.execute(
        select(Business).where(Business.id == business_id))).scalar_one_or_none()
    if biz is None:
        return JSONResponse(status_code=404, content={"error": "business not found"})
    biz.config = {**(biz.config or {}), **body.config}
    await session.commit()
    return {"id": biz.id, "config": biz.config}
