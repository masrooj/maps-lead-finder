# VPS PostgreSQL Documentation — Validation Report

**Ops start page:** [README.md](./README.md)  
This report is historical validation of the docs work. It is **not** a runbook.

**Date:** 2026-11-29  
**Task type:** Documentation only  
**Deployment performed:** No  
**Production accessed:** No  
**Application/code/scripts modified:** No

---

## Files created

1. `docs/deployment/VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md`
2. `docs/deployment/VPS-POSTGRESQL-QUICK-REFERENCE.md`
3. `docs/deployment/VPS-POSTGRESQL-DOCUMENTATION-REPORT.md` (this file)

No other repository files were modified for this documentation task.

---

## Repository files inspected

### Deployment package

- `deployment/vps-postgres/docker-compose.yml`
- `deployment/vps-postgres/.env.vps.example`
- `deployment/vps-postgres/README.md`
- `deployment/vps-postgres/.gitignore`
- `deployment/vps-postgres/config/postgresql.conf`
- `deployment/vps-postgres/config/pg_hba.conf`
- `deployment/vps-postgres/scripts/bootstrap-vps.sh`
- `deployment/vps-postgres/scripts/init-db.sh`
- `deployment/vps-postgres/scripts/backup.sh`
- `deployment/vps-postgres/scripts/restore.sh`
- `deployment/vps-postgres/scripts/run_migrations.py`

### Application / migration / config

- `app/db.py`
- `app/config.py`
- `app/main.py` (boot schema init / `APP_SKIP_SCHEMA_INIT` behavior)
- `app/boot_data.py` (via prior known wiring of `run_boot_schema_init`)
- `app/migrations/` (20 files, head `020_customer_response_engaged.sql`)
- `.env.example`
- `docker-compose.yml` (local stack; service `db`, image `postgres:16-alpine`)
- `vercel.json`
- Root `README.md`

---

## Commands / contracts verified against source

| Item | Verified value |
| --- | --- |
| Compose service name | `postgres` |
| Image | `postgres:16` |
| Volume | `pg_data` |
| Env file | `.env.vps` from `.env.vps.example` |
| Default bind | `PG_BIND_ADDRESS` default `127.0.0.1` |
| Port map | `${PG_BIND_ADDRESS}:${PG_PORT}:5432` |
| TLS files expected | `certs/server.crt`, `certs/server.key` |
| Init script | `bash scripts/init-db.sh` |
| Backup script | `bash scripts/backup.sh` |
| Restore usage | `bash scripts/restore.sh /abs/path.dump target_db [--force-drop]` |
| Restore checksum | requires `dump.sha256`, verifies before restore |
| Overwrite guard | refuses existing DB unless `--force-drop` |
| Migration CLI | `python3 deployment/vps-postgres/scripts/run_migrations.py` |
| Migration required env | `DATABASE_URL`, `MIGRATIONS_EXPECT_DB` |
| Migration apply function | `app.db.apply_migrations()` |
| Tracking table | `schema_migrations` |
| App DB URL env | `DATABASE_URL` |
| URL format in project docs/examples | `postgresql+psycopg://...` |
| Pool env vars | `APP_DB_POOL_SIZE`, `APP_DB_POOL_MAX_OVERFLOW`, `APP_DB_POOL_TIMEOUT_SECONDS`, `APP_DB_POOL_RECYCLE_SECONDS`, `APP_DB_POOL_PRE_PING` |
| Skip schema init | `APP_SKIP_SCHEMA_INIT=true` |
| Firewall helper | `scripts/bootstrap-vps.sh` opens 5432 only if `PG_ALLOW_CIDR` set |

---

## Path existence checks

Confirmed present before documenting:

- `deployment/vps-postgres/` package files listed above
- `app/migrations/` contains 20 SQL files
- Scripts referenced in the guide exist under `deployment/vps-postgres/scripts/`

---

## Unverified manual prerequisites (not inventable from repo)

These must be done by the operator when executing the guide later:

1. Purchase/select an actual VPS provider and region.
2. Confirm the live Vercel Function Region from the Vercel dashboard (`vercel.json` does not set a region).
3. Confirm whether the current Vercel plan provides static outbound IPs.
4. Obtain/install a real hostname TLS certificate (Let's Encrypt or equivalent).
5. Install Python packages on the VPS for the migration runner if not already present (SQLAlchemy + psycopg at minimum).
6. Provider-level cloud firewall rules (if the VPS vendor has a separate firewall from UFW).
7. Actual production dump creation and transfer (not performed by this documentation task).

---

## Explicit non-actions (confirmation)

- No VPS purchase or SSH into production servers.
- No Docker deployment run as part of this documentation task.
- No production database connection, dump, restore, or migration.
- No Vercel environment variable changes.
- No application code changes.
- No historical migration file changes.
- No new migration framework.
- No GitHub Actions / CI deploy automation added.

---

## Conclusion

The three documentation files are ready for future operator use. They match the current repository package under `deployment/vps-postgres/` and the existing custom SQL migration system. Remaining blockers are operational/manual (hosting account, DNS/TLS, Vercel plan/region confirmation), not missing documentation structure.
