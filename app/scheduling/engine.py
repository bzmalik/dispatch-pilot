"""Scheduling engine (M2, spec P0-3).

Deterministic by design: no LLM anywhere in this module. Given a triaged
request, produce ranked (technician, slot) proposals or a typed escalation.

Pipeline:
  1. Hard filters — service area, skill match. Fail -> escalation, never a guess.
  2. Slot enumeration — 30-min grid over the urgency-dependent horizon,
     intersecting business hours with each tech's working hours, minus
     existing bookings.
  3. Scoring — weighted blend of soonness, proximity (haversine to zip
     centroid), and load balance. Urgent requests weight soonness higher.
  4. Diversification — top-N slots the customer would see as real choices
     (different times, not three adjacent half-hours).

Every proposal carries its score breakdown so the dashboard (M4) can show
exactly why a tech/time was suggested.
"""

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.core.lifecycle import Urgency
from app.models import Business, Job, Technician
from app.scheduling.distance import DistanceProvider, HaversineProvider, zip_to_latlng

TZ = ZoneInfo("America/Chicago")
# 30-minute enumeration grid: fine enough that a 90-minute job can start on
# the half hour like real shops book, coarse enough that a week's search space
# stays in the low hundreds of candidates per tech — trivially fast in Python,
# no solver needed. (Full route optimization is an explicit v1 non-goal.)
SLOT_STEP_MIN = 30
# Three offers: enough to feel like a choice in one SMS, few enough to answer
# with a single digit.
TOP_N = 3
# Two offers 30 minutes apart are the same offer to a customer. The 2-hour
# spacing rule makes the three options genuinely different times of day.
MIN_GAP_BETWEEN_OFFERS = timedelta(hours=2)
DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

# DESIGN DECISION: urgency changes the objective, not just the deadline.
# For urgent work, speed dominates (0.60) — a customer with no hot water cares
# when, not who. For routine work the weights rebalance toward drive-time and
# spreading load across the crew, which is where a shop's margin actually
# lives. The weights are module constants (not config) for now because they're
# untuned defaults; promoting them to business config is the moment a pilot
# shop asks to change them.
WEIGHTS = {
    Urgency.URGENT: {"soonness": 0.60, "proximity": 0.25, "load": 0.15},
    Urgency.ROUTINE: {"soonness": 0.40, "proximity": 0.35, "load": 0.25},
}
# Urgent = today/tomorrow only; offering Thursday for a no-hot-water call is a
# lost customer. Routine looks a business week out.
HORIZON_DAYS = {Urgency.URGENT: 2, Urgency.ROUTINE: 5}


# DESIGN DECISION: frozen dataclasses. Proposals and failures are values that
# flow between layers; immutability means no layer can quietly edit a score or
# a time after ranking. SchedulingFailure being a *typed* result (rather than
# an exception) forces every caller to handle the unhappy path explicitly —
# the pipeline can't accidentally treat "no techs" as an empty success.
@dataclass(frozen=True)
class Proposal:
    technician_id: str
    technician_name: str
    start: datetime
    end: datetime
    score: float
    breakdown: dict = field(hash=False, compare=False, default_factory=dict)


@dataclass(frozen=True)
class SchedulingFailure:
    reason: str  # out_of_service_area | no_skilled_technician | no_available_slots
    detail: str


def _parse_hours(hours: dict, day: datetime) -> tuple[time, time] | None:
    window = hours.get(DAY_KEYS[day.weekday()])
    if not window:
        return None
    start_s, end_s = window
    return (time.fromisoformat(start_s), time.fromisoformat(end_s))


def _overlaps(start: datetime, end: datetime, jobs: list[Job]) -> bool:
    return any(start < j.scheduled_end and end > j.scheduled_start for j in jobs)


