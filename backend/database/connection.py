"""Database engine, session factory, transaction helpers, and explicit initialization."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from backend.database.base import Base

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SQLITE_PATH = BACKEND_DIR / "data" / "cargame.db"


def get_database_url(database_url: Optional[str] = None) -> str:
    """Resolve database URL from argument, DATABASE_URL env var, or local SQLite default."""
    if database_url:
        return database_url
    env_url = os.environ.get("DATABASE_URL", "").strip()
    if env_url:
        return env_url
    return f"sqlite:///{DEFAULT_SQLITE_PATH.as_posix()}"


def _configure_sqlite_engine(engine: Engine) -> None:
    """Enable foreign keys, WAL mode, and busy_timeout for SQLite connections."""

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        cursor.close()


def create_db_engine(
    database_url: Optional[str] = None,
    echo: Optional[bool] = None,
    ensure_sqlite_dir: bool = True,
) -> Engine:
    """Create a SQLAlchemy engine without creating tables automatically."""
    url = get_database_url(database_url)
    if echo is None:
        echo = os.environ.get("DB_ECHO", "").strip().lower() in ("1", "true", "yes")

    is_sqlite = url.startswith("sqlite:")
    kwargs: Dict[str, Any] = {"echo": echo, "future": True}

    if is_sqlite:
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15.0}
        if not url.endswith(":memory:") and "mode=memory" not in url:
            kwargs["poolclass"] = NullPool
        if ensure_sqlite_dir and not url.endswith(":memory:") and "mode=memory" not in url:
            raw_path = url.replace("sqlite:///", "", 1)
            if raw_path:
                Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    else:
        pool_size = int(os.environ.get("DB_POOL_SIZE", "5"))
        max_overflow = int(os.environ.get("DB_MAX_OVERFLOW", "10"))
        kwargs["pool_size"] = pool_size
        kwargs["max_overflow"] = max_overflow
        kwargs["pool_pre_ping"] = True

    engine = create_engine(url, **kwargs)
    if is_sqlite:
        _configure_sqlite_engine(engine)
    return engine


class DatabaseManager:
    """Explicit database lifecycle, session factory, and transaction manager."""

    def __init__(self, database_url: Optional[str] = None, echo: Optional[bool] = None) -> None:
        self.database_url = get_database_url(database_url)
        self.engine = create_db_engine(self.database_url, echo=echo)
        self.SessionLocal = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
            class_=Session,
        )

    def init_db(self) -> None:
        """Explicitly create all ORM tables (for local dev/tests; use Alembic in prod)."""
        import backend.database.models  # noqa: F401

        Base.metadata.create_all(bind=self.engine)

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Yield a SQLAlchemy session and close it on exit."""
        db = self.SessionLocal()
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """Yield a transactional session that commits on success and rolls back on error."""
        db = self.SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def health_check(self) -> Dict[str, Any]:
        """Verify database connectivity with SELECT 1."""
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return {"ok": True, "dialect": self.engine.dialect.name}
        except Exception as exc:
            return {"ok": False, "dialect": self.engine.dialect.name, "error": str(exc)}

    def dispose(self) -> None:
        """Dispose engine connection pool."""
        self.engine.dispose()
