#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${ROOT_DIR}/.env.vps"
BACKUP_DIR="${ROOT_DIR}/backups"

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

mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

timestamp="$(date -u +"%Y%m%dT%H%M%SZ")"
dump_file="${BACKUP_DIR}/${APP_DB_NAME}_${timestamp}.dump"
sha_file="${dump_file}.sha256"

docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml" exec -T postgres \
  env PGPASSWORD="${POSTGRES_SUPERUSER_PASSWORD}" \
  pg_dump -U "${POSTGRES_SUPERUSER}" -d "${APP_DB_NAME}" -Fc --no-owner --no-privileges > "${dump_file}"

sha256sum "${dump_file}" > "${sha_file}"
pg_restore --list "${dump_file}" > "${dump_file}.toc"

# Keep 7 most recent dumps (+ their checksum and TOC files).
old_dumps="$(ls -1t "${BACKUP_DIR}/${APP_DB_NAME}_"*.dump 2>/dev/null | awk 'NR>7' || true)"
if [[ -n "${old_dumps}" ]]; then
  while IFS= read -r old_dump; do
    [[ -z "${old_dump}" ]] && continue
    rm -f "${old_dump}" "${old_dump}.sha256" "${old_dump}.toc"
  done <<< "${old_dumps}"
fi

echo "Backup completed: ${dump_file}"