def propose_slots(
    *,
    business: Business,
    technicians: list[Technician],
    existing_jobs: list[Job],
    trade_type: str,
    urgency: Urgency,
    request_zip: str | None,
    now: datetime,
    distance: DistanceProvider | None = None,
) -> list[Proposal] | SchedulingFailure:
    distance = distance or HaversineProvider()
    config = business.config or {}

    # DESIGN DECISION: hard filters before any scoring. Out-of-area and
    # no-skilled-tech are not "low scores" — they are structural nos, and
    # blending them into a scoring function is how systems end up sending the
    # HVAC guy to a plumbing job because he was very nearby. Filters reject
    # with a typed reason; scores only ever rank feasible options.
    # --- Hard filter: service area -------------------------------------
    service_zips = config.get("service_zips", [])
    if request_zip and service_zips and request_zip not in service_zips:
        return SchedulingFailure("out_of_service_area", f"zip {request_zip} not in service area")

    # --- Hard filter: skills --------------------------------------------
    skilled = [t for t in technicians if trade_type in (t.skills or [])]
    if not skilled:
        return SchedulingFailure("no_skilled_technician", f"no technician has skill '{trade_type}'")

    duration = timedelta(minutes=config.get("job_durations_minutes", {}).get("default", 90))
    horizon_days = HORIZON_DAYS.get(urgency, 5)
    weights = WEIGHTS.get(urgency, WEIGHTS[Urgency.ROUTINE])
    horizon_end = now + timedelta(days=horizon_days)
    request_latlng = zip_to_latlng(request_zip)
    jobs_by_tech: dict[str, list[Job]] = {}
    for j in existing_jobs:
        jobs_by_tech.setdefault(j.technician_id, []).append(j)

    # --- Enumerate + score ------------------------------------------------
    candidates: list[Proposal] = []
    for tech in skilled:
        tech_jobs = jobs_by_tech.get(tech.id, [])
        home = (
            (tech.home_base_lat, tech.home_base_lng)
            if tech.home_base_lat is not None
            else None
        )
        km = distance.km_between(home, request_latlng)
        # Unknown location -> neutral 0.5, not zero: missing data should not
        # punish a tech, it should just stop mattering. The 30 km clamp keeps
        # one far-flung outlier from dominating the linear scale.
        proximity = 0.5 if km is None else 1.0 - min(km, 30.0) / 30.0

        day = now.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        while day < horizon_end:
            biz_window = _parse_hours(config.get("hours", {}), day)
            tech_window = _parse_hours(tech.working_hours or {}, day)
            if biz_window and tech_window:
                open_t = max(biz_window[0], tech_window[0])
                close_t = min(biz_window[1], tech_window[1])
                cursor = day.replace(hour=open_t.hour, minute=open_t.minute)
                day_close = day.replace(hour=close_t.hour, minute=close_t.minute)
                jobs_today = sum(
                    1 for j in tech_jobs if j.scheduled_start.astimezone(TZ).date() == day.date()
                )
                load = 1.0 - min(jobs_today, 8) / 8.0

                while cursor + duration <= day_close:
                    if cursor > now and not _overlaps(cursor, cursor + duration, tech_jobs):
                        soonness = 1.0 - (cursor - now) / (horizon_end - now)
                        score = (
                            weights["soonness"] * soonness
                            + weights["proximity"] * proximity
                            + weights["load"] * load
                        )
                        candidates.append(
                            Proposal(
                                technician_id=tech.id,
                                technician_name=tech.name,
                                start=cursor,
                                end=cursor + duration,
                                score=round(score, 4),
                                breakdown={
                                    "soonness": round(soonness, 3),
                                    "proximity": round(proximity, 3),
                                    "load": round(load, 3),
                                    "distance_km": None if km is None else round(km, 1),
                                    "weights": weights,
                                },
                            )
                        )
                    cursor += timedelta(minutes=SLOT_STEP_MIN)
            day += timedelta(days=1)

    if not candidates:
        return SchedulingFailure("no_available_slots", "no open slots within horizon")

    # --- Rank + diversify -------------------------------------------------
    # DESIGN DECISION: fully deterministic ordering. Ties break by earliest
    # start, then tech id — never dict order or insertion order. Determinism is
    # what makes the invariant tests meaningful (a flaky scheduler can pass a
    # property test by luck), makes audit payloads reproducible, and makes
    # "why did it pick Marcus?" answerable with arithmetic instead of a shrug.
    candidates.sort(key=lambda p: (-p.score, p.start, p.technician_id))
    picked: list[Proposal] = []
    for cand in candidates:
        if len(picked) >= TOP_N:
            break
        too_close = any(
            abs(cand.start - p.start) < MIN_GAP_BETWEEN_OFFERS
            and cand.start.date() == p.start.date()
            for p in picked
        )
        if not too_close:
            picked.append(cand)
    return picked
