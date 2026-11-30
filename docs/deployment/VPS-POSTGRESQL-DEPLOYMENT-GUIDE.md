# Maps Lead Finder — VPS PostgreSQL Deployment & Migration Guide

**Start here index:** [README.md](./README.md)  
**While executing:** tick [VPS-POSTGRESQL-MANUAL-CHECKLIST.md](./VPS-POSTGRESQL-MANUAL-CHECKLIST.md)  
**Later day-to-day:** use [VPS-POSTGRESQL-QUICK-REFERENCE.md](./VPS-POSTGRESQL-QUICK-REFERENCE.md)

**Status:** Future-execution manual. This guide does **not** mean a VPS has already been purchased or deployed.

**Scope:** Run **PostgreSQL 16 only** on a VPS with Docker Compose. Keep the Vanilla JS frontend and Python FastAPI backend on Vercel.

**Repository package:** `deployment/vps-postgres/`

---

## How to use this guide

- Follow parts in order the first time (A → M).
- Later, use [VPS-POSTGRESQL-QUICK-REFERENCE.md](./VPS-POSTGRESQL-QUICK-REFERENCE.md) for day-to-day commands.
- Labels used below:
  - **Local** = your laptop / trusted workstation
  - **VPS** = the Ubuntu server
  - **Read-only** = inspects state; does not change data
  - **Destructive** = can delete or overwrite data — stop and confirm before running

Never paste real passwords, tokens, or connection strings into git, screenshots, or chat logs.

---

## PART A — Architecture

### Final target architecture

| Layer | Where it runs | What it does |
| --- | --- | --- |
| Frontend (Vanilla JS) | Vercel | Browser UI (`app/static/`, templates) |
| Backend (FastAPI) | Vercel (`index.py` + `@vercel/python`) | APIs and business logic |
| Database | Your VPS | PostgreSQL 16 in Docker Compose |
| Data volume | Docker named volume `pg_data` | Survives container recreate/upgrade |
| Connection | Vercel env `DATABASE_URL` | App connects remotely over TLS |

**Important:** The VPS is database-only. Do **not** deploy FastAPI, frontend, Node.js, or other app services on the VPS.

### Mermaid diagram

```mermaid
flowchart LR
  User[Browser / Mobile client]
  VercelFE[Vercel - Vanilla JS frontend]
  VercelAPI[Vercel - FastAPI backend]
  VPS[VPS Ubuntu 24.04]
  PG[Docker service: postgres<br/>image postgres:16]
  Vol[(Docker volume: pg_data)]
  Backups[Host folder: deployment/vps-postgres/backups]

  User --> VercelFE
  User --> VercelAPI
  VercelFE --> VercelAPI
  VercelAPI -->|"DATABASE_URL<br/>TLS + SCRAM"| PG
  VPS --> PG
  PG --> Vol
  PG --> Backups
```

### How the app finds the database

- Env var name: `DATABASE_URL` (loaded in `app/config.py`).
- Engine and pool live in `app/db.py`.
- Schema changes use numbered SQL files in `app/migrations/` plus tracking table `schema_migrations`.
- Manual production migrations use `deployment/vps-postgres/scripts/run_migrations.py`, which calls `app.db.apply_migrations()` and does **not** start FastAPI or call `Base.metadata.create_all()`.

---

## PART B — VPS purchasing

### Recommended specification (USD 5–10/month)

| Item | Recommendation |
| --- | --- |
| OS | Ubuntu 24.04 LTS |
| CPU | 2 vCPU preferred (1 vCPU possible if quiet) |
| RAM | 2 GB minimum |
| Disk | 40–80 GB SSD |
| Network | Public IPv4 required |
| Role | PostgreSQL only |

Providers in this price range change often. Pick any reputable VPS with the specs above. Prefer a region close to your Vercel function region.

### How to check your Vercel function region (do not guess)

