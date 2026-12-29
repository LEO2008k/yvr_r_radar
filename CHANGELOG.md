# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.2.0] - 2026-12-29
### Added
- **Mileage Tracking (Today & 7 Days)**: Added `/api/location/summary` and upgraded `/api/location/history` to compute driven kilometers formatted with comma and hundreds of meters (e.g. `124,7 км`), anchored to `America/Vancouver` midnight with 35 m parked-jitter and 200 km/h GPS-glitch filtering.
- **Live Mileage HUD & History Cards**: Added a compact top-right HUD pill (`День` / `7д`) and History tab mileage cards in `index.html`.
- **Tablet Screen Wake Lock**: Added automatic `navigator.wakeLock` acquisition and 4-second GPS broadcast throttle while broadcasting location so mounted tablets stay awake.
- **Prometheus Mileage Gauges**: Exported `yvrr_distance_today_km` and `yvrr_distance_7d_km` on `/internal/metrics`.

## [2.1.0] - 2026-12-29
### Security (OWASP Audit & Hardening)
- **Dedicated OWASP ASGI Middleware (`backend/security.py`)**: Added IPv4/IPv6 `/64` subnet normalization, memory-bounded sliding-window rate limiting (`180 req/min` global, `15/10m` login, `6/min` manual scrapers), anti-fuzzing auto-ban with exponential backoff, 2048-byte URI cap, 64 KB write payload cap, strict `Content-Type` allowlist, NUL-byte blocking, and `Origin` same-host enforcement.
- **Full CSRF Protection & Session Hardening**: Added per-session cryptographic CSRF tokens on login, logout, and all `POST /api/*` endpoints (`X-CSRF-Token`), session rotation on login, `COOKIE_SECURE=true`, 7-day `max_age`, `Cache-Control: no-store`, and a Sign Out button in the UI.
- **Strict Input Validation & Zero Error Leakage**: Bounded `MobileLocation` coordinates (`lat`/`lng`) and `device_type`/`range_type` literals; scrubbed raw internal exception strings from HTTP 500/503 responses.
- **Frontend Supply-Chain Integrity & XSS Fixes**: Added verified SHA-384 SRI `integrity` hashes on all Leaflet & MarkerCluster CDN assets; replaced `innerHTML` with `textContent` in `stats.html`.
- **Zero-Exposure Container & Caddy Hardening**: Removed LAN port `8088` so `yvrr-backend` and `yvrr-postgres` expose zero host ports; dropped all capabilities on `yvrr-postgres` except minimal required set; upgraded Caddy HSTS to `preload`, added `Cross-Origin-Resource-Policy: same-origin`, reduced `request_body` cap to `256KB`, and expanded scanner path blocking.

## [2.0.0] - 2026-12-29
### Removed
- **All Google Maps Platform APIs**: Completely removed Google Maps JavaScript API, Google Geocoding API (which previously ran every 15 minutes in health checks and on every scrape), Google Roads API (`snapToRoads`), Google Traffic layer, and `GOOGLE_MAPS_API_KEY`/`GEOCODING_API_KEY` environment variables to eliminate all cloud billing.

### Added
- **100% Free OpenStreetMap / Leaflet Map**: Replaced Google Maps frontend with Leaflet 1.9.4 + MarkerCluster using official OpenStreetMap tiles (zero API keys, CSS dark-mode filter) and Esri Satellite tiles, keeping all features (hotels, ferries, trains, radius circles, clustering, locate me, live broadcasting, GPS history polyline).
- **Free Local + OSM Nominatim Geocoder**: Built-in Lower Mainland city/venue coordinate table with rate-limited OpenStreetMap Nominatim fallback.
- **Isolated Rootless Podman Deployment (Raspberry Pi 5)**: Added hardened `backend/Containerfile`, `deploy/podman/podman-compose.yml` (`pod_yvrr`, `yvrr_internal` internal-only DB network, `yvrr_edge`, non-root `appuser`, `read_only`, `cap_drop: ALL`), and `deploy/podman/deploy-to-pi.sh`.
- **Caddy Let's Encrypt Reverse Proxy**: Configured `yvrr.kravchuk.net.ua` vhost in Raspberry Pi Caddy with automatic HTTPS, HSTS, strict CSP, and scanner blocking.
- **Prometheus, Loki & Grafana Monitoring**: Added `/api/health`, `/internal/metrics`, structured JSONL security logs (`/var/log/yvrr/security.jsonl`), Prometheus & Blackbox scrape targets, Promtail log collection, and provisioned Grafana dashboard `deploy/monitoring/yvrr-radar-overview.json`.

