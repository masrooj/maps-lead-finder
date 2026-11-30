# VPS PostgreSQL Docs — Start Here

You do **not** need to read every file every time.

Use this page to choose the right document for the job.

Related package (scripts/config, not docs): `deployment/vps-postgres/`

---

## What each file is for

| File | When to open it | Purpose |
| --- | --- | --- |
| **This file** (`README.md`) | Always first | Choose the right doc |
| [VPS-POSTGRESQL-MANUAL-CHECKLIST.md](./VPS-POSTGRESQL-MANUAL-CHECKLIST.md) | While doing the cutover | Tick boxes so nothing is missed |
| [VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md](./VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md) | First-time setup / when stuck | Full step-by-step explanation |
| [VPS-POSTGRESQL-QUICK-REFERENCE.md](./VPS-POSTGRESQL-QUICK-REFERENCE.md) | After cutover / later ops | Short commands only |
| [VPS-POSTGRESQL-DOCUMENTATION-REPORT.md](./VPS-POSTGRESQL-DOCUMENTATION-REPORT.md) | Rarely | Proof of what was documented; not an ops runbook |
| `deployment/vps-postgres/README.md` | Optional package overview | Short notes next to the scripts |

---

## First-time cutover (read in this order)

1. Open **this README** (you are here).
2. Print/open **Manual Checklist** and keep it beside you.
3. When a checklist item needs detail, open the matching section in the **Deployment Guide**.
4. Use **Quick Reference** only for exact commands while typing.
5. Ignore **Documentation Report** during cutover.

Suggested flow:

```text
README (this page)
   → MANUAL-CHECKLIST  (tick as you go)
        ↳ DEPLOYMENT-GUIDE  (only when you need explanation)
        ↳ QUICK-REFERENCE   (only for command copy/paste)
```

Do **not** try to memorize the long guide. Treat the checklist as the master path.

---

## Later / day-to-day use (after VPS is live)

| Job | Open this |
| --- | --- |
| Backup / restore / health check / SSH / Compose | [QUICK-REFERENCE](./VPS-POSTGRESQL-QUICK-REFERENCE.md) |
| Run a future SQL migration | Quick Reference → “Migration command”, plus Checklist section 11 |
| Something failed / unsure | [DEPLOYMENT-GUIDE](./VPS-POSTGRESQL-DEPLOYMENT-GUIDE.md) Part L (troubleshooting) |
| Re-check expected data counts | Quick Reference → “Expected post-H1 production counts” |
| Full redo of setup months later | Checklist + Guide again |

Day-to-day default: **Quick Reference only**.

---

## Package files you may also open (not docs)

These are operational files, not guides:

| Path | Why open |
| --- | --- |
| `deployment/vps-postgres/.env.vps.example` | Copy to `.env.vps` |
| `deployment/vps-postgres/docker-compose.yml` | Confirm service/volume names |
| `deployment/vps-postgres/scripts/backup.sh` | Daily backup script |
| `deployment/vps-postgres/scripts/restore.sh` | Restore script |
| `deployment/vps-postgres/scripts/run_migrations.py` | Manual migration runner |
| `deployment/vps-postgres/scripts/init-db.sh` | Create app DB/user |
| `deployment/vps-postgres/scripts/bootstrap-vps.sh` | Install Docker/firewall helper |
| `app/migrations/` | Your SQL migration files |

---

## One-page memory aid

- **Before / during cutover:** Checklist + Guide
- **After cutover:** Quick Reference
- **When confused:** come back to this README
- **Never use:** old Phase G backup with 628 businesses
