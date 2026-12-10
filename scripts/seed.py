"""Seed the database with Windy City Mechanical — the demo shop from the spec.

Usage: python -m scripts.seed
"""

import asyncio

from sqlalchemy import select

from app.core.db import Base, SessionLocal, engine
from app.models import Business, Technician

# DESIGN DECISION: the seed is a realistic fictional shop, not lorem ipsum.
# Overlapping-but-distinct skills (two HVAC, one plumbing, one dual), real
# Chicago north-side coordinates, one on-call tech, and Saturday hours for
# exactly one tech — enough texture that scheduler behavior (skill filters,
# proximity, load) is visible in demos instead of degenerate.
WEEKDAY_HOURS = {d: ["08:00", "17:00"] for d in ["mon", "tue", "wed", "thu", "fri"]}

SHOP = Business(
    name="Windy City Mechanical",
    config={
        "hours": {**WEEKDAY_HOURS, "sat": ["09:00", "14:00"]},
        "service_zips": [
            "60614", "60618", "60625", "60630", "60641", "60646", "60659", "60660", "60640",
        ],
        "emergency_policy": {"after_hours_surcharge": 150, "on_call_rotation": True},
        "manager_phone": "+13125550100",
        "job_durations_minutes": {
            "hvac_no_heat": 120, "hvac_no_cool": 120, "hvac_tuneup": 60,
            "plumbing_leak": 90, "plumbing_clog": 60, "electrical_outage": 90, "default": 90,
        },
    },
)

TECHS = [
    dict(name="Marcus Reed", phone="+13125550101", skills=["hvac"],
         working_hours=WEEKDAY_HOURS, home_base_lat=41.9542, home_base_lng=-87.6544, on_call=True),
    dict(name="Elena Vasquez", phone="+13125550102", skills=["hvac", "electrical"],
         working_hours=WEEKDAY_HOURS, home_base_lat=41.9684, home_base_lng=-87.7133),
    dict(name="Dave Kowalski", phone="+13125550103", skills=["plumbing"],
         working_hours={**WEEKDAY_HOURS, "sat": ["09:00", "14:00"]},
         home_base_lat=41.9803, home_base_lng=-87.6900),
    dict(name="Sam Okafor", phone="+13125550104", skills=["hvac", "plumbing"],
         working_hours=WEEKDAY_HOURS, home_base_lat=41.9400, home_base_lng=-87.6870),
]


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with SessionLocal() as session:
        existing = (
            await session.execute(select(Business).where(Business.name == SHOP.name))
        ).scalar_one_or_none()
        if existing:
            print(f"Seed already present: {existing.name} ({existing.id})")
            return

        session.add(SHOP)
        await session.flush()
        for t in TECHS:
            session.add(Technician(business_id=SHOP.id, **t))
        await session.commit()
        print(f"Seeded {SHOP.name} ({SHOP.id}) with {len(TECHS)} technicians.")


if __name__ == "__main__":
    asyncio.run(main())
