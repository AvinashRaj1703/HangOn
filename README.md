# Sajag SOS & District Police CAD Pilot (Kaimur, Bihar)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python](https://img.shields.io/badge/Backend-FastAPI%20%7C%20Uvicorn-009688.svg)](https://fastapi.tiangolo.com)
[![WebRTC](https://img.shields.io/badge/Streaming-WebRTC%20%2B%20Coturn-3b82f6.svg)](https://webrtc.org/)
[![Android](https://img.shields.io/badge/Citizen%20App-Android%20(Sajag%20SOS)-3DDC84.svg)](https://developer.android.com)
[![Desktop](https://img.shields.io/badge/Police%20CAD-Windows%20.exe-1e40af.svg)](./desktop)

> **Independent District Police Emergency Pilot (Kaimur, Bihar)**  
> **Sajag** operates independently of national **112 / ERSS** systems and has **no government 112 integration**.  
> Citizens trigger an explicit SOS to share live audio, video, and GPS with **(1) the nearest district police station** and **(2) their chosen resident police station**.

---

## 📊 Feature Maturity Status

| Capability | Status | Honest Technical Notes |
| --- | --- | --- |
| Per-station officer enrollment (48h 1-time code), Argon2id, 8h JWT + TOTP & revocation | **Built** | Enforced in [sajag_db.py](./sajag_db.py) and [server.py](./server.py); checked on WS connect & background watcher |
| Citizen OTP verification + device-bound Keystore JWT + server-side resident station | **Built** | Anti-spoofed on `/ws/target`; bilingual consent & in-app account deletion included |
| Dual-station routing (optional polygon + Haversine nearest) & Kaimur geofence | **Built** | Outside district routes to **no station** and advises citizen to dial `112`; missing GPS never defaults to `"inside"` |
| SQLite (SQLAlchemy) persistence, hash-chained `audit_log`, 30s Ack/Escalation & PDF/JSON export | **Built** | Recording OFF by default; exports labelled `SYSTEM GENERATED` (admissibility needs BSA 2023 s.63 certificate) |
| Self-hosted Coturn TURN REST (HMAC, TCP/443 fallback) + 360p/15fps adaptive bitrate | **Built** | Drops cleanly to Audio + GPS under poor network; live quality indicator on dashboard |
| OpenStreetMap + vendored Leaflet maps (`leaflet@1.9.4`) | **Built** | Zero CDN requirement for map rendering; optional external `Open in Google Maps` link |
| Windows `.exe` CAD (`DPAPI`, loopback proxy token, WebView2 allowlist, Inno Setup script) | **Built** | Flash taskbar + audible alarm; 8h/15m idle auto-logout; SHA-256 verified auto-update check |
| Android citizen app (`play` AAB without `SEND_SMS`, `sideload` APK flavor, R8 minify) | **Built** | Android 11+/14+ background camera limits fall back honestly to Audio + GPS with UI notice |
| Auto-crash accelerometer trigger (`>18G` + GPS speed telemetry) | **Prototype** | Works in mobile WebView when sensor permission is granted; needs field calibration across vehicles |
| Vertical barometric / GPS elevation floor estimate (`±1 floor`) | **Experimental** | Rough **±1 floor** estimate only; depends on device barometer/GPS availability |
| Ambient keyword alert helper | **Prototype** | Basic browser/text cue only; disabled unless device speech recognition is available |

> **Location Accuracy Note:** Location accuracy depends on the citizen's device hardware, GPS sky visibility, cellular/Wi-Fi signal, and Android location permissions (`Allow all the time` vs foreground-only).

---

## 📚 Documentation Index

* **[ARCHITECTURE.md](./ARCHITECTURE.md)** — Component topology, WebRTC/TURN flow, ports, and persistence layers.
* **[SECURITY.md](./SECURITY.md)** — Threat model, mitigations, and responsible disclosure.
* **[PILOT_SOP.md](./PILOT_SOP.md)** — Kaimur Police Control & Station operational procedures, escalation, outage fallback, and drills.
* **[DATA_POLICY.md](./DATA_POLICY.md)** — Stored fields, access controls, retention/auto-purge, self-service deletion, and DPDP Act 2023 alignment.
* **[STATION_INSTALLATION_GUIDE.md](./STATION_INSTALLATION_GUIDE.md)** — Step-by-step Police Station PC setup guide (**English + हिन्दी**).
* **[PLAY_STORE_COMPLIANCE.md](./PLAY_STORE_COMPLIANCE.md)** — Google Play permission declarations, FGS types, and `play` vs `sideload` flavor matrix.

---

## 🗺️ Station Configuration & Pre-Go-Live Verification (`stations.json`)

> [!IMPORTANT]
> **Verify With Kaimur SP Office Before Go-Live:** All telephone numbers, duty mobile numbers, and coordinates in [stations.json](./stations.json) are marked `verified_with_sp: false` and **must be verified with the District SP office prior to pilot launch**. Unverified numbers are never surfaced to clients as official.

* On startup, `validate_stations_config()` warns about unverified rows and duplicate numbers (e.g. `STN-MOHANIA` & `STN-DURGAWATI` sharing `9031826579`; `STN-KUCCHILA` & `STN-NUAON` sharing `06187-253308`).
* Active stations support optional `"polygon"` jurisdiction boundaries (`[[lat, lng], ...]`) evaluated via point-in-polygon first, falling back to nearest Haversine distance.

---

## 🚀 Quick Start (Local & India VPS)

### Local Development Setup
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export SERVER_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
export DEBUG=true

# Create a 48h enrollment code for a station officer
python admin_tool.py enroll --station STN-MOHANIA --officer PNO-1001

# Start FastAPI server (http://localhost:8000)
python server.py
```
* Citizen web UI: `http://localhost:8000/`
* Police CAD dashboard: `http://localhost:8000/dashboard` (register using the enrollment code, then approve via `python admin_tool.py approve --officer PNO-1001`).

### Production Deployment (One India-Region VPS)
> [!NOTE]
> [render.yaml](./render.yaml) is **DEMO ONLY** (free Render sleeps and loses SQLite state). Deploy the real pilot on an India-region VPS (e.g. Mumbai / Bangalore) using [docker-compose.yml](./docker-compose.yml).

```bash
cp .env.example .env
# Edit .env with strong SERVER_SECRET, TURN_SECRET, SERVER_URL, SERVER_DOMAIN, TURN_HOST, SMS_PROVIDER
docker compose up -d --build
```
* Caddy terminates HTTPS TLS (Let's Encrypt) and proxies WebSockets to `sajag-app`.
* Coturn provides TURN REST relay (`3478` UDP/TCP, `5349` TCP) using time-limited HMAC credentials.
* `sqlite-backup` runs [scripts/daily_backup.sh](./scripts/daily_backup.sh) daily (`sqlite3 .backup` + `gzip` + `sha256sum` + 30-day rotation).

---

## 🛠️ Officer Enrollment & Admin CLI (`admin_tool.py`)

```bash
# 1. Generate a single-use 48-hour enrollment code for a specific station + PNO/Badge ID
python admin_tool.py enroll --station STN-BHABHUA --officer PNO-1001

# 2. List pending / approved / revoked officers & active enrollment codes
python admin_tool.py list

# 3. Approve or revoke an officer (revocation disconnects active WebSockets within ~15s)
python admin_tool.py approve --officer PNO-1001
python admin_tool.py revoke --officer PNO-1001

# 4. Optional TOTP 2FA setup
python admin_tool.py totp-enable --officer PNO-1001
```

---

## 📦 Building Client Artifacts

* **Android Citizen App (`Sajag SOS`)**:
  * Play Store release bundle (no `SEND_SMS`, R8 minified):
    ```bash
    cd android && gradle bundlePlayRelease -PSAJAG_SERVER_URL=https://your-vps-domain
    ```
  * Internal Pilot sideload APK (includes optional `SEND_SMS` 2G fallback):
    ```bash
    cd android && gradle assembleSideloadRelease -PSAJAG_SERVER_URL=https://your-vps-domain
    ```
* **Windows Police CAD Workstation (`Sajag_Police_CAD.exe`)**:
  ```bash
  dotnet publish desktop/SajagPoliceCAD.csproj -c Release -r win-x64 -o dist/Sajag_Police_CAD_Windows
  ```
  Package cleanly with Inno Setup using [desktop/installer/SajagPoliceCAD.iss](./desktop/installer/SajagPoliceCAD.iss) and publish SHA-256 via `DESKTOP_INSTALLER_SHA256` for auto-update checks.

---

## ✅ Pre-Go-Live Checklist (Kaimur Pilot)

1. Verify all station phone numbers, duty mobiles, coordinates, and optional polygons in [stations.json](./stations.json) with the Kaimur SP office and set `"verified_with_sp": true`.
2. Generate strong random `SERVER_SECRET` and `TURN_SECRET` values in `.env`, set `DEBUG=false`, `SERVER_URL`, `SERVER_DOMAIN`, and live SMS/SMTP OTP credentials.
3. Keep `EVIDENCE_RECORDING_ENABLED=false` unless explicitly authorized by SP office directive; confirm 30-day retention and backup alerts.
4. Build Play AAB against current Play `TARGET_SDK` (`-PTARGET_SDK=35` when targeting API 35+) and sign Windows installer with an Authenticode certificate.

---

## 🧪 Running Tests

```bash
# Run pytest security & routing suite + full unittest task suite
pytest -v
python -m unittest discover -s tests -p "test_task*.py" -v
```

---

## 📄 License

This project is licensed under the MIT License.
