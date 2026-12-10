"""Async database engine and session management."""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(get_settings().database_url, echo=False)
# DESIGN DECISION: expire_on_commit=False. Pipeline functions commit and then
# keep using their ORM objects (e.g. reading request.status to build the API
# response). With the default (True), every attribute access after commit
# triggers a lazy refresh — which, under asyncio, raises MissingGreenlet
# unless you're inside an await. Turning it off trades "always fresh after
# commit" (which we don't need — each request handler is short-lived) for
# predictable, sync-safe attribute access.
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped session."""
    async with SessionLocal() as session:
        yield session
