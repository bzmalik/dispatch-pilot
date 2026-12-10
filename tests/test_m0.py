"""M0 exit-criteria tests: state machine correctness + intake happy path.

DESIGN DECISION: the state machine is tested as a table of examples, not by
re-deriving the transition dict (which would just test the code against
itself). VALID holds the transitions the business process requires; INVALID
holds the specific corruptions the machine exists to prevent — skipping the
pipeline, resurrecting terminal states, moving backwards. If a refactor
loosens the machine, one of these named cases fails with a readable message.

The intake tests go through the real ASGI app (httpx ASGITransport) rather
than calling the handler function: routing, dependency injection, and
Pydantic validation (the 422 case) are all part of the contract being tested.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.lifecycle import InvalidTransition, RequestStatus, validate_transition
from app.main import app

# ---------- state machine ----------

VALID = [
    (RequestStatus.RECEIVED, RequestStatus.TRIAGED),
    (RequestStatus.RECEIVED, RequestStatus.ESCALATED),
    (RequestStatus.TRIAGED, RequestStatus.PROPOSED),
    (RequestStatus.PROPOSED, RequestStatus.OFFERED),
    (RequestStatus.OFFERED, RequestStatus.CONFIRMED),
    (RequestStatus.CONFIRMED, RequestStatus.COMPLETED),
    (RequestStatus.ESCALATED, RequestStatus.CONFIRMED),  # human resolves manually
]

INVALID = [
    (RequestStatus.RECEIVED, RequestStatus.CONFIRMED),   # can't skip the pipeline
    (RequestStatus.COMPLETED, RequestStatus.TRIAGED),    # terminal
    (RequestStatus.CANCELLED, RequestStatus.OFFERED),    # terminal
    (RequestStatus.OFFERED, RequestStatus.PROPOSED),     # no going backwards
]


@pytest.mark.parametrize("current,target", VALID)
def test_valid_transitions(current, target):
    validate_transition(current, target)  # should not raise


@pytest.mark.parametrize("current,target", INVALID)
def test_invalid_transitions(current, target):
    with pytest.raises(InvalidTransition):
        validate_transition(current, target)


# ---------- intake ----------

@pytest.fixture
async def client():
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


async def test_web_intake_creates_received_request(client):
    r = await client.post(
        "/intake/web",
        json={
            "business_id": "test-biz",
            "name": "Pat Doyle",
            "phone": "+13125559999",
            "description": "Furnace is blowing cold air and it's 15 degrees out.",
        },
    )
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == RequestStatus.RECEIVED

    listing = await client.get("/requests", params={"business_id": "test-biz"})
    assert any(item["id"] == body["request_id"] for item in listing.json())


async def test_intake_rejects_empty_description(client):
    r = await client.post(
        "/intake/web", json={"business_id": "test-biz", "description": ""}
    )
    assert r.status_code == 422
