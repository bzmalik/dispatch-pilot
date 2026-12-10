"""Populate the dashboard with a realistic demo — no API key needed.

Walks three requests through the real pipeline with scripted agent outputs:
  1. routine HVAC tune-up  -> triaged -> proposed -> offered -> customer
     accepts -> CONFIRMED (job booked, both sides notified)
  2. gas-smell emergency   -> ESCALATED, manager + on-call tech alerted
  3. garbled message       -> ESCALATED to the human queue (low confidence)

Everything except the LLM calls is the production code path, so the audit
trail on the dashboard is the real thing.

Usage: python -m scripts.demo   (then: uvicorn app.main:app and open /dashboard)
"""

import asyncio
from datetime import datetime, timezone

from sqlalchemy import select

from app.agents.pipeline import triage_request
from app.agents.reply_parser import ReplyParser
from app.agents.triage import TriageAgent
from app.core.db import SessionLocal
from app.messaging.offers import handle_reply, offer_request
from app.messaging.sms import ConsoleSender
from app.models import Business, Customer, ServiceRequest
from app.scheduling.engine import SchedulingFailure
from app.scheduling.pipeline import schedule_request
from scripts.seed import main as seed_main


# DESIGN DECISION: the demo scripts the LLM, not the pipeline. Everything
# else — state machine, scheduler, offer composition, booking, alerts, audit
# — is the production code path, so the dashboard shows real system behavior,
# not mocked screenshots. Scripted agent outputs make the demo deterministic
# (same board every run, good for videos) and free (no API key), which is
# what lets a recruiter or shop owner see the product 30 seconds after
# cloning. The three scenarios are chosen to hit the spec's demo narrative:
# one zero-touch booking, one emergency with alerts, one honest escalation.
class ScriptedClient:
    def __init__(self, payload: dict):
        self.payload = payload

    def classify(self, system, user_text, tool):
        return self.payload


async def make_request(session, biz_id, name, phone, text) -> ServiceRequest:
    customer = Customer(business_id=biz_id, name=name, phone=phone)
    session.add(customer)
    await session.flush()
    req = ServiceRequest(business_id=biz_id, customer_id=customer.id,
                         channel="web", raw_text=text)
    session.add(req)
    await session.flush()
    return req


async def main() -> None:
    await seed_main()
    sender = ConsoleSender()

    async with SessionLocal() as session:
        biz = (await session.execute(
            select(Business).where(Business.name == "Windy City Mechanical"))).scalar_one()

        # 1) Routine -> confirmed, end to end.
        r1 = await make_request(session, biz.id, "Pat Doyle", "+13125559999",
                                "Looking to schedule our annual furnace tune-up before winter. "
                                "We're in Lincoln Square, 60625.")
        await triage_request(session, r1, TriageAgent(ScriptedClient({
            "is_service_request": True, "trade_type": "hvac", "urgency": "routine",
            "extracted": {"symptom": "annual furnace tune-up", "zip_code": "60625",
                          "address": "Lincoln Square"},
            "confidence": 0.96,
            "reasoning": "Clear maintenance request with no urgency indicators.",
        }), model_version="demo"), alert_sender=sender)
        result = await schedule_request(session, r1, now=datetime.now(timezone.utc))
        assert not isinstance(result, SchedulingFailure), result
        await offer_request(session, r1, sender, biz.name)
        await handle_reply(session, r1, "the first one works, thanks!",
                           ReplyParser(ScriptedClient({
                               "intent": "accept", "selected_slot_rank": 1,
                               "constraint_note": None, "confidence": 0.97,
                               "reasoning": "Customer explicitly accepted slot 1.",
                           }), model_version="demo"), sender)

        # 2) Emergency -> escalated with alerts.
        r2 = await make_request(session, biz.id, "Maria Santos", "+13125558888",
                                "I smell gas in my basement near the furnace, it's pretty "
                                "strong. We stepped outside.")
        await triage_request(session, r2, TriageAgent(ScriptedClient({
            "is_service_request": True, "trade_type": "hvac", "urgency": "emergency",
            "extracted": {"symptom": "strong gas smell near furnace",
                          "equipment": "furnace", "access_notes": "occupants outside"},
            "confidence": 0.99,
            "reasoning": "Gas odor is an active-danger indicator; occupants evacuated.",
        }), model_version="demo"), alert_sender=sender)

        # 3) Garbled -> human queue.
        r3 = await make_request(session, biz.id, None, "+13125557777",
                                "something is wrong with the thing in the basement, "
                                "it's making a noise")
        await triage_request(session, r3, TriageAgent(ScriptedClient({
            "is_service_request": True, "trade_type": "other", "urgency": "routine",
            "extracted": {"symptom": "unidentified noise, basement"},
            "confidence": 0.35,
            "reasoning": "Cannot identify the equipment or trade from this description.",
        }), model_version="demo"), alert_sender=sender)

        await session.commit()

    print(f"\nDemo data ready: {ConsoleSender.__name__} captured {len(sender.sent)} SMS.")
    print("Run `uvicorn app.main:app --reload` and open http://localhost:8000/dashboard")


if __name__ == "__main__":
    asyncio.run(main())
