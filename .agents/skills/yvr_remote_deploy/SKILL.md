---
name: yvr-remote-deploy
description: Context and instructions for developing and deploying the YVR Rideshare Radar project to the Raspberry Pi 5 (`pi@192.168.4.10`) using isolated rootless Podman containers, Caddy Let's Encrypt, and Prometheus/Grafana monitoring.
---

# YVR Rideshare Radar - Remote Development & Deployment Skill

This skill provides the architectural context and execution rules for the "YVR Rideshare Radar" project, migrated off Google Cloud & Google Maps APIs to the self-hosted Raspberry Pi 5 (`pi@192.168.4.10`).

## 1. Remote Execution Rules
- **Remote Target**: Raspberry Pi 5 (`pi@192.168.4.10`, Fedora aarch64, rootless Podman).
- **Project Directory on Pi**: `/home/pi/yvr-radar`.
- **Deploy Script**: `./deploy/podman/deploy-to-pi.sh` (syncs `backend/` and `deploy/podman/`, preserving Pi `.env`, and runs `podman-compose -p yvrr up -d --build`).
- **ALWAYS pass `-p yvrr`** (and keep `name: yvrr` in `podman-compose.yml`) so containers run inside their own isolated `pod_yvrr` pod and never collide with `ugcc-parish`'s `pod_podman`.

## 2. Architecture & Cost Policy (ZERO PAID APIs)
- **NO Google Cloud / Google Maps APIs**: Never re-introduce `GOOGLE_MAPS_API_KEY`, `GEOCODING_API_KEY`, Google Maps JS, Google Geocoding API, or Google Roads API.
- **Map & Geocoding**: 100% free Leaflet + MarkerCluster + CartoDB Dark/Light + Esri Satellite tiles, and local Lower Mainland lookup + rate-limited OSM Nominatim geocoder.
- **Container Isolation**:
  - `yvrr-postgres` (`postgres:16-alpine`): ONLY attached to `yvrr_internal` (`internal: true`), NO host port exposed, `read_only: true`, `no-new-privileges`.
  - `yvrr-backend` (FastAPI Python 3.12 non-root `uid 10001`): attached to `yvrr_internal` + `yvrr_edge`, `read_only: true`, `cap_drop: ALL`, `no-new-privileges`, ZERO host ports exposed (all traffic goes strictly through Caddy HTTPS).
- **Reverse Proxy & Let's Encrypt**: Shared edge `ugcc-caddy` on the Pi joins `yvrr_edge` to serve `https://yvrr.kravchuk.net.ua` with automatic Let's Encrypt certificates and strict security headers.
- **Monitoring (Grafana)**:
  - `GET /api/health` probed by `ugcc-blackbox`.
  - `GET /internal/metrics` scraped by `ugcc-prometheus` (blocked externally by Caddy).
  - `/home/pi/yvr-radar/deploy/logs/backend/security.jsonl` and Caddy's `/var/log/caddy/yvrr-access.log` shipped to Loki via `ugcc-promtail`.
  - Dashboard provisioned at `~/ugcc-parish/deploy/monitoring/grafana/provisioning/dashboards/json/yvrr-radar-overview.json`.

## 3. Workflow
1. Edit code locally in `/Users/levkokravchuk/Documents/Pet_proj/yvr_r_radar`.
2. Deploy with `./deploy/podman/deploy-to-pi.sh`.
3. Verify with `ssh pi@192.168.4.10 'podman ps --filter name=yvrr && curl -sS http://192.168.4.10:8088/api/health'`.
4. Always update `CHANGELOG.md` and commit/push changes to GitHub.
