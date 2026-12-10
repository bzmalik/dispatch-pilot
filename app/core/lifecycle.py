"""Service-request lifecycle state machine.

Every request moves through explicit states; every transition is validated
here and recorded in the audit log by the caller. Agents never mutate
status directly — they request transitions, which keeps the system
narratable and debuggable (see spec §6, design decision 3).
"""

from enum import StrEnum


# DESIGN DECISION: StrEnum instead of plain strings. Status values are compared
# and persisted all over the codebase; a typo like "cancled" in a raw-string
# system fails silently at runtime, while RequestStatus.CANCLED fails at import.
# StrEnum (vs Enum) also serializes as its string value for free, so DB rows,
# JSON responses, and log lines all read naturally.
class RequestStatus(StrEnum):
    RECEIVED = "received"        # normalized intake record created
    TRIAGED = "triaged"          # triage agent classified it
    ESCALATED = "escalated"      # human queue (low confidence / emergency / unparseable)
    PROPOSED = "proposed"        # scheduling engine produced candidate slots
    OFFERED = "offered"          # slots sent to customer
    CONFIRMED = "confirmed"      # customer accepted; job booked
    COMPLETED = "completed"      # tech marked done
    CANCELLED = "cancelled"


class Urgency(StrEnum):
    EMERGENCY = "emergency"
    URGENT = "urgent"
    ROUTINE = "routine"


class TradeType(StrEnum):
    HVAC = "hvac"
    PLUMBING = "plumbing"
    ELECTRICAL = "electrical"
    OTHER = "other"


# DESIGN DECISION: transitions are an explicit allowlist, not scattered if-
# statements. Three reasons:
#   1. The whole business process is auditable in one screenful — a reviewer
#      (or an interviewer) can verify "can a request skip triage?" by reading
#      a dict, not by tracing call sites.
#   2. Agents are LLM-adjacent code; the state machine is the hard boundary
#      that guarantees no model output can teleport a request to CONFIRMED.
#   3. Illegal moves raise immediately (fail loud) instead of corrupting state
#      and surfacing as a mystery three steps later.
# Anything not listed is a bug, and raises.
_TRANSITIONS: dict[RequestStatus, set[RequestStatus]] = {
    RequestStatus.RECEIVED: {RequestStatus.TRIAGED, RequestStatus.ESCALATED, RequestStatus.CANCELLED},
    RequestStatus.TRIAGED: {RequestStatus.PROPOSED, RequestStatus.ESCALATED, RequestStatus.CANCELLED},
    # PROPOSED -> CONFIRMED is the manager's direct-book override from the dashboard.
    RequestStatus.PROPOSED: {RequestStatus.OFFERED, RequestStatus.CONFIRMED, RequestStatus.ESCALATED, RequestStatus.CANCELLED},
    RequestStatus.OFFERED: {RequestStatus.CONFIRMED, RequestStatus.ESCALATED, RequestStatus.CANCELLED},
    RequestStatus.CONFIRMED: {RequestStatus.COMPLETED, RequestStatus.CANCELLED, RequestStatus.ESCALATED},
    # DESIGN DECISION: ESCALATED is deliberately re-enterable. The human queue
    # is not a dead end — a manager can resolve an escalation by re-triaging,
    # re-proposing, booking directly (-> CONFIRMED), or cancelling. Modeling
    # "human fixed it" as ordinary transitions keeps the audit trail unified:
    # one timeline per request, whether robots or people acted.
    RequestStatus.ESCALATED: {
        RequestStatus.TRIAGED,
        RequestStatus.PROPOSED,
        RequestStatus.CONFIRMED,
        RequestStatus.CANCELLED,
    },
    RequestStatus.COMPLETED: set(),
    RequestStatus.CANCELLED: set(),
}


class InvalidTransition(Exception):
    def __init__(self, current: RequestStatus, target: RequestStatus):
        super().__init__(f"Cannot transition request from '{current}' to '{target}'")
        self.current = current
        self.target = target


def validate_transition(current: RequestStatus, target: RequestStatus) -> None:
    """Raise InvalidTransition unless current -> target is allowed."""
    if target not in _TRANSITIONS[current]:
        raise InvalidTransition(current, target)
