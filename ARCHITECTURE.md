# Sajag System Architecture

Sajag runs a single central VPS backend in an India region (`sajag-app` + `caddy` + `coturn` + persistent SQLite + automated daily backups). Police station PCs (`Sajag_Police_CAD.exe`) and Citizen phones (`Sajag SOS`) connect directly to that VPS over HTTPS/WSS and DTLS-SRTP. Station dashboards run self-hosted vendored Leaflet assets (`/vendor/leaflet/`) with OpenStreetMap tiles so they do not depend on external JavaScript CDNs.

## High-Level Topology

```mermaid
flowchart LR
    subgraph Citizen["Citizen Device (Android Sajag SOS / Web)"]
        UI["Consent + OTP + Profile + Hold SOS UI"]
        KS["AndroidKeyStore AES-256-GCM (JWT + Device ID)"]
        FGS["SosForegroundService (GPS + Mic + FG Camera)"]
    end

    subgraph VPS["India-Region VPS (Docker Compose)"]
        TLS["Caddy TLS Proxy (:80 / :443 Let's Encrypt)"]
        APP["FastAPI + Uvicorn (:8000)"]
        DB[("SQLite + SQLAlchemy (/app/data/sajag.db)\nHash-Chained audit_log + incidents")]
        BAK["Daily Backup Cron (sqlite3 .backup + sha256sum)"]
        TURN["Coturn TURN/STUN (:3478 UDP/TCP, :5349 TCP)\nHMAC REST Credentials"]
    end

    subgraph Police["District Police Station PC (Windows .exe)"]
        WV["WebView2 Container (URL Allowlist)"]
        LOOP["127.0.0.1 Proxy + DPAPI Session + Taskbar Flash"]
        LEAF["Vendored Leaflet 1.9.4 + OSM Tiles"]
    end

    UI -->|HTTPS REST + WSS /ws/target| TLS
    FGS -->|WSS + Frame/Audio Fallback| TLS
    TLS --> APP
    APP <--> DB
    DB --> BAK
    APP -->|GET /api/webrtc/ice-config HMAC| TURN
    Citizen <-->|WebRTC DTLS-SRTP 360p/15fps + Audio| TURN
    TURN <-->|WebRTC Media| Police
    LOOP <--> WV
    WV -->|HTTPS REST + WSS /ws/controller| TLS
```

## Key Data & Signaling Flows

1. **Citizen Registration & Authentication**
   - Citizen gives explicit bilingual consent, enters profile + chooses Resident Station, and verifies phone or email via `/api/citizen/send-otp` & `/api/citizen/verify-otp`.
   - Backend stores citizen profile in SQLite (`citizens`) and returns a device-bound JWT (`citizen_token`), stored in `AndroidKeyStore` on Android.
2. **Station Officer Onboarding & Session**
   - Nodal officer runs `admin_tool.py enroll` to issue a 48h single-use enrollment code (stored as SHA-256).
   - Officer registers via the dashboard modal (Argon2id password), starts in `pending`, is approved via `admin_tool.py approve`, and receives an 8-hour HS256 JWT (station bound from DB, optional TOTP).
   - On Windows `.exe`, the JWT is encrypted using DPAPI (`CryptProtectData`), and expires/locks after 8h session or 15 min idle.
3. **Dual-Station SOS Routing & Geofence**
   - `/ws/target` verifies the citizen JWT + `device_id`.
   - `evaluate_geofence(lat, lng)` checks Kaimur bounds (`missing_gps` is never assumed `"inside"`). Outside coordinates route to **zero stations** and emit `"pilot covers only Kaimur, call 112 now"`.
   - Inside Kaimur, `route_station_for_gps()` checks optional station `polygon` boundaries in [stations.json](./stations.json), then falls back to Haversine nearest active station.
   - Server dispatches live telemetry strictly to `(Nearest Station, DB Resident Station)` controllers (plus District HQ if configured).
4. **Persistence, Escalation & Evidence**
   - Incidents (`incidents`) and timelines (`incident_events`) survive server restarts via SQLite.
   - Unacknowledged incidents past `ACK_TIMEOUT_SECONDS` (default 30s) trigger `incident_escalated` alerts across all connected dashboards.
   - Recording is OFF (`EVIDENCE_RECORDING_ENABLED=false`) by default; when enabled, SHA-256 digests and 30-day expiry timestamps are saved to `evidence_files`.
