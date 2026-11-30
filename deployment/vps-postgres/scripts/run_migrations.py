#!/usr/bin/env python3
"""Run existing app.db.apply_migrations() without starting FastAPI."""
from __future__ import annotations

import os
import sys
from urllib.parse import urlsplit


def _redacted_target(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or "<unknown-host>"
    db_name = parts.path.lstrip("/") or "<unknown-db>"
    port = f":{parts.port}" if parts.port else ""
    return f"{host}{port}/{db_name}"


def _target_db_name(url: str) -> str:
    return (urlsplit(url).path or "").lstrip("/")


def main() -> int:
    explicit_url = (os.environ.get("DATABASE_URL") or "").strip()
    if not explicit_url:
        print(
            "[migration-runner] Refusing to run without explicit DATABASE_URL in environment.",
            file=sys.stderr,
        )
        return 2
    try:
        from app.config import DATABASE_URL
        from app.db import apply_migrations
    except Exception as exc:
        print(f"[migration-runner] Import failed: {exc}", file=sys.stderr)
        return 2

    target_db = _target_db_name(DATABASE_URL)
    if not target_db:
        print("[migration-runner] Refusing to run: DATABASE_URL has no database name.", file=sys.stderr)
        return 2
    if target_db in {"postgres", "template0", "template1"}:
        print(
            f"[migration-runner] Refusing to run against reserved database {target_db!r}.",
            file=sys.stderr,
        )
        return 2
    expected_db = (os.environ.get("MIGRATIONS_EXPECT_DB") or "").strip()
    if not expected_db:
        print(
            "[migration-runner] Refusing to run without MIGRATIONS_EXPECT_DB safeguard.",
            file=sys.stderr,
        )
        return 2
    if target_db != expected_db:
        print(
            f"[migration-runner] Refusing to run: target db {target_db!r} != MIGRATIONS_EXPECT_DB {expected_db!r}.",
            file=sys.stderr,
        )
        return 2

    print(f"[migration-runner] target={_redacted_target(DATABASE_URL)}")
    try:
        result = apply_migrations()
    except Exception as exc:
        print(f"[migration-runner] FAILED: {exc}", file=sys.stderr)
        return 1

    already = result.get("already_applied", [])
    applied_now = result.get("applied_now", [])
    pending = result.get("pending_after", [])
    print(f"[migration-runner] already_applied_count={len(already)}")
    for name in already:
        print(f"  - already: {name}")
    print(f"[migration-runner] applied_now_count={len(applied_now)}")
    for name in applied_now:
        print(f"  - applied: {name}")
    print(f"[migration-runner] pending_after_count={len(pending)}")
    for name in pending:
        print(f"  - pending: {name}")
    print("[migration-runner] Success.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
