# VPS PostgreSQL — Manual Checklist (Do Not Skip)

**Start here index:** [README.md](./README.md)

Use this checklist while executing the cutover. Tick boxes as you go.  
Open the full guide only when a step needs explanation.

Full guide: [VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md](./VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md)  
Quick commands: [VPS-POSTGRESQL-QUICK-REFERENCE.md](./VPS-POSTGRESQL-QUICK-REFERENCE.md)

**This is for future execution.** Checking a box here does not mean the step is already done.

Mark each item only after you personally complete it.

---

## Absolute do-not-miss rules

- [ ] I will **not** use the old Phase G backup (628 businesses).
- [ ] I will create a **fresh post-H1** dump from current production.
- [ ] I will **not** change Vercel `DATABASE_URL` before VPS restore verification.
- [ ] I will **not** open PostgreSQL port 5432 before TLS + strong passwords are ready.
- [ ] I will **not** run `restore.sh ... --force-drop` without confirming the target DB name.
- [ ] I will keep the old hosted/Prisma database until VPS cutover is trusted.
- [ ] I will keep dump + SHA-256 offline (not only on the VPS).

Expected post-H1 counts:

| Check | Expected |
| --- | ---: |
| businesses | 5,149 |
| activities | 7,965 |
| activity_log | 7,514 |
| stage_history | 4,738 |
| tasks | 580 |
| schema_migrations | 20 |
| migration head | `020_customer_response_engaged.sql` |

---

## 0) Before buying anything

- [ ] Opened Vercel → Project → Settings → Functions / Regions
- [ ] Wrote down exact Vercel Function Region (do not guess; `vercel.json` has no region)
- [ ] Checked whether my Vercel plan has static outbound IPs
- [ ] Chose security mode:
  - [ ] Static IPs available → firewall allowlist by CIDR
  - [ ] No static IPs → TLS + SCRAM + strong secrets + least-privilege role
- [ ] Chose DB hostname (example: `db.yourdomain.com`)
- [ ] Saved privately (password manager, not git):
  - [ ] Vercel region
  - [ ] Planned VPS region (near Vercel)
  - [ ] Planned hostname
  - [ ] Static-IP yes/no decision

---

## 1) Buy / prepare VPS

- [ ] Purchased Ubuntu **24.04 LTS** VPS
- [ ] Specs checked: ~2 vCPU, **2 GB RAM min**, 40–80 GB SSD, public IPv4
- [ ] Budget around USD 5–10/month
- [ ] Saved privately:
  - [ ] Public IP
  - [ ] SSH username
  - [ ] SSH key/password
  - [ ] Provider name + region
- [ ] Confirmed provider web/console rescue access exists (lockout recovery)

---

## 2) First login and host setup

- [ ] SSH works: `ssh USER@IP`
- [ ] Ubuntu updated
- [ ] `deployment/vps-postgres/` is on the VPS (git clone or scp)
- [ ] Docker Engine installed
- [ ] Docker Compose plugin installed
- [ ] Verified: `docker --version`
- [ ] Verified: `docker compose version`
- [ ] UFW allows SSH
- [ ] Port **5432 still closed** at this stage
- [ ] SSH hardened (keys preferred)
- [ ] Password login disabled only after key login works

Package path on VPS (recommended):

```text
/opt/maps-lead-finder/deployment/vps-postgres
```

---

## 3) Configure package before first start

