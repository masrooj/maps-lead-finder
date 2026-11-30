#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${ROOT_DIR}/.env.vps"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Missing ${ENV_FILE}. Copy .env.vps.example first."
  exit 1
fi

set -a
source "${ENV_FILE}"
set +a

: "${POSTGRES_SUPERUSER:?POSTGRES_SUPERUSER is required}"
: "${POSTGRES_SUPERUSER_PASSWORD:?POSTGRES_SUPERUSER_PASSWORD is required}"
: "${APP_DB_NAME:?APP_DB_NAME is required}"
: "${APP_DB_USER:?APP_DB_USER is required}"
: "${APP_DB_PASSWORD:?APP_DB_PASSWORD is required}"

if [[ ! "${APP_DB_USER}" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
  echo "APP_DB_USER must match ^[a-zA-Z_][a-zA-Z0-9_]*$"
  exit 1
fi
if [[ ! "${APP_DB_NAME}" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
  echo "APP_DB_NAME must match ^[a-zA-Z_][a-zA-Z0-9_]*$"
  exit 1
fi

docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml" exec -T \
  -e PGPASSWORD="${POSTGRES_SUPERUSER_PASSWORD}" \
  postgres psql \
  -v ON_ERROR_STOP=1 \
  -v APP_DB_USER="${APP_DB_USER}" \
  -v APP_DB_NAME="${APP_DB_NAME}" \
  -v APP_DB_PASSWORD="${APP_DB_PASSWORD}" \
  -U "${POSTGRES_SUPERUSER}" -d postgres <<SQL
SELECT format(
  'CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT',
  :'APP_DB_USER', :'APP_DB_PASSWORD'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'APP_DB_USER')
\gexec

SELECT format(
  'CREATE DATABASE %I OWNER %I',
  :'APP_DB_NAME', :'APP_DB_USER'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'APP_DB_NAME')
\gexec
SQL

docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml" exec -T \
  -e PGPASSWORD="${POSTGRES_SUPERUSER_PASSWORD}" \
  postgres psql \
  -v ON_ERROR_STOP=1 \
  -v APP_DB_USER="${APP_DB_USER}" \
  -v APP_DB_NAME="${APP_DB_NAME}" \
  -U "${POSTGRES_SUPERUSER}" -d "${APP_DB_NAME}" <<SQL
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'APP_DB_NAME') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'APP_DB_NAME', :'APP_DB_USER') \gexec
SELECT format('GRANT USAGE, CREATE ON SCHEMA public TO %I', :'APP_DB_USER') \gexec
SELECT format(
  'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
  :'APP_DB_USER'
) \gexec
SELECT format(
  'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %I',
  :'APP_DB_USER'
) \gexec
SQL

echo "Database '${APP_DB_NAME}' and role '${APP_DB_USER}' are ready."
