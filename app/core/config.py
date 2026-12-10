"""Application configuration.

Everything configurable lives here and is driven by environment variables
(see .env.example). Defaults favor friction-free local development:
SQLite unless DATABASE_URL points at Postgres.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "DispatchPilot"
    debug: bool = True

    # DESIGN DECISION: SQLite as the default, Postgres via env override.
    # `pip install && pytest` must work with zero services running — for CI,
    # for a recruiter cloning the repo, and for fast local iteration. The
    # docker-compose file injects DATABASE_URL for the realistic stack. The
    # cost of supporting both surfaced one real bug (SQLite stripping tzinfo,
    # see TZDateTime in models.py) — which is exactly the kind of bug better
    # found in dev than in production.
    database_url: str = "sqlite+aiosqlite:///./dispatchpilot.db"

    redis_url: str = "redis://localhost:6379/0"

    # M1+: agents
    anthropic_api_key: str = ""
    triage_model: str = "claude-sonnet-4-6"
    # DESIGN DECISION: confidence thresholds live in config, not code, because
    # they are *tuning knobs*, not logic — the eval harness exists precisely to
    # justify moving them. Reply threshold (0.8) is stricter than triage (0.75)
    # deliberately: a mis-triage is corrected downstream by a human reading the
    # queue, but a mis-parsed reply immediately books a technician's time on the
    # wrong slot — the blast radius is bigger, so the bar is higher.
    triage_confidence_threshold: float = 0.75
    reply_confidence_threshold: float = 0.8

    # M3+: messaging
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""


# DESIGN DECISION: lru_cache makes settings a process-wide singleton, so the
# .env file is read once, not per-request — while tests can still call
# get_settings.cache_clear() to inject alternates if ever needed.
@lru_cache
def get_settings() -> Settings:
    return Settings()
