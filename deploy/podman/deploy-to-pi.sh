#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PI_HOST="${PI_HOST:-pi@192.168.4.10}"
REMOTE_ROOT="${REMOTE_ROOT:-/home/pi/yvr-radar}"

echo "Syncing YVR Radar source files to ${PI_HOST}:${REMOTE_ROOT} (preserving Pi .env and logs)..."
ssh "${PI_HOST}" "mkdir -p ${REMOTE_ROOT}/backend ${REMOTE_ROOT}/deploy/podman ${REMOTE_ROOT}/deploy/logs/backend"
rsync -avz --delete --exclude '__pycache__' --exclude '*.db' "${REPO_ROOT}/backend/" "${PI_HOST}:${REMOTE_ROOT}/backend/"
rsync -avz --exclude '.env' "${REPO_ROOT}/deploy/podman/" "${PI_HOST}:${REMOTE_ROOT}/deploy/podman/"

echo "Building and starting isolated rootless Podman stack (project: yvrr) on Raspberry Pi..."
ssh "${PI_HOST}" "cd ${REMOTE_ROOT}/deploy/podman && podman-compose -p yvrr up -d --build && podman ps --filter name=yvrr --format 'table {{.Names}}\t{{.PodName}}\t{{.Status}}\t{{.Ports}}'"
echo "Done! LAN test URL: http://192.168.4.10:8088 | Public URL (after DNS): https://yvrr.kravchuk.net.ua"
