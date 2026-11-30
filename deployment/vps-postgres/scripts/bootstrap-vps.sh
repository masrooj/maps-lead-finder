#!/usr/bin/env bash
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root: sudo bash scripts/bootstrap-vps.sh"
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl gnupg ufw fail2ban

install -m 0755 -d /etc/apt/keyrings
if [[ ! -f /etc/apt/keyrings/docker.gpg ]]; then
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
fi

. /etc/os-release
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/${ID} ${VERSION_CODENAME} stable" \
  > /etc/apt/sources.list.d/docker.list

apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

systemctl enable docker
systemctl start docker

ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
if [[ -n "${PG_ALLOW_CIDR:-}" ]]; then
  ufw allow from "${PG_ALLOW_CIDR}" to any port 5432 proto tcp
fi
ufw --force enable

mkdir -p certs backups config scripts
chmod 700 certs
chmod 700 backups

echo "Bootstrap complete. Next: copy .env.vps, create TLS certs, and run docker compose up -d."
if [[ -z "${PG_ALLOW_CIDR:-}" ]]; then
  echo "Note: port 5432 was NOT opened in UFW. Set PG_ALLOW_CIDR if you need direct inbound access."
fi
