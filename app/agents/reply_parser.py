"""Reply-parsing agent (M3, spec P0-4).

The second — and last — place an LLM touches the system. Its only job is
mapping a messy human SMS ("yeah tuesday i guess if he can come after 3")
onto the concrete slots we offered. Same discipline as triage: forced
structured output, Pydantic re-validation, confidence gating, and any
failure degrades to escalation with the raw text attached for a human.
"""

from pydantic import BaseModel, Field, ValidationError

from app.agents.triage import LLMClient
from app.core.config import get_settings
from enum import StrEnum


# DESIGN DECISION: four intents, and UNCLEAR is a first-class citizen — not an
# error state. Most NLU failures in production come from forcing every input
# into a "real" category; giving the model an honest exit means it doesn't
# have to hallucinate an accept out of "k".
class ReplyIntent(StrEnum):
    ACCEPT = "accept"
    RESCHEDULE = "reschedule"   # wants service, none of the offered slots work
    CANCEL = "cancel"           # no longer wants service
    UNCLEAR = "unclear"


class ReplyOutput(BaseModel):
    intent: ReplyIntent
    selected_slot_rank: int | None = Field(
        default=None, description="1-based rank of the accepted slot, if intent is accept."
    )
    constraint_note: str | None = Field(
        default=None,
        description="Scheduling constraint the customer expressed, e.g. 'only after 3pm'.",
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


SYSTEM_PROMPT = """You interpret a customer's SMS reply to appointment slots offered by a \
trades business. You are given the numbered slots that were offered and the customer's reply.

Rules:
- intent=accept requires identifying exactly which offered slot they chose. Customers say \
"1", "the first one", "tuesday works", "the afternoon one" — map these onto the offered \
slots. If a reply names a day/time that matches exactly one offered slot (including \
constraints it satisfies, e.g. "tuesday if after 3" and the Tuesday slot starts at 3:30), \
that is an accept of that slot.
- intent=reschedule when they want service but none of the offered slots work, or their \
stated constraint rules out all offered slots. Capture the constraint in constraint_note.
- intent=cancel only when they clearly no longer want service at all.
- intent=unclear for anything you cannot confidently map. Never guess a slot.
- Set confidence honestly. Ambiguity between two slots = low confidence, not a coin flip."""


REPLY_TOOL = {
    "name": "record_reply_interpretation",
    "description": "Record the interpretation of the customer's reply.",
    "input_schema": ReplyOutput.model_json_schema(),
}


class ReplyParser:
    def __init__(self, client: LLMClient, model_version: str | None = None):
        self._client = client
        self.model_version = model_version or get_settings().triage_model

    def parse(self, offered_slots_text: str, reply_text: str) -> ReplyOutput:
        # The parser sees the concrete offered slots, not the whole schedule.
        # Grounding the model in exactly three options turns an open-ended
        # NLU problem ("what time do they want?") into a constrained matching
        # problem ("which of these three, if any?") — dramatically easier, and
        # impossible to answer with a slot we never offered.
        prompt = f"Offered slots:\n{offered_slots_text}\n\nCustomer reply:\n{reply_text}"
        try:
            payload = self._client.classify(SYSTEM_PROMPT, prompt, REPLY_TOOL)
            out = ReplyOutput.model_validate(payload)
            # DESIGN DECISION: an "accept" without a resolvable slot is
            # forcibly downgraded to UNCLEAR at confidence 0. This is a
            # belt-and-suspenders invariant enforced in code, not prompt:
            # whatever the model claims, nothing downstream can book a slot
            # that was never identified. Deterministic code gets the last word
            # over the LLM — the project's core principle applied at the
            # single most dangerous line in the reply path.
            if out.intent == ReplyIntent.ACCEPT and out.selected_slot_rank is None:
                return out.model_copy(update={"intent": ReplyIntent.UNCLEAR, "confidence": 0.0})
            return out
        except (ValidationError, ValueError, KeyError) as exc:
            return ReplyOutput(
                intent=ReplyIntent.UNCLEAR,
                confidence=0.0,
                reasoning=f"Parser output invalid ({type(exc).__name__}); escalating.",
            )
