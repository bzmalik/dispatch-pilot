"""M2 tests — scheduler invariants and routing.

DESIGN DECISION: invariants over examples. Example tests ("given these two
techs, expect this slot") break on every legitimate tuning change and prove
little. Instead, assert_invariants() encodes the three properties from the
spec that must hold for ANY input — (1) never double-booked, (2) never
outside business ∩ tech working hours, (3) never skill-mismatched — and the
randomized test throws 20 seeded scenarios of random techs/skills/bookings at
them. Seeded RNG keeps failures reproducible (a genuine property-test
requirement); 20 seeds is a deliberate budget between coverage and CI time.

The engine being a pure function is what makes this cheap: no DB, no session,
no mocks — just values in, values out (see scheduling/pipeline.py for the
I/O seam that keeps it that way). NOW is pinned to a fixed Monday 07:00 so
weekday/hour logic is stable regardless of when CI runs.

Behavioral tests (urgent-sooner, closer-tech-wins, determinism) pin the
few ranking properties that ARE the product's promise, without asserting
exact slots.
"""

import random
from datetime import datetime, timedelta

import pytest
from zoneinfo import ZoneInfo

from app.core.lifecycle import Urgency
from app.models import Business, Job, Technician
from app.scheduling.engine import (
    Proposal,
    SchedulingFailure,
    _parse_hours,
    propose_slots,
)

TZ = ZoneInfo("America/Chicago")
WEEKDAY = {d: ["08:00", "17:00"] for d in ["mon", "tue", "wed", "thu", "fri"]}

# A Monday 07:00 Chicago time, so the full week of slots is ahead of us.
NOW = datetime(2026, 7, 6, 7, 0, tzinfo=TZ)


def biz(**config_overrides) -> Business:
    return Business(
        id="biz-1",
        name="Test Shop",
        config={
            "hours": WEEKDAY,
            "service_zips": ["60618", "60625"],
            "job_durations_minutes": {"default": 90},
            **config_overrides,
        },
    )


def tech(id="t1", skills=("hvac",), hours=None, lat=41.9464, lng=-87.7043) -> Technician:
    return Technician(
        id=id, business_id="biz-1", name=f"Tech {id}", phone="+1312555000",
        skills=list(skills), working_hours=hours or WEEKDAY,
        home_base_lat=lat, home_base_lng=lng,
    )


def job(tech_id: str, start: datetime, minutes=90) -> Job:
    return Job(
        id=f"job-{tech_id}-{start.isoformat()}", business_id="biz-1",
        request_id=f"req-{random.random()}", technician_id=tech_id,
        scheduled_start=start, scheduled_end=start + timedelta(minutes=minutes),
        status="scheduled", address="x",
    )


def run(technicians, jobs=(), trade="hvac", urgency=Urgency.ROUTINE, zip_code="60618"):
    return propose_slots(
        business=biz(), technicians=list(technicians), existing_jobs=list(jobs),
        trade_type=trade, urgency=urgency, request_zip=zip_code, now=NOW,
    )


# ---------- routing / hard filters ----------

def test_out_of_service_area_escalates():
    result = run([tech()], zip_code="60601")
    assert isinstance(result, SchedulingFailure)
    assert result.reason == "out_of_service_area"


def test_no_skilled_technician_escalates():
    result = run([tech(skills=("plumbing",))], trade="hvac")
    assert isinstance(result, SchedulingFailure)
    assert result.reason == "no_skilled_technician"


def test_fully_booked_horizon_escalates():
    t = tech()
    # Fill every working half-hour for two weeks.
    jobs = []
    day = NOW.replace(hour=0, minute=0)
    for d in range(14):
        current = day + timedelta(days=d)
        if _parse_hours(WEEKDAY, current):
            jobs.append(job(t.id, current.replace(hour=8), minutes=9 * 60))
    result = run([t], jobs=jobs)
    assert isinstance(result, SchedulingFailure)
    assert result.reason == "no_available_slots"


