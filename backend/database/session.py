"""
Database Session and Engine Configuration
=========================================
Supports SQLite locally and PostgreSQL/Supabase via DATABASE_URL environment variable.
"""

import os
from pathlib import Path
from typing import Generator
from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from .models import Base

load_dotenv()

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "garmin_data.db"

def get_clean_database_url() -> str:
    raw = (os.getenv("DATABASE_URL") or "").strip()
    # Strip accidental variable name prefix (e.g. DATABASE_URL=...)
    if raw.startswith("DATABASE_URL="):
        raw = raw[len("DATABASE_URL="):].strip()
    # Strip any surrounding quotes (single or double)
    while len(raw) >= 2 and ((raw[0] == '"' and raw[-1] == '"') or (raw[0] == "'" and raw[-1] == "'")):
        raw = raw[1:-1].strip()
    if not raw:
        return f"sqlite:///{DEFAULT_DB_PATH.as_posix()}"
    if raw.startswith("postgres://"):
        raw = raw.replace("postgres://", "postgresql+psycopg2://", 1)
    elif raw.startswith("postgresql://") and not raw.startswith("postgresql+"):
        raw = raw.replace("postgresql://", "postgresql+psycopg2://", 1)
    return raw

DATABASE_URL = get_clean_database_url()
is_sqlite = DATABASE_URL.startswith("sqlite")

engine_kwargs = {}
if is_sqlite:
    engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    engine_kwargs["pool_pre_ping"] = True

engine = create_engine(DATABASE_URL, **engine_kwargs)

# Enable foreign keys for SQLite
if is_sqlite:
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def init_db():
    """Create tables, add new columns and run pending data migrations (idempotent)."""
    from .migrations import ensure_schema
    ensure_schema(engine, SessionLocal)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency for database sessions."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

