"""Triage agent (M1, spec P0-2).

Classifies an inbound service request: trade type, urgency, extracted
entities, plus a confidence score. Design rules:

1. Structured output only — the model is forced through a JSON schema
   (Anthropic tool-use with tool_choice), then re-validated by Pydantic.
   A malformed response is treated as low confidence, never guessed at.
2. Bias toward over-triage: a false "emergency" costs a phone call; a
   missed emergency costs a customer (or worse). The prompt encodes this.
3. The LLM client is injected, so tests and the eval harness can swap in
   fakes or different models without touching logic.
"""

from typing import Protocol

from pydantic import BaseModel, Field, ValidationError

from app.core.config import get_settings
from app.core.lifecycle import TradeType, Urgency


class ExtractedFields(BaseModel):
    address: str | None = None
    symptom: str | None = None
    equipment: str | None = None
    access_notes: str | None = None
    zip_code: str | None = None


class TriageOutput(BaseModel):
    is_service_request: bool = Field(
        description="False for spam, job applications, vendor sales pitches, gibberish."
    )
    trade_type: TradeType
    urgency: Urgency
    extracted: ExtractedFields = Field(default_factory=ExtractedFields)
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = Field(description="One or two sentences explaining the classification.")


SYSTEM_PROMPT = """You triage inbound service requests for a small trades business \
(HVAC, plumbing, electrical). Classify each request and extract structured fields.

Urgency definitions:
- emergency: active danger or rapidly worsening damage. Gas smell, carbon monoxide alarm, \
sparking/burning electrical, burst or actively leaking pipe, sewage backup, flooding, \
no heat during freezing weather, no cooling during extreme heat for vulnerable occupants.
- urgent: significant loss of function needing same/next-day service but not dangerous. \
No hot water, AC out in warm (not extreme) weather, major appliance circuit dead.
- routine: maintenance, tune-ups, estimates, minor drips, upgrades, inspections.

CRITICAL BIAS RULE: when torn between two urgency levels, choose the HIGHER one. \
A false emergency costs a phone call; a missed emergency can cost a life. Mentions of \
gas, carbon monoxide, sparks, smoke, active water flow, or vulnerable people \
(infants, elderly, medical equipment) in combination with a loss of service lean emergency.

Set is_service_request=false for spam, marketing, job applications, or messages with no \
identifiable service need. Set confidence honestly: below 0.75 means a human should review. \
Ambiguous, garbled, or multi-interpretation messages deserve LOW confidence."""


# DESIGN DECISION: the JSON schema is generated FROM the Pydantic model, not
# hand-written next to it. One source of truth: add a field to TriageOutput
# and both the model's contract and the validator update together — schema
# drift between "what we ask for" and "what we accept" becomes impossible.
TRIAGE_TOOL = {
    "name": "record_triage",
    "description": "Record the triage classification for a service request.",
    "input_schema": TriageOutput.model_json_schema(),
}


# DESIGN DECISION: a 3-line Protocol instead of an agent framework. The agent
# needs exactly one capability — "given system + text + schema, return a dict"
# — so that's the whole interface. Payoffs: tests inject FakeClient and cover
# every routing branch with zero network; the eval harness can swap models by
# swapping clients; and there's no framework abstraction to explain away in an
# interview. Structural typing (Protocol) means fakes don't even need to
# inherit from anything.
class LLMClient(Protocol):
    """Minimal interface the agent needs — satisfied by Anthropic SDK wrapper or fakes."""

    def classify(self, system: str, user_text: str, tool: dict) -> dict: ...


class AnthropicClient:
    def __init__(self, api_key: str | None = None, model: str | None = None):
        import anthropic

        settings = get_settings()
        self._client = anthropic.Anthropic(api_key=api_key or settings.anthropic_api_key)
        self._model = model or settings.triage_model

    def classify(self, system: str, user_text: str, tool: dict) -> dict:
        response = self._client.messages.create(
            model=self._model,
            max_tokens=1024,
            system=system,
            messages=[{"role": "user", "content": f"Service request:\n\n{user_text}"}],
            tools=[tool],
            # DESIGN DECISION: tool_choice forces the model through the schema.
            # Without it, the model may reply in prose and structured output
            # becomes a parsing exercise; with it, malformed output is a typed,
            # catchable failure instead of a regex problem.
            tool_choice={"type": "tool", "name": tool["name"]},
        )
        for block in response.content:
            if block.type == "tool_use":
                return block.input
        raise ValueError("No tool_use block in response")


class TriageAgent:
    def __init__(self, client: LLMClient, model_version: str | None = None):
        self._client = client
        self.model_version = model_version or get_settings().triage_model

    def classify(self, raw_text: str) -> TriageOutput:
        """Classify a request. Any structural failure degrades to a
        zero-confidence escalation rather than raising into the pipeline."""
        try:
            payload = self._client.classify(SYSTEM_PROMPT, raw_text, TRIAGE_TOOL)
            return TriageOutput.model_validate(payload)
        except (ValidationError, ValueError, KeyError) as exc:
            # DESIGN DECISION: infrastructure failures inherit the safety bias.
            # A malformed model response tells us nothing about the request —
            # and "no information" about a message that might say "gas leak"
            # must not default to routine. confidence=0.0 guarantees the gate
            # escalates it; urgency=URGENT (not EMERGENCY) keeps a human in the
            # loop quickly without paging the on-call tech for what is probably
            # an API hiccup. The agent returns a value rather than raising so
            # one bad response can't take down the intake pipeline.
            return TriageOutput(
                is_service_request=True,  # assume real until a human says otherwise
                trade_type=TradeType.OTHER,
                urgency=Urgency.URGENT,   # over-triage bias applies to failures too
                confidence=0.0,
                reasoning=f"Triage output invalid ({type(exc).__name__}); escalating.",
            )
