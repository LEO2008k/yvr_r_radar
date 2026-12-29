# Roadmap: Uber Work vs. Pickup vs. Personal Mileage Analytics

Status: **Planned / Documented** (general Today & 7-Day mileage tracking is already live in v2.2.0; mode classification is deferred until a convenient hands-free detection method is chosen).

---

## 1. Goal & Target Metrics

Split driven kilometers (`0,1 km` precision) into clear rideshare categories so the driver can compare **paid vs. unpaid Uber distance**, **pickup deadhead**, and **personal vs. business km** (useful for efficiency analysis and BC tax tracking):

| Mode Key | Label (UA) | Meaning | Map Color |
|---|---|---|---|
| `uber_trip` | 🟢 Uber: З клієнтом | Active paid trip with a passenger | `#10b981` (Emerald) |
| `uber_pickup` | 🟠 Uber: За клієнтом (подача) | Driving to pick up an accepted rider (deadhead) | `#f97316` (Orange) |
| `uber_online` | 🟡 Uber: Пошук / Очікування | Online in Uber Driver, cruising/waiting for requests | `#f59e0b` (Amber) |
| `personal` | 🏠 Особисті справи | Off-duty personal driving | `#3b82f6` (Blue) |

### Planned Prometheus Metrics (`/internal/metrics`)
- `yvrr_distance_mode_today_km{mode="personal|uber_online|uber_pickup|uber_trip"}`
- `yvrr_distance_mode_7d_km{mode="..."}`
- `yvrr_distance_mode_30d_km{mode="..."}`
- `yvrr_distance_uber_work_today_km` / `_7d_km` / `_30d_km` (`uber_online + uber_pickup + uber_trip`)
- `yvrr_uber_paid_ratio_today_percent` / `_7d_percent` (`uber_trip / uber_work * 100`)
- `yvrr_current_trip_mode{mode="..."}`

### Planned Grafana Dashboard Panels
1. **Top KPI Stats**: Uber Work Today (km), To Pickup Today (km), Personal Today (km), Uber Paid Efficiency % (7d).
2. **Donut Pie Chart (7d)**: Share of `uber_trip` vs `uber_pickup` vs `uber_online` vs `personal`.
3. **Horizontal Bar Gauge (7d)**: Side-by-side comparison of Uber Total, With Client, Pickup Deadhead, Cruising, and Personal km.
4. **Timeseries Trends**: Daily and 30-day mileage trends per category.

---

## 2. How to Distinguish Uber vs. Pickup vs. Personal (Options to Choose Later)

Because Uber does not expose a public live Driver Trip API to third-party apps, there are **4 practical strategies** to classify trips without risking distraction while driving:

### Option A — Post-Shift Uber CSV / Trip Statement Import (Hands-Free, Most Accurate)
- **How it works:** Drive normally with YVR Radar recording GPS continuously. At the end of the day or week, export your trip log from Uber Driver (web portal) and upload it to YVR Radar (`POST /api/location/import-uber`).
- **Classification logic:**
  - Timestamps inside an Uber trip `[pickup_time, dropoff_time]` → **`uber_trip`**
  - Timestamps `[accept_time, pickup_time]` (or 5–10 min before pickup) → **`uber_pickup`**
  - Gaps between trips during an active shift → **`uber_online`**
  - Driving outside shift windows → **`personal`**
- **Pros:** Zero buttons to tap while driving; 100% accurate for tax & efficiency reports.

### Option B — Android / iOS Automation (Semi-Automatic)
- **Android (MacroDroid / Tasker on Tablet):**
  - Trigger: Uber Driver notification / foreground app state or Bluetooth car connection.
  - Action: Sends authenticated HTTP webhook to `POST /api/location/mode` with `uber_online` / `uber_pickup` / `uber_trip` / `personal`.
- **iOS (Shortcuts + NFC Tag):**
  - Stick an inexpensive NFC tag on the dashboard or use Siri voice commands ("Uber онлайн" / "Особисті") to trigger a Shortcut calling the API.

### Option C — One-Tap Tablet HUD Buttons (Manual)
- Four large thumb-friendly buttons pinned at the bottom of the tablet map (`🏠 Особисті`, `🟡 Пошук`, `🟠 За клієнтом`, `🟢 З клієнтом`).
- Adds `trip_mode` column to `location_history` and renders color-coded polylines on the map.
- **Pros:** Instant real-time Grafana updates; zero external setup.
- **Cons:** Requires remembering to tap when accepting/starting/ending rides.

### Option D — Shift Toggle Only (Simplest 2-Mode Start)
- Single toggle **"🚕 На зміні Uber / 🏠 Особисті"** (only 1 tap at start and end of shift).
- Gives accurate **Uber Work vs. Personal** split immediately, and can later be combined with Option A (Uber CSV import) to break down **Pickup vs. With Client**.

---

## 3. OSRM Map Matching (Free Alternative to Google Roads API)

To snap GPS routes cleanly onto street geometry at **$0/month**:
1. **Self-Hosted OSRM Container on Raspberry Pi 5 (Recommended):**
   - Download British Columbia map extract from Geofabrik (`british-columbia-latest.osm.pbf`, ~170 MB).
   - Preprocess once with `osrm-extract`, `osrm-partition`, `osrm-customize` (car profile).
   - Run an isolated `osrm-routed` Podman container on `yvrr_internal` (~400–600 MB RAM, ~1 GB disk; Pi 5 currently has 12 GiB free RAM and 852 GB free disk).
   - Zero external calls, zero rate limits, instant map matching.
2. **Public OSRM Demo Server (`router.project-osrm.org`):**
   - Zero setup and zero RAM, but rate-limited and has no uptime guarantee.
