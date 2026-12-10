"""M4 tests — emergency alerting and the manager's half of the loop.

DESIGN DECISION: the manager path is tested against the same failure modes as
the agent path — most importantly the booking race guard, re-proven here via
the HTTP endpoint. Human actions reusing agent machinery (api/dashboard.py)
is only trustworthy if the tests refuse to take it on faith.

Alert tests assert three ways: the right phones notified (manager + on-call),
the wrong ones NOT (off-duty tech — over-alerting trains people to ignore
alerts), and the audit event written. The zero-recipient case asserts the
loud failure event exists, because a silent emergency path is the worst bug
this system could have.

The `client` fixture overrides FastAPI's get_session dependency to reuse the
per-test in-memory DB — endpoint tests and direct-session assertions see the
same data, so a test can act over HTTP and then verify rows directly.
"""

from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from zoneinfo import ZoneInfo

from app.agents.pipeline import triage_request
from app.agents.triage import TriageAgent
from app.core.lifecycle import RequestStatus
from app.main import app
from app.messaging.sms import ConsoleSender
from app.models import AuditLog, Job
from tests.test_m1_triage import FakeClient, fake_output, make_request
from tests.test_m3_sms import TUE_330, seed_offered

TZ = ZoneInfo("America/Chicago")


# ---------- emergency alerting (P0-6) ----------

async def seed_biz_with_manager(session, manager_phone="+13125550100"):
    from app.models import Business, Technician

    config = {"manager_phone": manager_phone} if manager_phone else {}
    session.add_all([
        Business(id="biz-1", name="Shop", config=config),
        Technician(id="t-oncall", business_id="biz-1", name="Marcus", phone="+13125550101",
                   skills=["hvac"], working_hours={}, on_call=True),
        Technician(id="t-off", business_id="biz-1", name="Elena", phone="+13125550102",
                   skills=["hvac"], working_hours={}, on_call=False),
    ])
    await session.flush()


async def test_emergency_triage_alerts_manager_and_oncall(session):
    await seed_biz_with_manager(session)
    req = await make_request(session, "gas smell in basement")
    sender = ConsoleSender()

    await triage_request(
        session, req,
        TriageAgent(FakeClient(fake_output(urgency="emergency")), model_version="fake"),
        alert_sender=sender,
    )
    await session.commit()

    assert req.status == RequestStatus.ESCALATED
    recipients = [to for to, _ in sender.sent]
    assert "+13125550100" in recipients, "manager must be alerted"
    assert "+13125550101" in recipients, "on-call tech must be alerted"
    assert "+13125550102" not in recipients, "off-duty tech must not be alerted"
    assert all("EMERGENCY" in body for _, body in sender.sent)

    audit = (await session.execute(select(AuditLog))).scalars().all()
    assert any(a.event == "emergency:alerts_sent" for a in audit)


async def test_emergency_with_no_recipients_is_logged_loudly(session):
    from app.models import Business

    session.add(Business(id="biz-1", name="Shop", config={}))
    await session.flush()
    req = await make_request(session, "CO alarm going off")
    sender = ConsoleSender()

    await triage_request(
        session, req,
        TriageAgent(FakeClient(fake_output(urgency="emergency")), model_version="fake"),
        alert_sender=sender,
    )
    await session.commit()

    assert sender.sent == []
    audit = (await session.execute(select(AuditLog))).scalars().all()
    assert any(a.event == "emergency:NO_ALERT_RECIPIENTS" for a in audit)


async def test_routine_triage_sends_no_alerts(session):
    await seed_biz_with_manager(session)
    req = await make_request(session, "annual tune-up please")
    sender = ConsoleSender()
    await triage_request(
        session, req, TriageAgent(FakeClient(fake_output()), model_version="fake"),
        alert_sender=sender,
    )
    assert sender.sent == []


# ---------- manager actions + dashboard API (P0-5, P0-7) ----------

@pytest.fixture
async def client(session, monkeypatch):
    # Route the app's DB dependency at the test session.
    from app.core import db as core_db

    async def override():
        yield session

    app.dependency_overrides[core_db.get_session] = override
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def test_manager_book_from_proposed_is_an_override(session, client):
    req = await seed_offered(session)          # status: PROPOSED with 2 proposals
    await session.commit()

    r = await client.post(f"/requests/{req.id}/manager/book", json={"rank": 2})
    assert r.status_code == 200
    assert r.json()["status"] == RequestStatus.CONFIRMED

    job = (await session.execute(select(Job).where(Job.request_id == req.id))).scalar_one()
    assert job.scheduled_start == TUE_330 + timedelta(days=1)

    audit = (await session.execute(
        select(AuditLog).where(AuditLog.request_id == req.id))).scalars().all()
    assert any(a.actor == "manager" for a in audit), "override must be attributed to the human"


async def test_manager_book_race_guard_holds(session, client):
    req = await seed_offered(session)
    session.add(Job(id="jX", business_id="b1", request_id="rX", technician_id="t1",
                    scheduled_start=TUE_330 + timedelta(minutes=30),
                    scheduled_end=TUE_330 + timedelta(minutes=120),
                    status="scheduled", address="elsewhere"))
    await session.commit()

    r = await client.post(f"/requests/{req.id}/manager/book", json={"rank": 1})
    assert r.json()["booked"] is False
    assert r.json()["status"] == RequestStatus.ESCALATED
    ours = (await session.execute(select(Job).where(Job.request_id == req.id))).scalars().all()
    assert ours == []


async def test_manager_cancel(session, client):
    req = await seed_offered(session)
    await session.commit()
    r = await client.post(f"/requests/{req.id}/manager/cancel")
    assert r.json()["status"] == RequestStatus.CANCELLED


async def test_config_patch_merges_and_takes_effect(session, client):
    await seed_offered(session)
    await session.commit()

    r = await client.patch("/businesses/b1/config",
                           json={"config": {"manager_phone": "+13125550999"}})
    assert r.json()["config"]["manager_phone"] == "+13125550999"

    r = await client.get("/businesses/b1/config")
    assert r.json()["config"]["manager_phone"] == "+13125550999"


async def test_queue_and_detail_expose_the_decision_record(session, client):
    req = await seed_offered(session)
    await session.commit()

    q = (await client.get("/dashboard/queue", params={"business_id": "b1"})).json()
    assert any(item["id"] == req.id and item["triage"]["urgency"] == "urgent" for item in q)

    d = (await client.get(f"/requests/{req.id}/detail")).json()
    assert d["customer"]["phone"] == "+13125559999"
    assert len(d["proposals"]) == 2
    assert all("breakdown" in p for p in d["proposals"])
    assert isinstance(d["audit"], list)


async def test_dashboard_page_serves(client):
    r = await client.get("/dashboard")
    assert r.status_code == 200
    assert "Dispatch Board" in r.text
