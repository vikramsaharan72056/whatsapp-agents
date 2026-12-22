"""Database engine and session handling (SQLAlchemy 2)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """SQLite returns timestamps without a time zone; they are stored as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def build_engine(database_url: str, *, pool_size: int = 10, max_overflow: int = 10) -> Engine:
    if database_url.startswith("sqlite"):
        db_path = database_url.removeprefix("sqlite:///")
        if db_path and db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(database_url, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        return engine
    # A busy conversation holds up to two connections: its sender lock (held
    # while the LLM thinks) and a short unit of work. Inbox caps concurrent
    # conversations to fit this pool (see Inbox.max_concurrent_for).
    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
    )


class Database:
    def __init__(self, database_url: str, *, pool_size: int = 10, max_overflow: int = 10) -> None:
        self.engine = build_engine(database_url, pool_size=pool_size, max_overflow=max_overflow)
        self.max_connections = pool_size + max_overflow
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def session(self) -> Iterator[Session]:
        """One unit of work: commits on success, rolls back on any error."""
        session = self._sessions()
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    def create_all(self) -> None:
        """Create tables directly. Used by tests and local SQLite runs;
        deployed environments run Alembic migrations instead."""
        # Import models so their tables are registered on Base.metadata.
        from app import models  # noqa: F401

        Base.metadata.create_all(self.engine)
