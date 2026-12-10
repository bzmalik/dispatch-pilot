"""ORM models — spec §8.

Design notes:
- Every table carries business_id: single-tenant deployments today,
  multi-tenant is a migration rather than a rewrite (spec §6, decision 4).
- JSON columns hold flexible config/extraction payloads; relational columns
  hold anything the scheduler filters or joins on.
- audit_log records every state transition and agent decision.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Index, String, Text, TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base
from app.core.lifecycle import RequestStatus


class TZDateTime(TypeDecorator):
    """Store all datetimes as naive UTC; return them tz-aware UTC.

    Postgres with timezone=True handles this natively, but SQLite silently
    strips tzinfo — which once produced an offer SMS off by five hours.
    Normalizing at the column type makes local wall-clock bugs impossible.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


# DESIGN DECISION: string UUIDs over integer autoincrement PKs. (1) IDs are
# generated app-side, so objects have identity before flush — handy in the
# pipelines. (2) They're safe to expose in SMS ("request #57ae56a3") and URLs
# without leaking volume the way sequential IDs do. (3) They stay stable if
# data ever migrates between the SQLite dev DB and Postgres.
def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


# DESIGN DECISION: business config is a JSON blob, not normalized tables.
# Hours, service zips, durations, and policies vary in shape per shop and are
# read as a unit by the scheduler; nothing ever filters or joins on their
# internals. Normalizing them would add five tables and zero queries. The
# rule of thumb used throughout: relational columns for anything the engine
# filters/joins/sorts on, JSON for payloads consumed whole.
class Business(Base):
    __tablename__ = "businesses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120))
    # {hours: {...}, service_zips: [...], emergency_policy: {...}, job_durations: {...}}
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), default=_now)

    technicians: Mapped[list["Technician"]] = relationship(back_populates="business")


class Technician(Base):
    __tablename__ = "technicians"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(20))
    # Skills as a JSON list rather than a join table: the only operation is
    # "does trade X appear in this tech's skills?", checked in Python over a
    # handful of techs per shop. A skills join table earns its keep at fleet
    # scale, not at 2–15 technicians — premature normalization is scope creep.
    skills: Mapped[list] = mapped_column(JSON, default=list)          # ["hvac", "plumbing"]
    working_hours: Mapped[dict] = mapped_column(JSON, default=dict)   # {"mon": ["08:00","17:00"], ...}
    home_base_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    home_base_lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    on_call: Mapped[bool] = mapped_column(default=False)

    business: Mapped[Business] = relationship(back_populates="technicians")


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"), index=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    addresses: Mapped[list] = mapped_column(JSON, default=list)
    # TCPA/CTIA opt-out state. First-party (not delegated to Twilio's carrier
    # handling) so no code path can even attempt a send to an opted-out
    # number, and the audit trail proves the opt-out was honored.
    sms_opt_out: Mapped[bool] = mapped_column(default=False)
    opted_out_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), default=_now)


class ServiceRequest(Base):
    __tablename__ = "service_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), nullable=True)
    channel: Mapped[str] = mapped_column(String(20))  # web | sms | email
    raw_text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default=RequestStatus.RECEIVED, index=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), default=_now)

    triage: Mapped["TriageResult | None"] = relationship(back_populates="request", uselist=False)
    job: Mapped["Job | None"] = relationship(back_populates="request", uselist=False)

    # Composite index matches the dashboard's hottest query — "all requests
    # for this business in status X" — and the webhook's "latest OFFERED
    # request for this customer" lookup pattern.
    __table_args__ = (Index("ix_requests_business_status", "business_id", "status"),)


class TriageResult(Base):
    __tablename__ = "triage_results"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    request_id: Mapped[str] = mapped_column(ForeignKey("service_requests.id"), unique=True)
    trade_type: Mapped[str] = mapped_column(String(20))
    urgency: Mapped[str] = mapped_column(String(20), index=True)
    # {address, symptom, equipment, access_notes, ...} — schema-validated agent output
    extracted: Mapped[dict] = mapped_column(JSON, default=dict)
    confidence: Mapped[float] = mapped_column(Float)
    model_version: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), default=_now)

    request: Mapped[ServiceRequest] = relationship(back_populates="triage")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"), index=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("service_requests.id"), unique=True)
    technician_id: Mapped[str] = mapped_column(ForeignKey("technicians.id"), index=True)
    scheduled_start: Mapped[datetime] = mapped_column(TZDateTime())
    scheduled_end: Mapped[datetime] = mapped_column(TZDateTime())
    status: Mapped[str] = mapped_column(String(20), default="scheduled")
    address: Mapped[str] = mapped_column(String(300))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    request: Mapped[ServiceRequest] = relationship(back_populates="job")

    __table_args__ = (
        # DESIGN DECISION: index on (technician_id, scheduled_start) because the
        # double-booking guard runs an overlap query per booking attempt and the
        # scheduler runs one per candidate slot — this is the hottest read path
        # in the system. Note there is deliberately NO unique constraint that
        # could "enforce" no-overlap: ranges can't be uniqued in vanilla SQL, so
        # the guard is an explicit re-check inside the booking transaction (see
        # messaging/offers.book_proposal) instead of a schema fiction.
        Index("ix_jobs_tech_start", "technician_id", "scheduled_start"),
    )


class SlotProposal(Base):
    """Persisted scheduler output — the M3 SMS loop offers these and books the accepted one."""

    __tablename__ = "slot_proposals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    request_id: Mapped[str] = mapped_column(ForeignKey("service_requests.id"), index=True)
    technician_id: Mapped[str] = mapped_column(ForeignKey("technicians.id"))
    scheduled_start: Mapped[datetime] = mapped_column(TZDateTime())
    scheduled_end: Mapped[datetime] = mapped_column(TZDateTime())
    rank: Mapped[int] = mapped_column()
    score: Mapped[float] = mapped_column(Float)
    breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    # DESIGN DECISION: proposals get their own lifecycle (proposed -> offered
    # -> accepted/expired), separate from the request's. The SMS reply "the
    # first one" is only meaningful against what was actually *offered*, so
    # the offered set must be persisted — deriving it from the audit log would
    # couple the parser to log formats.
    status: Mapped[str] = mapped_column(String(20), default="proposed")  # proposed|offered|accepted|expired
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), default=_now)


# DESIGN DECISION: every SMS in and out is persisted verbatim. Three payoffs:
# the dashboard shows the actual conversation next to the agent's reading of
# it; disputes ("you never texted me") are settled by the record; and every
# unparsed inbound reply becomes a future eval case for the reply parser.
class Message(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    request_id: Mapped[str] = mapped_column(ForeignKey("service_requests.id"), index=True)
    direction: Mapped[str] = mapped_column(String(10))  # inbound | outbound
    channel: Mapped[str] = mapped_column(String(20))
    body: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(TZDateTime(), default=_now)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    request_id: Mapped[str] = mapped_column(ForeignKey("service_requests.id"), index=True)
    event: Mapped[str] = mapped_column(String(60))  # e.g. "status:received->triaged"
    payload: Mapped[dict] = mapped_column(JSON, default=dict)  # reasoning, scores, model output
    actor: Mapped[str] = mapped_column(String(30))  # triage_agent | scheduler | manager | system
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), default=_now)