1. Open [Vercel Dashboard](https://vercel.com/).
2. Open this project.
3. Go to **Settings → Functions** (or **Settings → General / Regions**, depending on Vercel UI version).
4. Note the configured Function Region (for example `iad1`, `sfo1`, etc.).
5. Choose a VPS region geographically near that region.

The repository `vercel.json` does **not** declare a region, so the dashboard is the source of truth.

### Save after purchase

Write these down in a private password manager (not in git):

- Public IPv4
- SSH username (often `root` or `ubuntu`)
- Hostname (optional DNS name such as `db.example.com`)
- Provider name and region
- Login method (password or SSH key)

---

## PART C — Initial VPS setup

> Goal: install Docker safely. Do **not** open PostgreSQL to the internet yet.

### C1. Connect with SSH

**VPS**

```bash
ssh YOUR_SSH_USER@YOUR_VPS_IP
```

What this does: opens a remote shell on the VPS.

Expected: you land in a shell prompt.  
Error: `Permission denied` → wrong user/key/password. Fix SSH auth before continuing.

### C2. Update Ubuntu

**VPS**

```bash
sudo apt update
sudo apt upgrade -y
```

What this does: refreshes package lists and installs security updates.

### C3–C5. Install Docker Engine + Compose plugin (preferred package path)

This repository already provides an installer helper:

`deployment/vps-postgres/scripts/bootstrap-vps.sh`

It installs Docker Engine, Compose plugin, `ufw`, and `fail2ban`, enables UFW with SSH allowed, and **does not open port 5432 unless `PG_ALLOW_CIDR` is set**.

#### Option A — use the repository script after the package is on the VPS

If `deployment/vps-postgres/` is already present:

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
# Optional later: export PG_ALLOW_CIDR="203.0.113.10/32"
sudo bash scripts/bootstrap-vps.sh
```

#### Option B — install Docker manually first (before cloning)

**VPS**

```bash
sudo apt update
sudo apt install -y ca-certificates curl gnupg ufw fail2ban
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable docker
sudo systemctl start docker
```

### C6. Verify Docker

**VPS (read-only)**

```bash
docker --version
docker compose version
sudo docker run --rm hello-world
```

Expected: version numbers print, and `hello-world` prints a success message.

### C7. Create a dedicated deployment directory

**VPS**

```bash
sudo mkdir -p /opt/maps-lead-finder
sudo chown "$USER":"$USER" /opt/maps-lead-finder
cd /opt/maps-lead-finder
```

What this does: creates a stable home for the repo and the DB package.

### C8. Basic firewall + SSH hardening (before opening PostgreSQL)

**VPS**

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw status
sudo ufw enable
```

What this does:

- Blocks unexpected inbound traffic.
- Keeps SSH available.
- Leaves PostgreSQL closed until TLS + credentials + intentional firewall rule are ready.

**Manual prerequisite — SSH hardening (provider-specific):**

- Prefer SSH keys over passwords.
- Disable password login only after key login works.
- Consider changing default SSH port only if you understand the firewall impact.
- Keep a provider console / rescue access path before locking yourself out.

Do **not** run `ufw allow 5432/tcp` yet.

---

## PART D — Upload existing deployment package

Use the existing folder:

`deployment/vps-postgres/`

Do not invent a second Compose stack.

### D1. Transfer the repository

#### Method 1 — Git clone (**VPS**)

```bash
cd /opt/maps-lead-finder
git clone YOUR_REPO_URL .
cd deployment/vps-postgres
```

#### Method 2 — SCP from laptop (**Local**)

```bash
scp -r ./deployment/vps-postgres YOUR_SSH_USER@YOUR_VPS_IP:/opt/maps-lead-finder/deployment/
```

Then on VPS:

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
```

### D2. Create `.env.vps` from the real example

**VPS**

```bash
cp .env.vps.example .env.vps
nano .env.vps
```

Actual example keys (from `.env.vps.example`):

| Variable | Purpose |
| --- | --- |
| `POSTGRES_SUPERUSER` | Superuser inside container (default example: `postgres`) |
| `POSTGRES_SUPERUSER_PASSWORD` | Superuser password (set a strong secret) |
| `APP_DB_NAME` | Application database (example: `mapsleads`) |
| `APP_DB_USER` | Non-superuser app role (example: `mapsleads_app`) |
| `APP_DB_PASSWORD` | App role password (set a strong secret) |
| `PG_BIND_ADDRESS` | Host bind address (default `127.0.0.1`) |
| `PG_PORT` | Host port mapped to container `5432` (default `5432`) |

Generate strong passwords (**Local** or **VPS**, then paste into `.env.vps` privately):

```bash
openssl rand -base64 32
```

### D3. Persistent volume and Compose service (already defined)

In `deployment/vps-postgres/docker-compose.yml`:

- Service name: `postgres`
- Image: `postgres:16`
- Named volume: `pg_data` → `/var/lib/postgresql/data`
- Config mounts:
  - `./config/postgresql.conf`
  - `./config/pg_hba.conf`
  - `./certs`
  - `./backups`
- Port mapping default: `127.0.0.1:5432:5432`

### D4. File permissions

**VPS**

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
chmod 700 certs backups
chmod 600 .env.vps
chmod +x scripts/*.sh
```

`.env.vps` is gitignored by `deployment/vps-postgres/.gitignore`. Never commit it.

### D5. Place TLS certificate files before first start

`config/postgresql.conf` expects:

- `/etc/postgresql/certs/server.crt` (mounted from `./certs/server.crt`)
- `/etc/postgresql/certs/server.key` (mounted from `./certs/server.key`)

Until DNS + Let's Encrypt are ready, you may temporarily create a self-signed cert for bring-up, then replace with a real hostname cert before Vercel cutover. See Part F.

---

## PART E — Start PostgreSQL

All commands in this part are run from:

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
```

### E1. Validate Compose syntax (**VPS**, read-only)

```bash
docker compose --env-file .env.vps config
```

Expected: YAML expands and prints without errors.  
Error: missing `.env.vps` → copy from `.env.vps.example` first.

### E2. Start PostgreSQL (**VPS**)

```bash
docker compose --env-file .env.vps up -d
```

What this does: creates/starts the `postgres` service and attaches volume `pg_data`.

### E3. Check container health (**VPS**, read-only)

```bash
docker compose --env-file .env.vps ps
```

Expected: service `postgres` is `Up` / healthy.

Follow logs:

```bash
docker compose --env-file .env.vps logs -f postgres
```

Press `Ctrl+C` to stop following logs (does not stop the database).

### E4. Check PostgreSQL version (**VPS**, read-only)

```bash
set -a; source .env.vps; set +a
docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d postgres -tA -c "SHOW server_version;"
```

Expected: a `16.x` version string.

### E5. Confirm persistent volume (**VPS**, read-only)

```bash
docker volume ls | grep pg_data
docker compose --env-file .env.vps exec -T postgres ls -la /var/lib/postgresql/data/pgdata
```

Expected: volume exists and data directory is present.

### E6. Create app database + least-privilege role (**VPS**)

```bash
bash scripts/init-db.sh
```

What this does (from `scripts/init-db.sh`):

- Creates role `APP_DB_USER` with `NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT` if missing.
- Creates database `APP_DB_NAME` owned by that role if missing.
- Grants connect/schema privileges.

Expected output includes:

```text
Database 'mapsleads' and role 'mapsleads_app' are ready.
```

(Names match whatever you set in `.env.vps`.)

---

## PART F — Secure remote database connectivity

Vercel must reach PostgreSQL over the public internet (or a paid private path). Localhost-only binding does **not** work for Vercel.

### F1. Create a DNS hostname

1. Choose a hostname, for example `db.yourdomain.com`.
2. Create an A record pointing to the VPS public IPv4.
3. Wait for DNS to resolve:

```bash
# Local or VPS (read-only)
dig +short db.yourdomain.com
```

Expected: your VPS IPv4.

### F2. Configure a valid TLS certificate (manual prerequisite)

Preferred: Let's Encrypt / ACME certificate for `db.yourdomain.com`.

Place files into the package certs directory as:

```text
deployment/vps-postgres/certs/server.crt
deployment/vps-postgres/certs/server.key
```

Then:

```bash
chmod 700 certs
chmod 600 certs/server.key
```

Restart Postgres after replacing certs:

```bash
docker compose --env-file .env.vps restart postgres
```

`config/postgresql.conf` already sets:

- `ssl = on`
- `ssl_cert_file = '/etc/postgresql/certs/server.crt'`
- `ssl_key_file = '/etc/postgresql/certs/server.key'`
- `password_encryption = scram-sha-256`

### F3. Understanding `pg_hba.conf`

File: `deployment/vps-postgres/config/pg_hba.conf`

- Local/loopback: SCRAM
- Remote: `hostssl ... scram-sha-256` (TLS required for remote clients)

This means non-TLS remote connections are rejected.

### F4. Dedicated non-superuser app role

Already created by `scripts/init-db.sh` using `APP_DB_USER` / `APP_DB_PASSWORD`.

Vercel should use this role, **not** the superuser.

### F5. Open remote bind + firewall carefully

Default Compose bind is localhost only:

```text
PG_BIND_ADDRESS=127.0.0.1
```

For Vercel access you must intentionally change `.env.vps`:

```dotenv
PG_BIND_ADDRESS=0.0.0.0
PG_PORT=5432
```

Then recreate/restart:

```bash
docker compose --env-file .env.vps up -d
```

Firewall options:

1. **Preferred if you have a fixed CIDR:**

```bash
export PG_ALLOW_CIDR="YOUR.FIXED.CIDR/32"
sudo bash scripts/bootstrap-vps.sh
# or manually:
sudo ufw allow from YOUR.FIXED.CIDR/32 to any port 5432 proto tcp
sudo ufw status
```

2. **If Vercel has no stable outbound IPs (common on many plans):**

- You may need a broader temporary allow for port 5432.
- Security then depends on:
  - TLS
  - SCRAM passwords
  - least-privilege DB role
  - strong secrets
  - monitoring / log review
- Trade-off: higher exposure than IP allowlisting.

**Manual prerequisite:** Confirm in your Vercel plan docs/dashboard whether static outbound IPs are available. The repository cannot determine your plan.

Do **not** expose PostgreSQL without TLS.

### F6. Preferred connection security mode

Prefer:

```text
sslmode=verify-full
```

with:

- hostname matching the certificate CN/SAN
- a trusted CA chain available to the client

If Vercel cannot easily mount a custom CA file, `sslmode=require` is a practical fallback that still encrypts traffic, but it does not fully verify hostname/CA. Prefer upgrading to `verify-full` once certs/DNS are correct.

### F7. External connectivity test (**Local**, read-only)

With `psql` installed locally:

```bash
psql "postgresql://mapsleads_app:URL_ENCODED_PASSWORD@db.yourdomain.com:5432/mapsleads?sslmode=verify-full" -c "SELECT 1;"
```

Expected: `1`  
Errors:

- TLS/hostname mismatch → fix DNS/cert before cutover
- password auth failed → wrong user/password/url-encoding
- connection refused/timeout → firewall/bind/DNS issue

---

## PART G — Production database backup (fresh post-H1 dump)

### Critical safety warning

Your successful H1 import is complete. Current production baseline:

| Check | Expected |
| --- | --- |
| businesses | 5,149 |
| activities | 7,965 |
| activity_log | 7,514 |
| stage_history | 4,738 |
| tasks | 580 |
| schema_migrations | 20 |
| migration head | `020_customer_response_engaged.sql` |

**Never** initialize the VPS from the old Phase G backup (628 businesses).

Do **not** dump into/overwrite the current production DB. Create a new dump file only.

### G1. Verify source counts first (**Local**, read-only)

Use a temporary shell variable. Do not print the full URL.

```bash
export PROD_DATABASE_URL='postgresql://USER:PASSWORD@CURRENT_PROD_HOST/DATABASE?sslmode=require'

psql "$PROD_DATABASE_URL" -c "SELECT COUNT(*) AS businesses FROM businesses;"
psql "$PROD_DATABASE_URL" -c "SELECT COUNT(*) AS activities FROM activities;"
psql "$PROD_DATABASE_URL" -c "SELECT COUNT(*) AS activity_log FROM activity_log;"
psql "$PROD_DATABASE_URL" -c "SELECT COUNT(*) AS stage_history FROM stage_history;"
psql "$PROD_DATABASE_URL" -c "SELECT COUNT(*) AS tasks FROM tasks;"
psql "$PROD_DATABASE_URL" -c "SELECT COUNT(*) AS schema_migrations FROM schema_migrations;"
psql "$PROD_DATABASE_URL" -c "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1;"
```

Confirm the expected counts above before dumping.

### G2. Create a fresh custom-format dump (**Local**)

```bash
pg_dump "$PROD_DATABASE_URL" -Fc --no-owner --no-privileges \
  --file mapsleads_prod_post_h1.dump

sha256sum mapsleads_prod_post_h1.dump > mapsleads_prod_post_h1.dump.sha256
pg_restore --list mapsleads_prod_post_h1.dump > mapsleads_prod_post_h1.dump.toc
```

### G3. Verify dump integrity (**Local**, read-only)

```bash
sha256sum -c mapsleads_prod_post_h1.dump.sha256
```

Expected: `mapsleads_prod_post_h1.dump: OK`

Keep a second copy of the dump + checksum offline (external disk / second machine). Do not rely on a single laptop copy.

### G4. Transfer to VPS securely (**Local**)

```bash
scp mapsleads_prod_post_h1.dump \
    mapsleads_prod_post_h1.dump.sha256 \
    YOUR_SSH_USER@YOUR_VPS_IP:/home/YOUR_SSH_USER/
```

### G5. Re-check checksum on VPS (**VPS**, read-only)

```bash
sha256sum -c /home/YOUR_SSH_USER/mapsleads_prod_post_h1.dump.sha256
```

Expected: OK.

Preserve the original dump files. Do not delete them after restore.

---

## PART H — Restore production database to VPS

Use existing script:

`deployment/vps-postgres/scripts/restore.sh`

Usage:

```bash
bash scripts/restore.sh /absolute/path/to/backup.dump target_db_name [--force-drop]
```

Behavior (actual script):

1. Requires dump + matching `.sha256` file.
2. Verifies checksum first.
3. Refuses to overwrite an existing database unless `--force-drop` is provided.
4. Drops/creates target DB, then `pg_restore`s.

### H1. Restore into a verification database first (**VPS**)

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
bash scripts/restore.sh /home/YOUR_SSH_USER/mapsleads_prod_post_h1.dump mapsleads_restore_check
```

If the DB already exists and you intentionally want to replace it:

```bash
# DESTRUCTIVE: deletes mapsleads_restore_check and recreates it
bash scripts/restore.sh /home/YOUR_SSH_USER/mapsleads_prod_post_h1.dump mapsleads_restore_check --force-drop
```

Only use `--force-drop` when you have explicitly confirmed overwrite is intended.

### H2. Verify restored data (**VPS**, read-only)

```bash
set -a; source .env.vps; set +a

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS businesses FROM businesses;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS activities FROM activities;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS activity_log FROM activity_log;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS stage_history FROM stage_history;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS tasks FROM tasks;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS schema_migrations FROM schema_migrations;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1;"
```

Expected:

- businesses = 5149
- activities = 7965
- activity_log = 7514
- stage_history = 4738
- tasks = 580
- schema_migrations = 20
- head = `020_customer_response_engaged.sql`

### H3. Check `place_id` integrity (**VPS**, read-only)

```bash
docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c \
  "SELECT COUNT(*) AS null_or_blank_place_id FROM businesses WHERE place_id IS NULL OR BTRIM(place_id)='';"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c \
  "SELECT place_id, COUNT(*) FROM businesses GROUP BY place_id HAVING COUNT(*) > 1 ORDER BY COUNT(*) DESC LIMIT 20;"

docker compose --env-file .env.vps exec -T postgres \
  env PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c \
  "SELECT COUNT(DISTINCT place_id) AS distinct_place_ids FROM businesses;"
```

Expected: no null/blank `place_id`, no duplicate rows in the duplicate query.

### H4. Promote into the final app database (**VPS**)

After verification succeeds:

```bash
set -a; source .env.vps; set +a
# DESTRUCTIVE if APP_DB_NAME already exists
bash scripts/restore.sh /home/YOUR_SSH_USER/mapsleads_prod_post_h1.dump "$APP_DB_NAME" --force-drop
```

Then re-run the same count/integrity queries against `$APP_DB_NAME`.

Keep the old Prisma-hosted production database untouched until Vercel cutover is verified.

---

## PART I — Connect Vercel

### I1. Build `DATABASE_URL`

Format supported by this project (see `.env.example` and `app/config.py` / SQLAlchemy + psycopg):

```text
postgresql+psycopg://APP_DB_USER:URL_ENCODED_PASSWORD@db.yourdomain.com:5432/APP_DB_NAME?sslmode=verify-full
```

Practical fallback if CA/hostname verification is not yet available:

```text
postgresql+psycopg://APP_DB_USER:URL_ENCODED_PASSWORD@db.yourdomain.com:5432/APP_DB_NAME?sslmode=require
```

URL-encode the password (**Local**):

```bash
python3 - <<'PY'
from urllib.parse import quote_plus
import getpass
print(quote_plus(getpass.getpass('APP_DB_PASSWORD: ')))
PY
```

Do not commit the resulting URL.

### I2. Set Vercel environment variables (manual dashboard steps)

In Vercel → Project → Settings → Environment Variables, set at least:

| Name | Recommended production value |
| --- | --- |
| `DATABASE_URL` | VPS URL from above |
| `APP_SKIP_SCHEMA_INIT` | `true` |
| `APP_DB_POOL_SIZE` | `1` |
| `APP_DB_POOL_MAX_OVERFLOW` | `0` |
| `APP_DB_POOL_TIMEOUT_SECONDS` | `5` |
| `APP_DB_POOL_RECYCLE_SECONDS` | `120` |
| `APP_DB_POOL_PRE_PING` | `true` |

Why these pool settings:

- Vercel serverless instances each have their own pool.
- A 2 GB VPS with `max_connections = 40` (in `config/postgresql.conf`) can be exhausted quickly with large per-instance pools.
- Small pools reduce connection storms.

`APP_SKIP_SCHEMA_INIT=true` prevents Vercel cold starts from running `create_all` + migrations (`app/boot_data.py` / `app/main.py`). Migrations stay manual on the VPS.

### I3. Redeploy and verify

1. Redeploy the Vercel project after env changes.
2. Check `https://YOUR-PROJECT.vercel.app/api/health`.
3. Sign in and smoke-test Discover, Contact Queue, Pipeline, Tasks.
4. Optionally check `/api/migrations` while logged in (read-only status from `migration_status()`).

### I4. Rollback if cutover fails

1. Restore previous Prisma `DATABASE_URL` in Vercel.
2. Redeploy.
3. Re-check `/api/health` and critical workflows.
4. Leave the VPS database intact for forensics.

Do **not** delete the old hosted database until VPS cutover is stable for a period you are comfortable with.

---

## PART J — Future database migrations

### What already exists

| Item | Actual location / behavior |
| --- | --- |
| SQL files | `app/migrations/001_...sql` … currently through `020_customer_response_engaged.sql` |
| Tracking table | `schema_migrations(version, applied_at)` |
| Apply logic | `app/db.py` → `apply_migrations()` |
| Manual CLI | `deployment/vps-postgres/scripts/run_migrations.py` |
| Vercel startup | Skipped when `APP_SKIP_SCHEMA_INIT=true` |

The runner:

- requires explicit `DATABASE_URL`
- requires `MIGRATIONS_EXPECT_DB` (exact DB name guard)
- refuses reserved names (`postgres`, `template0`, `template1`)
- prints already-applied / applied-now / pending
- exits non-zero on failure
- does **not** start FastAPI
- does **not** call `Base.metadata.create_all()`
- records a migration only after all statements in that file succeed
- rolls back a failed migration file transactionally

### Simplest future procedure

1. **Local:** create next numbered SQL file, for example `app/migrations/021_your_change.sql`.
2. **Local:** test against local Docker PostgreSQL 16 (`docker-compose.yml` service `db`, image `postgres:16-alpine`).
3. Commit and push migration + related application code.
4. Deploy the app to Vercel with `APP_SKIP_SCHEMA_INIT=true` still set.
5. **VPS:** SSH in and pull the updated repository (or sync the new SQL file).
6. **VPS:** take a backup first:

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
bash scripts/backup.sh
```

7. **VPS:** run migrations from the **repository root** so `app` imports resolve:

```bash
cd /opt/maps-lead-finder
export DATABASE_URL='postgresql+psycopg://mapsleads_app:URL_ENCODED_PASSWORD@127.0.0.1:5432/mapsleads?sslmode=require'
export MIGRATIONS_EXPECT_DB='mapsleads'
export PYTHONPATH=/opt/maps-lead-finder
python3 deployment/vps-postgres/scripts/run_migrations.py
```

Notes:

- Use the app DB name you configured (`APP_DB_NAME`). Example above uses `mapsleads`.
- Connecting via `127.0.0.1` on the VPS is fine for local-on-box migration runs.
- Install Python deps needed for the runner on the VPS (at minimum SQLAlchemy + psycopg). This is a **manual prerequisite** if not already installed.

8. Review runner output:

- `already_applied_count=...`
- `applied_now_count=...`
- `pending_after_count=...` (should be 0 after success)

9. Verify schema/app behavior in Vercel after migration.
10. If migration fails: do **not** force-record it. Fix the SQL, restore from backup if needed, rerun.

Do **not** add GitHub Actions for production migrations at this stage.  
Do **not** let Vercel instances auto-migrate on startup.

---

## PART K — Automated backups

Use existing:

`deployment/vps-postgres/scripts/backup.sh`

### What the script does

- Creates `backups/<APP_DB_NAME>_<UTC-timestamp>.dump`
- Writes matching `.sha256`
- Writes matching `.toc`
- Sets restrictive permissions (`umask 077`, `chmod 700 backups`)
- Keeps the newest 7 dumps (and related sidecar files)

### Enable daily cron (**VPS**)

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
chmod +x scripts/backup.sh
(crontab -l 2>/dev/null; echo "15 2 * * * cd /opt/maps-lead-finder/deployment/vps-postgres && /usr/bin/env bash scripts/backup.sh >> backups/backup.log 2>&1") | crontab -
crontab -l
```

### Inspect backup logs (**VPS**, read-only)

```bash
tail -n 50 /opt/maps-lead-finder/deployment/vps-postgres/backups/backup.log
ls -lah /opt/maps-lead-finder/deployment/vps-postgres/backups
```

### Copy backups off-server (**Local**)

```bash
scp YOUR_SSH_USER@YOUR_VPS_IP:/opt/maps-lead-finder/deployment/vps-postgres/backups/'*.dump*' ./safe-offline-backups/
```

Same-VPS backups are **not** enough disaster recovery. Disk failure or provider loss can destroy DB + backups together.

### Periodic restore drill

1. Restore into a throwaway DB name (for example `mapsleads_drill`).
2. Verify counts.
3. Drop the drill DB when finished.

---

## PART L — Common problems and recovery

### Docker not starting

```bash
sudo systemctl status docker
sudo journalctl -u docker -n 100 --no-pager
```

Stop and fix Docker/systemd before touching databases.

### PostgreSQL container unhealthy

```bash
cd /opt/maps-lead-finder/deployment/vps-postgres
docker compose --env-file .env.vps ps
docker compose --env-file .env.vps logs --tail=200 postgres
```

Common causes: missing `certs/server.crt` / `server.key`, bad `.env.vps`, port conflict.

### Invalid credentials

- Confirm `.env.vps` values.
- Confirm Vercel `DATABASE_URL` password is URL-encoded.
- Confirm you are using `APP_DB_USER`, not superuser, for the app.

### TLS certificate errors

- DNS hostname must match certificate.
- Prefer `sslmode=verify-full` once CA/hostname are correct.
- Restart Postgres after replacing cert files.

### Vercel cannot connect

Check in order:

1. `PG_BIND_ADDRESS=0.0.0.0` set and Compose recreated.
2. UFW allows needed traffic.
3. Provider cloud firewall allows 5432 if present.
4. DNS points to correct IP.
5. TLS and credentials are valid.

### Connection pool exhaustion

Symptoms: intermittent DB connection timeouts under load.

Actions:

- Confirm Vercel pool env vars from Part I.
- Check Postgres `max_connections` (`40` in package config).
- Reduce concurrent load / investigate leaks before raising limits.

### Migration failure

- Runner exits non-zero.
- Failed file is not recorded in `schema_migrations`.
- That file’s transaction is rolled back.
- Fix SQL, restore from backup if data was affected by related app code, then rerun.

### Disk full

```bash
df -h
docker system df
```

Free space before retrying backups/restores. Stopping and guessing can corrupt restore attempts.

### Restore checksum mismatch

```bash
sha256sum -c /path/to/file.dump.sha256
```

If FAILED: stop. Re-transfer the dump. Do not restore a corrupted file.

### Accidental database overwrite risk

`restore.sh` refuses overwrite unless `--force-drop` is passed. Treat `--force-drop` as destructive and confirm twice.

### VPS failure

1. Keep offline dump copies.
2. Provision a new VPS.
3. Reinstall package.
4. Restore latest good dump.
5. Point Vercel `DATABASE_URL` at the new host after verification.
6. Or temporarily roll back Vercel to the previous hosted DB URL if still available.

When unsure: **stop**, take a fresh backup if the DB is healthy, and diagnose rather than retrying destructive commands.

---

## PART M — Final deployment checklist

- [ ] VPS purchased (Ubuntu 24.04, 2 GB RAM, public IPv4)
- [ ] Ubuntu updated and SSH access secured
- [ ] Docker Engine + Compose plugin installed
- [ ] `deployment/vps-postgres/` present on VPS
- [ ] `.env.vps` created from `.env.vps.example` with strong secrets
- [ ] TLS certs placed in `certs/server.crt` and `certs/server.key`
- [ ] PostgreSQL 16 container running and healthy
- [ ] Persistent volume `pg_data` verified
- [ ] App role/database created via `scripts/init-db.sh`
- [ ] Firewall reviewed (SSH open; 5432 intentional)
- [ ] Fresh post-H1 production dump created (**not** Phase G 628 backup)
- [ ] Dump SHA-256 verified on laptop and VPS
- [ ] Restored into check DB and counts verified (5149 / 7965 / 7514 / 4738 / 580 / 20 / head 020)
- [ ] Final app DB restored and re-verified
- [ ] Vercel `DATABASE_URL` updated
- [ ] Vercel pool + `APP_SKIP_SCHEMA_INIT=true` set
- [ ] Vercel app health and core flows tested
- [ ] Rollback path written down (restore previous `DATABASE_URL`)
- [ ] Future migration procedure tested on non-prod or dry-run understanding confirmed
- [ ] Daily `backup.sh` cron enabled
- [ ] Off-server backup copy configured
- [ ] Old hosted DB retained until cutover is trusted

---

## Related documents

- Manual step checklist (print this): [VPS-POSTGRESQL-MANUAL-CHECKLIST.md](./VPS-POSTGRESQL-MANUAL-CHECKLIST.md)
- Quick commands: [VPS-POSTGRESQL-QUICK-REFERENCE.md](./VPS-POSTGRESQL-QUICK-REFERENCE.md)
- Package README: `deployment/vps-postgres/README.md`
- Validation report for this documentation task: [VPS-POSTGRESQL-DOCUMENTATION-REPORT.md](./VPS-POSTGRESQL-DOCUMENTATION-REPORT.md)
