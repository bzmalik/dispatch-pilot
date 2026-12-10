"""DispatchPilot API entrypoint.

M0 scope: app boots, health check, web-form intake creates a ServiceRequest
in `received` status. Triage (M1) picks up from there.
"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Form
from fastapi.responses import FileResponse, JSONResponse

from app.api.dashboard import router as dashboard_router
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import Base, engine, get_session
from app.models import AuditLog, Business, Customer, ServiceRequest


@asynccontextmanager
async def lifespan(app: FastAPI):
    # DESIGN DECISION (dev convenience vs. production discipline): create_all
    # on boot makes the zero-setup SQLite path work, but it only ADDS missing
    # tables — it will never alter or migrate existing ones. Real deployments
    # run `alembic upgrade head`; keeping both paths honest is why the
    # migrations/ scaffold exists even though dev doesn't need it.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield


app = FastAPI(title=get_settings().app_name, lifespan=lifespan)
app.include_router(dashboard_router)

_DASHBOARD = Path(__file__).parent / "static" / "dashboard.html"


@app.get("/dashboard")
async def dashboard_page():
    """The manager console (M4)."""
    return FileResponse(_DASHBOARD)


@app.get("/health")
async def health():
    return {"status": "ok", "app": get_settings().app_name}


class IntakeForm(BaseModel):
    business_id: str
    name: str | None = None
    phone: str | None = None
    email: str | None = None
    description: str = Field(min_length=3, max_length=4000)


@app.post("/intake/web", status_code=201)
async def web_intake(form: IntakeForm, session: AsyncSession = Depends(get_session)):
    """Normalize a web-form submission into a ServiceRequest (P0-1).

    DESIGN DECISION: intake does the minimum — normalize, persist, audit —
    and returns fast. No triage happens inline: the customer-facing surface
    should never wait on (or 500 because of) an LLM call. Channels differ in
    transport but converge on the same ServiceRequest shape, which is what
    lets the rest of the pipeline be channel-agnostic.
    """
    # Dedupe customers by phone within the business: returning customers keep
    # one record, which is what makes history injection (P1) possible later.
    customer = None
    if form.phone:
        customer = (
            await session.execute(
                select(Customer).where(
                    Customer.business_id == form.business_id, Customer.phone == form.phone
                )
            )
        ).scalar_one_or_none()
    if customer is None:
        customer = Customer(
            business_id=form.business_id, name=form.name, phone=form.phone, email=form.email
        )
        session.add(customer)
        await session.flush()

    req = ServiceRequest(
        business_id=form.business_id,
        customer_id=customer.id,
        channel="web",
        raw_text=form.description,
    )
    session.add(req)
    await session.flush()
    session.add(
        AuditLog(request_id=req.id, event="intake:web", payload={"channel": "web"}, actor="system")
    )
    await session.commit()
    return {"request_id": req.id, "status": req.status}


@app.get("/requests")
async def list_requests(business_id: str, session: AsyncSession = Depends(get_session)):
    """Manager queue (dashboard consumes this in M4)."""
    rows = (
        await session.execute(
            select(ServiceRequest)
            .where(ServiceRequest.business_id == business_id)
            .order_by(ServiceRequest.created_at.desc())
        )
    ).scalars().all()
    return [
        {"id": r.id, "status": r.status, "channel": r.channel, "created_at": r.created_at}
        for r in rows
    ]


@app.post("/requests/{request_id}/triage")
async def run_triage(request_id: str, session: AsyncSession = Depends(get_session)):
    """Run the triage agent on a received request (M1).

    Manual trigger for now; auto-triage on intake lands with M3 once the
    full downstream loop exists.

    DESIGN DECISION: the endpoint refuses (503) rather than degrades when the
    API key is missing. A dispatch system that silently skips triage is worse
    than one that clearly says it can't — the office manager must never
    believe the queue is triaged when it isn't.
    """
    from app.agents.pipeline import triage_request
    from app.agents.triage import AnthropicClient, TriageAgent

    req = (
        await session.execute(select(ServiceRequest).where(ServiceRequest.id == request_id))
    ).scalar_one_or_none()
    if req is None:
        return JSONResponse(status_code=404, content={"error": "request not found"})
    if not get_settings().anthropic_api_key:
        return JSONResponse(status_code=503, content={"error": "ANTHROPIC_API_KEY not configured"})

    from app.messaging.sms import default_sender

    output = await triage_request(
        session, req, TriageAgent(AnthropicClient()), alert_sender=default_sender()
    )
    await session.commit()
    return {"request_id": req.id, "status": req.status, "triage": output.model_dump()}


@app.post("/requests/{request_id}/propose")
async def run_scheduler(request_id: str, session: AsyncSession = Depends(get_session)):
    """Run the scheduling engine on a triaged request (M2)."""
    from app.scheduling.engine import SchedulingFailure
    from app.scheduling.pipeline import schedule_request

    req = (
        await session.execute(select(ServiceRequest).where(ServiceRequest.id == request_id))
    ).scalar_one_or_none()
    if req is None:
        return JSONResponse(status_code=404, content={"error": "request not found"})

    result = await schedule_request(session, req)
    await session.commit()
    if isinstance(result, SchedulingFailure):
        return {"request_id": req.id, "status": req.status, "escalation": result.reason}
    return {
        "request_id": req.id,
        "status": req.status,
        "proposals": [
            {"rank": i + 1, "technician": p.technician_name,
             "start": p.start.isoformat(), "end": p.end.isoformat(), "score": p.score}
            for i, p in enumerate(result)
        ],
    }


@app.post("/requests/{request_id}/offer")
async def send_offer(request_id: str, session: AsyncSession = Depends(get_session)):
    """Send the offered slots to the customer via SMS (M3)."""
    from app.messaging.offers import offer_request
    from app.messaging.sms import default_sender

    req = (
        await session.execute(select(ServiceRequest).where(ServiceRequest.id == request_id))
    ).scalar_one_or_none()
    if req is None:
        return JSONResponse(status_code=404, content={"error": "request not found"})
    biz = (
        await session.execute(select(Business).where(Business.id == req.business_id))
    ).scalar_one()

    body = await offer_request(session, req, default_sender(), biz.name)
    await session.commit()
    return {"request_id": req.id, "status": req.status, "message": body}


@app.post("/webhooks/twilio/sms")
async def inbound_sms(
    From: str = Form(...), Body: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    """Twilio inbound webhook (M3).

    A reply to an active offer runs the confirmation loop. A text from an
    unknown number — or one with no offer outstanding — becomes a fresh
    SMS intake (P0-1's third channel).

    DESIGN DECISION: routing by (phone -> customer -> latest OFFERED request)
    rather than Twilio conversation state. The DB is the source of truth for
    "what are we mid-conversation about", which survives restarts and works
    identically in tests. The fallthrough-to-intake means the same number a
    customer replied on is also the number they can start a new request on —
    one behavior, no special cases to explain to a shop owner.
    """
    from app.agents.reply_parser import ReplyParser
    from app.agents.triage import AnthropicClient
    from app.messaging.offers import handle_reply
    from app.messaging.optout import handle_opt_message, match_opt_keyword
    from app.messaging.sms import default_sender

    customer = (
        await session.execute(select(Customer).where(Customer.phone == From))
    ).scalar_one_or_none()

    # COMPLIANCE GATE: STOP/START keywords are handled deterministically,
    # before the reply parser or intake can touch the message. See
    # app/messaging/optout.py for the full rationale.
    keyword = match_opt_keyword(Body)
    if keyword:
        if customer is None:
            biz_row = (await session.execute(select(Business))).scalars().first()
            if biz_row is None:
                return JSONResponse(status_code=503,
                                    content={"error": "no business configured"})
            customer = Customer(business_id=biz_row.id, phone=From)
            session.add(customer)
            await session.flush()
        await handle_opt_message(session, customer, keyword, Body, default_sender())
        await session.commit()
        return {"opt": keyword, "phone": From}

    active = None
    if customer:
        active = (
            await session.execute(
                select(ServiceRequest)
                .where(ServiceRequest.customer_id == customer.id,
                       ServiceRequest.status == "offered")
                .order_by(ServiceRequest.created_at.desc())
            )
        ).scalars().first()

    if active:
        if customer.sms_opt_out:
            # Belt-and-suspenders: an opted-out customer's non-keyword text
            # still gets no automated SMS conversation. Escalate to a human.
            from app.core.lifecycle import RequestStatus as RS
            from app.core.transitions import transition as _transition

            await _transition(session, active, RS.ESCALATED, actor="optout_handler",
                              payload={"escalation_reason": "customer_opted_out_of_sms",
                                       "raw_reply": Body})
            await session.commit()
            return {"request_id": active.id, "status": active.status, "opt": "suppressed"}
        if not get_settings().anthropic_api_key:
            return JSONResponse(status_code=503,
                                content={"error": "ANTHROPIC_API_KEY not configured"})
        parsed = await handle_reply(
            session, active, Body, ReplyParser(AnthropicClient()), default_sender()
        )
        await session.commit()
        return {"request_id": active.id, "status": active.status,
                "intent": parsed.intent, "confidence": parsed.confidence}

    # No active offer -> treat as new SMS intake.
    biz = (await session.execute(select(Business))).scalars().first()
    if biz is None:
        return JSONResponse(status_code=503, content={"error": "no business configured"})
    if customer is None:
        customer = Customer(business_id=biz.id, phone=From)
        session.add(customer)
        await session.flush()
    req = ServiceRequest(business_id=biz.id, customer_id=customer.id,
                         channel="sms", raw_text=Body)
    session.add(req)
    await session.flush()
    session.add(AuditLog(request_id=req.id, event="intake:sms",
                         payload={"from": From}, actor="system"))
    await session.commit()
    return {"request_id": req.id, "status": req.status, "channel": "sms"}


@app.get("/businesses")
async def list_businesses(session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(Business))).scalars().all()
    return [{"id": b.id, "name": b.name} for b in rows]
