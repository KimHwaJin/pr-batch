"""Engine/session construction shared by the API and workers."""

from datetime import datetime

from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings


def connect_args(
    settings: Settings, statement_ms: int, connect_seconds: int = 5
) -> dict[str, object]:
    """Server-side timeouts so no session waits forever, and TCP
    keepalives so a silently dropped connection is noticed."""
    options = " ".join(
        f"-c {name}={value}"
        for name, value in (
            ("statement_timeout", statement_ms),
            ("lock_timeout", settings.db_lock_timeout_seconds * 1000),
            (
                "idle_in_transaction_session_timeout",
                settings.db_idle_in_transaction_seconds * 1000,
            ),
        )
    )
    return {
        "connect_timeout": connect_seconds,
        "options": options,
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
    }


def create_db_engine(settings: Settings) -> Engine:
    return create_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=10,
        connect_args=connect_args(
            settings, settings.db_statement_timeout_seconds * 1000
        ),
    )


def create_probe_engine(settings: Settings) -> Engine:
    """One connection of its own for /readyz, so a busy request pool
    cannot make the probe wait (and the pod look dead)."""
    return create_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
        pool_size=1,
        max_overflow=0,
        pool_timeout=1,
        connect_args=connect_args(settings, 2000, connect_seconds=2),
    )


def create_sessions(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def database_now(session: Session) -> datetime:
    """Database clock; all scheduling and lease decisions use it."""
    result = session.scalar(select(func.clock_timestamp()))
    assert isinstance(result, datetime)
    return result
