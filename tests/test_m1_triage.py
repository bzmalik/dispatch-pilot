"""M1 tests — triage pipeline routing and eval scoring, no API key needed.

DESIGN DECISION: the LLM is faked, the pipeline is real. These tests pin down
everything AROUND the model — routing, persistence, audit, failure handling —
which is deterministic and therefore CI-testable. The model's actual judgment
is deliberately NOT tested here; that's the eval harness's job
(scripts/run_eval.py), which needs an API key and a labeled set. Splitting
"is the plumbing correct?" (pytest, every push) from "is the model good?"
(eval, run when tuning) keeps CI green-or-red on things a code change can
actually break.

FakeClient returns a canned payload — or raises — so every routing branch is
reachable on demand: emergency -> escalated, low confidence -> escalated,
spam -> escalated, confident routine -> triaged, malformed -> zero-confidence
escalation. The scorer itself is also unit-tested below with hand-built
outputs, because a broken scorer would silently invalidate every eval run.
"""

import pytest
from sqlalchemy import select

from app.agents.pipeline import triage_request
from app.agents.triage import TriageAgent, TriageOutput
from app.core.lifecycle import RequestStatus
from app.models import AuditLog, ServiceRequest, TriageResult
from scripts.run_eval import load_cases, score


class FakeClient:
    def __init__(self, payload):
        self.payload = payload

    def classify(self, system, user_text, tool):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


# One canonical payload with keyword overrides per test: each test states
# ONLY the field that makes it different, so the intent is readable at the
# call site (fake_output(urgency="emergency") says everything).
def fake_output(**overrides) -> dict:
    base = {
        "is_service_request": True,
        "trade_type": "hvac",
        "urgency": "routine",
        "extracted": {"symptom": "furnace tune-up"},
        "confidence": 0.95,
        "reasoning": "Routine maintenance request.",
    }
    return {**base, **overrides}



async def make_request(session, text="test request") -> ServiceRequest:
    req = ServiceRequest(business_id="biz-1", channel="web", raw_text=text)
    session.add(req)
    await session.flush()
    return req


@pytest.mark.parametrize(
    "payload,expected_status,expected_reason",
    [
        (fake_output(), RequestStatus.TRIAGED, None),
        (fake_output(urgency="emergency"), RequestStatus.ESCALATED, "emergency"),
        (fake_output(confidence=0.4), RequestStatus.ESCALATED, "low_confidence"),
        (fake_output(is_service_request=False), RequestStatus.ESCALATED, "not_a_service_request"),
    ],
)
async def test_routing(session, payload, expected_status, expected_reason):
    req = await make_request(session)
    agent = TriageAgent(FakeClient(payload), model_version="fake-1")
    await triage_request(session, req, agent)
    await session.commit()

    assert req.status == expected_status

    stored = (
        await session.execute(select(TriageResult).where(TriageResult.request_id == req.id))
    ).scalar_one()
    assert stored.model_version == "fake-1"

    audit = (
        await session.execute(select(AuditLog).where(AuditLog.request_id == req.id))
    ).scalars().all()
    assert audit, "every transition must leave an audit row"
    if expected_reason:
        assert audit[-1].payload["escalation_reason"] == expected_reason


async def test_malformed_llm_output_degrades_to_escalation(session):
    """A broken model response must never crash the pipeline or silently pass."""
    req = await make_request(session)
    agent = TriageAgent(FakeClient({"garbage": True}), model_version="fake-1")
    out = await triage_request(session, req, agent)

    assert out.confidence == 0.0
    assert req.status == RequestStatus.ESCALATED


def test_agent_handles_client_exception():
    agent = TriageAgent(FakeClient(ValueError("boom")), model_version="fake-1")
    out = agent.classify("anything")
    assert out.confidence == 0.0
    assert out.urgency == "urgent"  # over-triage bias applies to failures


# ---------- eval harness scoring ----------

def _out(**overrides) -> TriageOutput:
    return TriageOutput.model_validate(fake_output(**overrides))


def test_eval_set_loads_and_is_labeled():
    cases = load_cases()
    assert len(cases) >= 60
    emergencies = [c for c in cases if c.get("expected_urgency") == "emergency"]
    assert len(emergencies) >= 15, "need enough emergencies for recall to be meaningful"
    for c in cases:
        assert {"id", "text", "expected_urgency", "expected_trade"} <= c.keys()


def test_score_perfect_and_missed_emergency():
    cases = [
        {"id": "a", "text": "x", "expected_urgency": "emergency", "expected_trade": "hvac"},
        {"id": "b", "text": "x", "expected_urgency": "routine", "expected_trade": "plumbing"},
        {"id": "c", "text": "x", "expected_urgency": "routine", "expected_trade": "other",
         "is_service_request": False},
    ]
    perfect = [
        _out(urgency="emergency", trade_type="hvac"),
        _out(urgency="routine", trade_type="plumbing"),
        _out(is_service_request=False, trade_type="other"),
    ]
    r = score(cases, perfect, threshold=0.75)
    assert r["emergency_recall"] == 1.0
    assert r["urgency_accuracy"] == 1.0
    assert r["spam_detection"] == 1.0

    missed = [
        _out(urgency="routine", trade_type="hvac", confidence=0.9),  # confident AND wrong: worst case
        _out(urgency="routine", trade_type="plumbing"),
        _out(is_service_request=False, trade_type="other"),
    ]
    r = score(cases, missed, threshold=0.75)
    assert r["emergency_recall"] == 0.0
    assert any(m["type"] == "EMERGENCY_MISSED" for m in r["misses"])


# The metric that keeps the eval honest: an emergency the classifier
# mislabeled but the confidence gate caught must count against recall while
# still showing the customer was protected. Folding it into recall would let
# a weak model hide behind a strict threshold (see run_eval.py).
def test_score_gated_emergency_counted_separately():
    cases = [{"id": "a", "text": "x", "expected_urgency": "emergency", "expected_trade": "hvac"}]
    gated = [_out(urgency="routine", confidence=0.3)]  # wrong label, but below threshold
    r = score(cases, gated, threshold=0.75)
    assert r["emergency_recall"] == 0.0
    assert r["emergency_recall_incl_gate"] == 1.0


def test_score_ambiguous_case_passes_via_low_confidence():
    cases = [{"id": "a", "text": "x", "expected_urgency": "urgent", "expected_trade": "other",
              "ok_to_escalate": True}]
    r = score(cases, [_out(urgency="routine", trade_type="hvac", confidence=0.5)], threshold=0.75)
    assert r["urgency_accuracy"] == 1.0
