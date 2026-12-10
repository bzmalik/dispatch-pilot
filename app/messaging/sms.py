"""Outbound SMS.

Same pattern as the LLM client: a small protocol, a real provider, and a
dev/test stand-in. TwilioSender talks to the REST API directly with httpx —
no SDK dependency for one endpoint.
"""

from typing import Protocol

import httpx

from app.core.config import get_settings


class SMSSender(Protocol):
    def send(self, to: str, body: str) -> str:
        """Send a message; return the provider's message id."""
        ...


# DESIGN DECISION: raw REST via httpx instead of the twilio SDK. We use one
# endpoint (send message); the SDK would add a dependency, its own retry/
# logging opinions, and nothing we need. The seam for swapping providers is
# the SMSSender protocol above, not a vendor library.
class TwilioSender:
    def __init__(self):
        s = get_settings()
        self._sid = s.twilio_account_sid
        self._token = s.twilio_auth_token
        self._from = s.twilio_from_number

    def send(self, to: str, body: str) -> str:
        resp = httpx.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{self._sid}/Messages.json",
            auth=(self._sid, self._token),
            data={"From": self._from, "To": to, "Body": body},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()["sid"]


class ConsoleSender:
    """Dev default when Twilio creds are absent: print instead of send.

    DESIGN DECISION: it also records every send in `self.sent`, which makes it
    the test spy for free — the M3/M4 tests assert on recipients and bodies
    without any mocking framework. One class serves dev UX and test
    observability because they want the same thing: visibility.
    """

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send(self, to: str, body: str) -> str:
        self.sent.append((to, body))
        print(f"[SMS -> {to}] {body}")
        return f"console-{len(self.sent)}"


def default_sender() -> SMSSender:
    s = get_settings()
    if s.twilio_account_sid and s.twilio_auth_token and s.twilio_from_number:
        return TwilioSender()
    return ConsoleSender()
