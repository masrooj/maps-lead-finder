#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 /absolute/path/to/backup.dump target_db_name [--force-drop]"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${ROOT_DIR}/.env.vps"
DUMP_FILE="$1"
TARGET_DB="$2"
FORCE_DROP="${3:-}"

if [[ ! -f "${DUMP_FILE}" ]]; then
  echo "Dump not found: ${DUMP_FILE}"
  exit 1
fi
if [[ ! -f "${DUMP_FILE}.sha256" ]]; then
  echo "Checksum file not found: ${DUMP_FILE}.sha256"
  exit 1
fi

set -a
source "${ENV_FILE}"
set +a

: "${POSTGRES_SUPERUSER:?POSTGRES_SUPERUSER is required}"
: "${POSTGRES_SUPERUSER_PASSWORD:?POSTGRES_SUPERUSER_PASSWORD is required}"

sha256sum -c "${DUMP_FILE}.sha256"

if [[ ! "${TARGET_DB}" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
  echo "target_db_name must match ^[a-zA-Z_][a-zA-Z0-9_]*$"
  exit 1
fi

db_exists="$(
  docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml" exec -T postgres \
    env PGPASSWORD="${POSTGRES_SUPERUSER_PASSWORD}" \
    psql -tA -v ON_ERROR_STOP=1 -U "${POSTGRES_SUPERUSER}" -d postgres \
    -c "SELECT 1 FROM pg_database WHERE datname='${TARGET_DB}' LIMIT 1;"
)"

if [[ "${db_exists}" == "1" && "${FORCE_DROP}" != "--force-drop" ]]; then
  echo "Database '${TARGET_DB}' already exists."
  echo "Refusing to overwrite without explicit --force-drop."
  exit 1
fi

docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml" exec -T postgres \
  env PGPASSWORD="${POSTGRES_SUPERUSER_PASSWORD}" \
  psql -v ON_ERROR_STOP=1 -U "${POSTGRES_SUPERUSER}" -d postgres -c "DROP DATABASE IF EXISTS ${TARGET_DB};"
docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml" exec -T postgres \
  env PGPASSWORD="${POSTGRES_SUPERUSER_PASSWORD}" \
  psql -v ON_ERROR_STOP=1 -U "${POSTGRES_SUPERUSER}" -d postgres -c "CREATE DATABASE ${TARGET_DB};"

docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml" exec -T postgres \
  env PGPASSWORD="${POSTGRES_SUPERUSER_PASSWORD}" \
  pg_restore -U "${POSTGRES_SUPERUSER}" -d "${TARGET_DB}" --clean --if-exists --no-owner --no-privileges < "${DUMP_FILE}"

echo "Restore completed into database: ${TARGET_DB}"
