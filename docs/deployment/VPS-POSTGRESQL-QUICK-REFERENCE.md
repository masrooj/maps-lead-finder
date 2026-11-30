# VPS PostgreSQL — Quick Reference

**Start here index:** [README.md](./README.md)

Short operational cheat sheet for **later / day-to-day** use.  
Full procedure: [VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md](./VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md).  
Tick-box manual steps: [VPS-POSTGRESQL-MANUAL-CHECKLIST.md](./VPS-POSTGRESQL-MANUAL-CHECKLIST.md).

This is for **future execution**. It does not mean the VPS is already live.

---

## Important paths

| Item | Path |
| --- | --- |
| Deployment package | `deployment/vps-postgres/` |
| Compose file | `deployment/vps-postgres/docker-compose.yml` |
| Env example | `deployment/vps-postgres/.env.vps.example` |
| Env (secrets, not committed) | `deployment/vps-postgres/.env.vps` |
| Postgres config | `deployment/vps-postgres/config/postgresql.conf` |
| Auth config | `deployment/vps-postgres/config/pg_hba.conf` |
| TLS files | `deployment/vps-postgres/certs/server.crt`, `server.key` |
| Backups dir | `deployment/vps-postgres/backups/` |
| SQL migrations | `app/migrations/` |
| Migration logic | `app/db.py` → `apply_migrations()` |
| Migration CLI | `deployment/vps-postgres/scripts/run_migrations.py` |
| Backup script | `deployment/vps-postgres/scripts/backup.sh` |
| Restore script | `deployment/vps-postgres/scripts/restore.sh` |
| Init DB/user script | `deployment/vps-postgres/scripts/init-db.sh` |
| Bootstrap script | `deployment/vps-postgres/scripts/bootstrap-vps.sh` |

Compose **service name:** `postgres`  
Docker **volume name:** `pg_data`  
Image: `postgres:16`

---

## VPS SSH

```bash
ssh YOUR_SSH_USER@YOUR_VPS_IP
cd /opt/maps-lead-finder/deployment/vps-postgres
```

---

## Docker Compose commands (on VPS)

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
docker compose --env-file .env.vps config
docker compose --env-file .env.vps up -d
docker compose --env-file .env.vps ps
docker compose --env-file .env.vps logs -f postgres
docker compose --env-file .env.vps restart postgres
```

Create app DB/role:

```bash
bash scripts/init-db.sh
```

---

## PostgreSQL health checks (on VPS)

```bash
set -a; source .env.vps; set +a
docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d postgres -c "SELECT 1;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d postgres -tA -c "SHOW server_version;"
```

---

## Backup command (on VPS)

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
bash scripts/backup.sh
```

Creates:

- `backups/<APP_DB_NAME>_<timestamp>.dump`
- `.sha256`
- `.toc`

Keeps newest 7 dumps.

---

## Restore command (on VPS)

```bash
bash scripts/restore.sh /absolute/path/to/backup.dump target_db_name
```

Overwrite existing DB (destructive):

```bash
bash scripts/restore.sh /absolute/path/to/backup.dump target_db_name --force-drop
```

Checksum is verified before restore. Without `--force-drop`, existing DBs are refused.

---

## Migration command (on VPS)

From **repo root**:

```bash
cd /opt/maps-lead-finder
export DATABASE_URL='postgresql+psycopg://APP_DB_USER:URL_ENCODED_PASSWORD@127.0.0.1:5432/APP_DB_NAME?sslmode=require'
export MIGRATIONS_EXPECT_DB='mapsleads'
export PYTHONPATH=/opt/maps-lead-finder
python3 deployment/vps-postgres/scripts/run_migrations.py
```

Requires:

- explicit `DATABASE_URL`
- exact `MIGRATIONS_EXPECT_DB`
- does not start FastAPI
- does not run `create_all`

Back up first: `bash deployment/vps-postgres/scripts/backup.sh`

---

## Vercel environment variable names

| Variable | Notes |
| --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://...?...sslmode=verify-full` preferred |
| `APP_SKIP_SCHEMA_INIT` | `true` in production |
| `APP_DB_POOL_SIZE` | `1` |
| `APP_DB_POOL_MAX_OVERFLOW` | `0` |
| `APP_DB_POOL_TIMEOUT_SECONDS` | `5` |
| `APP_DB_POOL_RECYCLE_SECONDS` | `120` |
| `APP_DB_POOL_PRE_PING` | `true` |

---

## Expected post-H1 production counts

| Table / check | Expected |
| --- | --- |
| businesses | 5,149 |
| activities | 7,965 |
| activity_log | 7,514 |
| stage_history | 4,738 |
| tasks | 580 |
| schema_migrations | 20 |
| migration head | `020_customer_response_engaged.sql` |

**Never** initialize from the old Phase G backup (628 businesses).

---

## Rollback

1. In Vercel, restore previous hosted `DATABASE_URL`.
2. Redeploy.
3. Verify `/api/health` and core workflows.
4. Keep VPS DB for investigation; do not delete old hosted DB until cutover is trusted.
