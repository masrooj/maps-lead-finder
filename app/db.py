"""Database engine, session, and numbered SQL migrations (Postgres only)."""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import DATABASE_URL

if DATABASE_URL.lower().startswith("sqlite:"):
    raise RuntimeError("SQLite is disabled — use Postgres DATABASE_URL")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


engine = create_engine(
    DATABASE_URL,
    # Keep defaults backward compatible; tune per-environment with APP_DB_POOL_* env vars.
    pool_pre_ping=_env_bool("APP_DB_POOL_PRE_PING", False),
    pool_size=_env_int("APP_DB_POOL_SIZE", 5),
    max_overflow=_env_int("APP_DB_POOL_MAX_OVERFLOW", 5),
    pool_recycle=_env_int("APP_DB_POOL_RECYCLE_SECONDS", 300),
    pool_timeout=_env_int("APP_DB_POOL_TIMEOUT_SECONDS", 30),
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class Base(DeclarativeBase):
    pass


def sql_statements(script: str) -> list[str]:
    lines = [line for line in script.splitlines() if not line.strip().startswith("--")]
    return [part.strip() for part in "\n".join(lines).split(";") if part.strip()]


# Stable advisory lock key for schema migrations (multi-worker boot race).
_MIGRATION_LOCK_KEY = 872014021


def apply_migrations() -> dict[str, list[str]]:
    """Apply numbered SQL migrations in filename order.

    Returns:
        {"already_applied": [...], "applied_now": [...], "pending_after": [...]}

    Notes:
    - Takes a Postgres session advisory lock so concurrent workers (uvicorn --workers N,
      overlapping boot/cron) do not double-insert into schema_migrations.
    - Each migration file is executed in one DB transaction via engine.begin().
    - On any SQL error, that migration transaction is rolled back and execution stops.
    - A migration is recorded in schema_migrations only after all its statements succeed.
    - Version insert is idempotent (ON CONFLICT DO NOTHING) as a second guard.
    """
    try:
        MIGRATIONS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        # Packaged migrations already exist on read-only deploys (Vercel).
        if not MIGRATIONS_DIR.is_dir():
            raise
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version VARCHAR(255) PRIMARY KEY, "
                "applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
            )
        )

    files = [path.name for path in sorted(MIGRATIONS_DIR.glob("*.sql"))]
    already_applied: list[str] = []
    applied_now: list[str] = []
    applied: set[str] = set()

    # Session-level lock: held across per-file commits; blocks other migrator processes.
    lock_conn = engine.connect()
    try:
        lock_conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": _MIGRATION_LOCK_KEY})
        lock_conn.commit()
        applied = {
            row[0]
            for row in lock_conn.execute(text("SELECT version FROM schema_migrations"))
        }
        already_applied = [name for name in files if name in applied]

        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in applied:
                continue
            statements = sql_statements(path.read_text(encoding="utf-8"))
            with engine.begin() as conn:
                for statement in statements:
                    conn.execute(text(statement))
                conn.execute(
                    text(
                        "INSERT INTO schema_migrations (version) VALUES (:version) "
                        "ON CONFLICT (version) DO NOTHING"
                    ),
                    {"version": path.name},
                )
            applied_now.append(path.name)
            applied.add(path.name)
    finally:
        try:
            lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _MIGRATION_LOCK_KEY})
            lock_conn.commit()
        except Exception:
            pass
        lock_conn.close()

    pending_after = [name for name in files if name not in applied]
    return {
        "already_applied": already_applied,
        "applied_now": applied_now,
        "pending_after": pending_after,
    }


def migration_status() -> dict:
    files = [path.name for path in sorted(MIGRATIONS_DIR.glob("*.sql"))]
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT version, applied_at FROM schema_migrations ORDER BY version")).all()
    applied = []
    for version, applied_at in rows:
        if applied_at is None:
            stamp = ""
        elif hasattr(applied_at, "isoformat"):
            stamp = applied_at.isoformat()
        else:
            stamp = str(applied_at)
        applied.append({"version": version, "applied_at": stamp})
    applied_names = {item["version"] for item in applied}
    return {"applied": applied, "pending": [name for name in files if name not in applied_names]}