Working directory:

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
```

- [ ] Copied env: `cp .env.vps.example .env.vps`
- [ ] Set strong `POSTGRES_SUPERUSER_PASSWORD`
- [ ] Set strong `APP_DB_PASSWORD`
- [ ] Confirmed `APP_DB_NAME` (default example: `mapsleads`)
- [ ] Confirmed `APP_DB_USER` (default example: `mapsleads_app`)
- [ ] Left `PG_BIND_ADDRESS=127.0.0.1` for first start
- [ ] Set permissions:
  - [ ] `chmod 600 .env.vps`
  - [ ] `chmod 700 certs backups`
  - [ ] `chmod +x scripts/*.sh`
- [ ] Confirmed `.env.vps` is **not** committed to git

---

## 4) DNS + TLS (required before Vercel cutover)

- [ ] Created DNS A record: hostname → VPS IP
- [ ] Verified DNS resolves to VPS IP (`dig +short ...`)
- [ ] Issued real TLS certificate for the hostname (Let's Encrypt preferred)
- [ ] Placed cert files:
  - [ ] `certs/server.crt`
  - [ ] `certs/server.key`
- [ ] Ran `chmod 600 certs/server.key`
- [ ] Restarted Postgres after installing/replacing certs

Preferred client mode later: `sslmode=verify-full`  
Temporary fallback only if needed: `sslmode=require`

---

## 5) Start PostgreSQL and create app role/db

- [ ] Validated Compose: `docker compose --env-file .env.vps config`
- [ ] Started: `docker compose --env-file .env.vps up -d`
- [ ] Container healthy: `docker compose --env-file .env.vps ps`
- [ ] Logs look normal: `docker compose --env-file .env.vps logs -f postgres`
- [ ] PostgreSQL version is 16.x
- [ ] Docker volume `pg_data` exists
- [ ] Ran `bash scripts/init-db.sh`
- [ ] Confirmed non-superuser app role created (`NOSUPERUSER`)

Compose service name: `postgres`  
Volume name: `pg_data`  
Image: `postgres:16`

---

## 6) Fresh production dump (laptop / trusted machine)

- [ ] Connected read-only to **current** production DB
- [ ] Verified source counts match the expected table above
- [ ] Created fresh custom-format dump (new file)
- [ ] Created SHA-256 checksum file
- [ ] Created TOC listing (`pg_restore --list`)
- [ ] Verified checksum locally: `sha256sum -c ...`
- [ ] Stored a second offline copy of dump + checksum
- [ ] Did **not** use Phase G 628-business dump
- [ ] Did **not** modify/overwrite current production DB

Suggested dump names:

```text
mapsleads_prod_post_h1.dump
mapsleads_prod_post_h1.dump.sha256
```

---

## 7) Transfer + restore on VPS

- [ ] SCP dump + `.sha256` to VPS
- [ ] Re-checked checksum on VPS
- [ ] Restored first into check DB: `mapsleads_restore_check`
- [ ] Verified check-DB counts (5149 / 7965 / 7514 / 4738 / 580 / 20)
- [ ] Verified migration head = `020_customer_response_engaged.sql`
- [ ] Verified no null/blank `place_id`
- [ ] Verified no duplicate `place_id`
- [ ] Only then restored into final app DB (`APP_DB_NAME`, usually `mapsleads`)
- [ ] Used `--force-drop` only after confirming overwrite intent
- [ ] Re-verified final DB counts and integrity
- [ ] Left old hosted/Prisma DB untouched

Restore command shape:

```bash
bash scripts/restore.sh /absolute/path/to/backup.dump target_db_name
# destructive overwrite only when intentional:
bash scripts/restore.sh /absolute/path/to/backup.dump target_db_name --force-drop
```

---

## 8) Open remote access for Vercel

- [ ] Changed `.env.vps` to `PG_BIND_ADDRESS=0.0.0.0`
- [ ] Recreated/restarted Compose
- [ ] Configured firewall intentionally:
  - [ ] Static IP path: allow only known CIDR to 5432
  - [ ] No static IP path: accepted broader 5432 exposure with TLS + strong auth
- [ ] Checked provider cloud firewall (if separate from UFW)
- [ ] Tested external TLS login successfully **before** changing Vercel

Do not skip the external connectivity test.

---

## 9) Vercel cutover

- [ ] URL-encoded the app DB password
- [ ] Built final `DATABASE_URL` (`postgresql+psycopg://...`)
- [ ] Prefer `sslmode=verify-full` (fallback `require` only if needed)
- [ ] Saved old Vercel `DATABASE_URL` privately for rollback
- [ ] Set Vercel env vars:
  - [ ] `DATABASE_URL`
  - [ ] `APP_SKIP_SCHEMA_INIT=true`
  - [ ] `APP_DB_POOL_SIZE=1`
  - [ ] `APP_DB_POOL_MAX_OVERFLOW=0`
  - [ ] `APP_DB_POOL_TIMEOUT_SECONDS=5`
  - [ ] `APP_DB_POOL_RECYCLE_SECONDS=120`
  - [ ] `APP_DB_POOL_PRE_PING=true`
- [ ] Redeployed Vercel
- [ ] Checked `/api/health`
- [ ] Logged in successfully
- [ ] Smoke-tested Discover
- [ ] Smoke-tested Contact Queue
- [ ] Smoke-tested Pipeline
- [ ] Smoke-tested Tasks
- [ ] If broken: restored previous `DATABASE_URL` + redeployed immediately

---

## 10) After cutover is healthy

- [ ] Enabled daily cron for `scripts/backup.sh`
- [ ] Confirmed a new backup `.dump` + `.sha256` appeared
- [ ] Copied backups off the VPS to separate storage
- [ ] Ran one restore drill into a throwaway DB name
- [ ] Kept old hosted DB until confidence period ends
- [ ] Only later: retire old hosted DB

Same-VPS backups alone are **not** disaster recovery.

---

## 11) Every future migration (repeat checklist)

- [ ] Created next numbered SQL file under `app/migrations/`
- [ ] Tested against local Docker PostgreSQL 16
- [ ] Committed and pushed migration + app code
- [ ] Deployed app to Vercel with `APP_SKIP_SCHEMA_INIT=true`
- [ ] Pulled updated code onto VPS
- [ ] Ran VPS backup first: `bash scripts/backup.sh`
- [ ] Confirmed Python deps exist on VPS for runner (SQLAlchemy + psycopg)
- [ ] Ran migration runner from repo root:

```bash
cd /opt/maps-lead-finder
export DATABASE_URL='postgresql+psycopg://APP_DB_USER:URL_ENCODED_PASSWORD@127.0.0.1:5432/APP_DB_NAME?sslmode=require'
export MIGRATIONS_EXPECT_DB='mapsleads'
export PYTHONPATH=/opt/maps-lead-finder
python3 deployment/vps-postgres/scripts/run_migrations.py
```

- [ ] Reviewed runner output:
  - [ ] already applied
  - [ ] applied now
  - [ ] pending after = 0
- [ ] Verified app behavior after migration
- [ ] If failed: stopped, did not force-mark migration, restored from backup if needed

---

## 12) Final sign-off

- [ ] VPS Postgres 16 is healthy
- [ ] TLS is active
- [ ] Fresh post-H1 data verified on VPS
- [ ] Vercel connected and tested
- [ ] Rollback URL saved
- [ ] Daily backups running
- [ ] Off-server backup copy exists
- [ ] Future migration procedure understood and documented

Date completed: ______________  
Operator: ______________  
Rollback tested: Yes / No  
Off-server backup location: ______________