# ---------- invariants ----------

def assert_invariants(proposals: list[Proposal], technicians, jobs, trade):
    tech_by_id = {t.id: t for t in technicians}
    for p in proposals:
        t = tech_by_id[p.technician_id]
        # (3) skill match
        assert trade in t.skills
        # (1) no double booking
        for j in jobs:
            if j.technician_id == p.technician_id:
                assert not (p.start < j.scheduled_end and p.end > j.scheduled_start), (
                    f"overlap: proposal {p.start}-{p.end} vs job "
                    f"{j.scheduled_start}-{j.scheduled_end}"
                )
        # (2) within working hours
        window = _parse_hours(t.working_hours, p.start.astimezone(TZ))
        assert window is not None, f"proposed on non-working day {p.start}"
        assert window[0] <= p.start.astimezone(TZ).time()
        assert p.end.astimezone(TZ).time() <= window[1]
        # never in the past
        assert p.start > NOW


def test_basic_proposals_satisfy_invariants():
    techs = [tech("t1"), tech("t2", skills=("hvac", "plumbing"))]
    existing = [job("t1", NOW.replace(hour=8, minute=0) + timedelta(hours=1))]
    result = run(techs, jobs=existing)
    assert isinstance(result, list) and 1 <= len(result) <= 3
    assert_invariants(result, techs, existing, "hvac")


def test_offers_are_diversified_not_adjacent():
    result = run([tech()])
    assert isinstance(result, list)
    same_day = [p for p in result]
    for a in same_day:
        for b in same_day:
            if a is not b and a.start.date() == b.start.date():
                assert abs(a.start - b.start) >= timedelta(hours=2)


def test_urgent_prefers_sooner_than_routine():
    routine = run([tech()], urgency=Urgency.ROUTINE)
    urgent = run([tech()], urgency=Urgency.URGENT)
    assert urgent[0].start <= routine[0].start
    # urgent horizon is 2 days
    assert all(p.start <= NOW + timedelta(days=2) for p in urgent)


def test_proximity_prefers_closer_tech():
    near = tech("near", lat=41.9464, lng=-87.7043)   # ~at the 60618 centroid
    far = tech("far", lat=41.7000, lng=-87.5500)     # far south
    result = run([near, far], zip_code="60618")
    assert result[0].technician_id == "near"


def test_determinism():
    techs = [tech("t1"), tech("t2")]
    a = run(techs)
    b = run(techs)
    assert [(p.technician_id, p.start, p.score) for p in a] == [
        (p.technician_id, p.start, p.score) for p in b
    ]


def test_unknown_zip_still_schedules_with_neutral_proximity():
    result = run([tech()], zip_code=None)
    assert isinstance(result, list)
    assert all(p.breakdown["proximity"] == 0.5 for p in result)


# ---------- randomized property test ----------

@pytest.mark.parametrize("seed", range(20))
def test_property_invariants_hold_under_random_bookings(seed):
    rng = random.Random(seed)
    techs = [
        tech(f"t{i}", skills=rng.choice([("hvac",), ("plumbing",), ("hvac", "plumbing")]))
        for i in range(rng.randint(1, 4))
    ]
    jobs = []
    for t in techs:
        for _ in range(rng.randint(0, 10)):
            day_offset = rng.randint(0, 5)
            start = NOW.replace(hour=rng.randint(8, 15), minute=rng.choice([0, 30])) + timedelta(
                days=day_offset
            )
            jobs.append(job(t.id, start, minutes=rng.choice([60, 90, 120])))

    trade = rng.choice(["hvac", "plumbing"])
    urgency = rng.choice([Urgency.ROUTINE, Urgency.URGENT])
    result = run(techs, jobs=jobs, trade=trade, urgency=urgency)

    if isinstance(result, SchedulingFailure):
        assert result.reason in {"no_skilled_technician", "no_available_slots"}
    else:
        assert 1 <= len(result) <= 3
        assert_invariants(result, techs, jobs, trade)
