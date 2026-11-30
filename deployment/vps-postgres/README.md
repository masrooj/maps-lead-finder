# Maps Lead Finder VPS PostgreSQL 16 Deployment

This package keeps your existing architecture:

- Frontend on Vercel (unchanged)
- FastAPI backend on Vercel (unchanged)
- Custom SQL migrations in `app/migrations/` (unchanged)
- Manual production migration execution (new script, no Alembic/Prisma migration framework)

This folder does **not** deploy anything automatically. It only provides repeatable commands/scripts.

## 0) Preconditions and safety

- Do not change current production `DATABASE_URL` yet.
- Do not run restore/migration against current Prisma production.
- Use a **fresh post-H1 dump** from current production (not the old 628-business dump).
- **Never use the old Phase G backup (628 businesses) as VPS initialization source.**
- Keep Prisma production untouched until VPS restore verification + app cutover are complete.

---

## 1) Prepare a fresh VPS

On VPS (Ubuntu/Debian):

```bash
sudo apt update
sudo apt install -y git
git clone <your-repo-url>
cd maps-lead-finder/deployment/vps-postgres
# Optional: open 5432 only to a specific CIDR (recommended if you have one)
# export PG_ALLOW_CIDR="203.0.113.10/32"
sudo bash scripts/bootstrap-vps.sh
```

## 2) Configure environment (no committed secrets)

```bash
cp .env.vps.example .env.vps
nano .env.vps
```

Set strong values for:

- `POSTGRES_SUPERUSER_PASSWORD`
- `APP_DB_PASSWORD`
- Set `PG_BIND_ADDRESS=0.0.0.0` only when remote Vercel connectivity is required.

## 3) Configure PostgreSQL TLS

Preferred: use a DNS name for your VPS and an ACME certificate.

Example self-managed cert placement:

```bash
mkdir -p certs
chmod 700 certs
# Put server cert/key as:
# certs/server.crt
# certs/server.key
chmod 600 certs/server.key
```

If using Let's Encrypt, copy fullchain/privatekey into those filenames and renew with your normal renewal process.

## 4) Start PostgreSQL

```bash
docker compose up -d
docker compose ps
docker compose logs -f postgres
```

## 5) Create app database + app user (least privilege)

```bash
bash scripts/init-db.sh
```

This creates (if missing):

- Role from `APP_DB_USER` (non-superuser)
- Database from `APP_DB_NAME` owned by `APP_DB_USER`
- Basic schema privileges

## 6) VPS firewall posture

`bootstrap-vps.sh` enables `ufw` and opens:

- `22/tcp` for SSH
- `5432/tcp` **only if** `PG_ALLOW_CIDR` is provided

Important notes:

- PostgreSQL is internet-reachable unless you additionally restrict source ranges.
- Vercel standard plans do not provide stable outbound IPs, so strict IP allowlisting is often not possible.
- With that limitation, safest practical low-cost baseline is:
  - TLS enabled (`hostssl` only in `pg_hba.conf`)
  - SCRAM passwords
  - least-privileged app DB user
  - strong random credentials
  - regular patching + log monitoring

Higher-security alternative (more cost/complexity): use a managed/private connectivity layer that provides stable egress controls.

## 7) Take fresh backup from current production (Prisma-hosted)

Run from your trusted workstation (not in repo), with production URL in shell env only:

```bash
export PROD_DATABASE_URL='postgresql://...'
pg_dump "$PROD_DATABASE_URL" -Fc --no-owner --no-privileges --file mapsleads_prod_post_h1.dump
sha256sum mapsleads_prod_post_h1.dump > mapsleads_prod_post_h1.dump.sha256
pg_restore --list mapsleads_prod_post_h1.dump > mapsleads_prod_post_h1.dump.toc
```

Verify checksum immediately:

```bash
sha256sum -c mapsleads_prod_post_h1.dump.sha256
```

## 8) Transfer dump securely to VPS

From workstation:

```bash
scp mapsleads_prod_post_h1.dump mapsleads_prod_post_h1.dump.sha256 <vps-user>@<vps-host>:/home/<vps-user>/
```

On VPS:

```bash
sha256sum -c /home/<vps-user>/mapsleads_prod_post_h1.dump.sha256
```

## 9) Restore into new VPS database

From repo `deployment/vps-postgres` on VPS:

```bash
bash scripts/restore.sh /home/<vps-user>/mapsleads_prod_post_h1.dump mapsleads_restore_check
```

Then verify core counts + migration head + place_id integrity:

```bash
set -a; source .env.vps; set +a
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS businesses FROM businesses;"
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS activities FROM activities;"
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS activity_log FROM activity_log;"
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS stage_history FROM stage_history;"
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS tasks FROM tasks;"
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1;"
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT COUNT(*) AS null_or_blank_place_id FROM businesses WHERE place_id IS NULL OR BTRIM(place_id)='';"
docker compose exec -T postgres psql -U "$POSTGRES_SUPERUSER" -d mapsleads_restore_check -c "SELECT place_id, COUNT(*) FROM businesses GROUP BY place_id HAVING COUNT(*) > 1 ORDER BY COUNT(*) DESC LIMIT 20;"
```

Expected verification baseline from your current production:

- `businesses = 5149`
- `activities = 7965`
- `activity_log = 7514`
- `stage_history = 4738`
- `tasks = 580`
- migration head = `020_customer_response_engaged.sql`
- `schema_migrations` has 20 rows
- no null/blank/duplicate `place_id`

When verified, restore the same dump into final app DB name (explicit overwrite flag required if DB exists):

```bash
set -a; source .env.vps; set +a
bash scripts/restore.sh /home/<vps-user>/mapsleads_prod_post_h1.dump "$APP_DB_NAME" --force-drop
```

## 10) Build secure Vercel DATABASE_URL

Use your existing env var name: `DATABASE_URL`.

Format:

```text
postgresql+psycopg://APP_DB_USER:URL_ENCODED_PASSWORD@VPS_HOST:5432/APP_DB_NAME?sslmode=require
```

Generate URL-encoded password safely:

```bash
python3 - <<'PY'
from urllib.parse import quote_plus
import os
pw = os.environ["APP_DB_PASSWORD"]
print(quote_plus(pw))
PY
```

Do not print or commit full secret URLs in repository files.

## 11) Vercel connectivity constraints and practical secure choice

- On many Vercel plans, reliable fixed outbound IP allowlisting is unavailable.
- If fixed egress is unavailable for your plan, a strict VPS firewall source allowlist cannot be reliably used.
- Practical low-cost fallback is TLS + SCRAM + least privilege + strong secrets + monitoring.
- If you require IP-based allowlisting, you need paid infrastructure that provides stable egress (higher cost/complexity).

## 12) Test app connectivity after cutover

After setting new `DATABASE_URL` in Vercel and redeploying:

- Check `/api/health`
- Login and confirm core flows (Discover, Contact Queue, Pipeline, Tasks)
- Verify `/api/migrations` shows applied set and no unexpected pending migrations

For serverless startup behavior, set `APP_SKIP_SCHEMA_INIT=true` in Vercel so instances do not run DDL/migrations on cold start.

## 13) Run future migrations manually (VPS workflow)

Your migration system remains unchanged (`app/db.py -> apply_migrations()`).

On VPS in repo root:

```bash
cd /path/to/maps-lead-finder
export DATABASE_URL='postgresql+psycopg://...'
export MIGRATIONS_EXPECT_DB='mapsleads'
python3 deployment/vps-postgres/scripts/run_migrations.py
```

Behavior:

- Reuses existing `apply_migrations()`
- Shows only target host/database (no credentials)
- Refuses to run without explicit `DATABASE_URL`
- Refuses reserved databases (`postgres`, `template0`, `template1`)
- Requires exact target guard: `MIGRATIONS_EXPECT_DB`
- Applies only unapplied `app/migrations/*.sql` in sorted order
- Stops on error and exits non-zero
- Prints already-applied and newly-applied migration filenames
- Records successful files in `schema_migrations`

## 14) Daily automated backups (simple cron)

Create cron job on VPS (runs 02:15 UTC daily):

```bash
cd /path/to/maps-lead-finder/deployment/vps-postgres
chmod +x scripts/backup.sh scripts/restore.sh scripts/init-db.sh scripts/bootstrap-vps.sh
(crontab -l 2>/dev/null; echo "15 2 * * * cd /path/to/maps-lead-finder/deployment/vps-postgres && /usr/bin/env bash scripts/backup.sh >> backups/backup.log 2>&1") | crontab -
```

Script outputs:

- `backups/<db>_<timestamp>.dump`
- matching `.sha256`
- matching `.toc`
- keeps latest 7 dumps

Restore command:

```bash
bash scripts/restore.sh /absolute/path/to/backup.dump target_db_name
# If target_db_name already exists:
bash scripts/restore.sh /absolute/path/to/backup.dump target_db_name --force-drop
```

## 15) Recovery / rollback

If cutover fails:

1. Keep VPS DB unchanged for forensic checks.
2. Revert Vercel `DATABASE_URL` to original Prisma URL.
3. Redeploy Vercel.
4. Verify `/api/health` and critical workflows.

This rollback is fast and keeps Prisma production as source of truth until VPS cutover is confirmed.

## 16) Limitation of same-VPS backups

Backups stored only on the same VPS are vulnerable to disk failure or host compromise.
At minimum, periodically copy backup files + checksums to a second location you control.