### Security
- Added authentication (`require_auth`) to all `/api/scrape/*` endpoints.
- Upgraded login rate limiter to use authoritative `X-Real-IP` with 1-hour IP ban TTL and constant-time credential comparison (`hmac.compare_digest`).
- Disabled FastAPI `/docs`, `/redoc`, and `/openapi.json` in production by default.
- Added HTML escaping (`escapeHtml` / `safeHttpUrl`) to all dynamic popup and departure board content.

## [Unreleased]
### Added
- **Snap to Roads**: Integrated Google Maps Roads API to snap GPS tracking routes perfectly to the street grid for high accuracy. Added a UI toggle and backend chunking/filtering to optimize API costs.
- **Device Type Detection**: The live location marker now shows a mobile (📱) or laptop (💻) icon depending on the broadcasting device.
- **Auto-Broadcasting**: The `Broadcast Location` toggle state is saved to `localStorage` and automatically resumes broadcasting on page reload.
- **Location History Timeframe Filter**: Added a dropdown to filter location history by day, week, month, or year.
- **Location History**: Added tracking of the mobile device location history with a database table `LocationHistory`.
- **UI Tabs**: Refactored the sidebar menu into "Radar" and "History" tabs for better user experience.
- **Unified Menu UI**: The hamburger menu button is now available on desktop as well, and the sidebar can be toggled on/off to save screen space.
- **Path Drawing**: Added functionality to draw a polyline and time markers on the map for the location history, costing $0 in API fees (without snap).

### Changed
- Replaced minimum attendees slider with double range slider.
- Clustered markers and added radius toggle.



### Added
- **Geolocation (`Locate Me`)**: A new button on the map that uses the browser's Geolocation API to pan the map to the user's current location and display a pulsing blue marker.
- **Double Range Slider for Attendees**: Replaced the minimum attendees slider with a full range slider (Min and Max) to allow users to filter events within a specific capacity window.
- **Marker Clustering**: Grouped overlapping markers together using Google Maps `MarkerClusterer` to reduce visual clutter on zoom out.
- **Secure Client-Side Search Field**: Added an intuitive search bar to the side menu to instantly filter events by title, address, or source with security best practices.
- **Ferries and Trains Tracking**: Real-time integration and visualization of BCFerries and Trains on the map, including a dedicated Transport Board UI.

### Changed
- **Deterministic Mock Event Generation**: Seeded the `random` mock data generators (`luma.py`, `meetup.py`, `afterparties.py`, `allevents.py`) using date and location strings. This prevents endless mock data duplication on every script run and keeps the DB clean.
- **Mobile UI Redesign**: Fully overhauled the mobile interface to use a bottom app bar style with a pull-up modal for filters, significantly improving mobile UX.
- **Map Aesthetics**: Added dynamic gradient highlighting and pulsing effects to events based on how soon they start (e.g. pink to red for events starting in <60 mins).

### Fixed
- **Timeline Slider Limit**: Capped the timeline slider prediction to a maximum of 30 days to ensure reliable UI scaling.
- **Marker Overlap Bug**: Fixed an issue where hidden clustered markers would persistently remain visible after applying filters or bounds changes.
- **Database Duplicates Cleanup**: Executed a one-time purge of 4,175 duplicate mock events to stabilize performance.
