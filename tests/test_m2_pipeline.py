"""M2 pipeline integration: triaged request -> persisted proposals -> PROPOSED,
and typed escalations flow through the state machine correctly.

DESIGN DECISION: this file tests the seam, not the engine. The engine's logic
is exhaustively covered by the pure-function tests in test_m2_scheduler.py;
what's verified here is the I/O wrapper's contract — the right rows are
loaded, proposals land in the DB with contiguous ranks and their score
breakdowns (the dashboard depends on those), and failures route through the
state machine rather than raising. Ranks are asserted contiguous-from-1
because the SMS offer text and the reply parser both address slots by rank.
"""

from datetime import datetime

from sqlalchemy import select
from zoneinfo import ZoneInfo

from app.core.lifecycle import RequestStatus
from app.models import Business, ServiceRequest, SlotProposal, Technician, TriageResult
from app.scheduling.engine import SchedulingFailure
from app.scheduling.pipeline import schedule_request

TZ = ZoneInfo("America/Chicago")
NOW = datetime(2026, 7, 6, 7, 0, tzinfo=TZ)  # Monday morning
WEEKDAY = {d: ["08:00", "17:00"] for d in ["mon", "tue", "wed", "thu", "fri"]}



async def seed(session, zip_code="60618"):
    business = Business(
        id="biz-1", name="Shop",
        config={"hours": WEEKDAY, "service_zips": ["60618"],
                "job_durations_minutes": {"default": 90}},
    )
    t = Technician(
        id="t1", business_id="biz-1", name="Marcus", phone="+1",
        skills=["hvac"], working_hours=WEEKDAY,
        home_base_lat=41.9464, home_base_lng=-87.7043,
    )
    req = ServiceRequest(
        id="req-1", business_id="biz-1", channel="web",
        raw_text="furnace tune-up", status=RequestStatus.TRIAGED,
    )
    triage = TriageResult(
        request_id="req-1", trade_type="hvac", urgency="routine",
        extracted={"zip_code": zip_code}, confidence=0.95, model_version="fake",
    )
    session.add_all([business, t, req, triage])
    await session.flush()
    return req


async def test_schedules_and_persists_proposals(session):
    req = await seed(session)
    result = await schedule_request(session, req, now=NOW)
    await session.commit()

    assert not isinstance(result, SchedulingFailure)
    assert req.status == RequestStatus.PROPOSED

    rows = (
        await session.execute(select(SlotProposal).where(SlotProposal.request_id == req.id))
    ).scalars().all()
    assert len(rows) == len(result)
    assert [r.rank for r in sorted(rows, key=lambda r: r.rank)] == list(range(1, len(rows) + 1))
    assert all(r.breakdown for r in rows), "score breakdown must be persisted for the dashboard"


async def test_out_of_area_escalates_via_state_machine(session):
    req = await seed(session, zip_code="60601")
    result = await schedule_request(session, req, now=NOW)
    await session.commit()

    assert isinstance(result, SchedulingFailure)
    assert req.status == RequestStatus.ESCALATED
