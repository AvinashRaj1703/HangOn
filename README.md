# 🚨 112 Emergency SOS & CAD Tactical Intelligence Platform (ERSS 112)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python](https://img.shields.io/badge/Backend-FastAPI%20%7C%20Uvicorn-009688.svg)](https://fastapi.tiangolo.com)
[![WebRTC](https://img.shields.io/badge/Streaming-WebRTC%20Full%20Duplex-3b82f6.svg)](https://webrtc.org/)
[![Android](https://img.shields.io/badge/Mobile-Native%20Android%20%2B%20PWA-3DDC84.svg)](https://developer.android.com)
[![Docker](https://img.shields.io/badge/Deployment-Docker%20Compose-2496ED.svg)](https://www.docker.com)

> **Next-Generation 112 (NG-112 / Next-Gen 911) Public Safety & Emergency Response Platform**  
> Designed for State Police Control Rooms (ERSS 112), Ambulance Services (108), Fire & Disaster Management (101), and Smart City Integrated Command & Control Centers (ICCC).

---

## 🌟 Key Highlights & Next-Gen Innovations

### 1. 🚗 4-Layer Auto-Crash & Severe Impact Detection Engine
* **High-G Impact Telemetry:** Real-time on-device accelerometer monitoring detecting severe collisions (>18G / 176 m/s²).
* **Pre-Impact Speed Verification:** Distinguishes between accidental phone drops and actual vehicular collisions by verifying pre-impact GPS speed (>25 km/h).
* **10-Second Acoustic Grace Period:** Emits a loud emergency siren and provides a full-screen countdown modal with a 1-tap **`[✅ I AM OK - CANCEL]`** button to prevent false alarms.
* **Auto-Dispatch for Unconscious Victims:** If the victim is unresponsive when the timer reaches zero, the system automatically transmits live GPS coordinates and crash force telemetry to 112 dispatchers.

### 2. 🏢 3D Indoor Barometric Floor & Elevation Estimator
* **Vertical Z-Axis Tracking:** Hypsometric calculation using device atmospheric pressure sensors (`Barometer` API) with sea-level calibration to estimate exact building story/floor level (e.g. `🏢 4th Floor (±3m)`).
* **Hybrid GPS Altitude Fallback:** Automatically switches to high-accuracy GPS altitude delta calculation on devices lacking barometric sensors.

### 3. 🔘 Physical 5-Click Hardware Power-Key Trigger (Android Native)
* **Covert Activation:** Rapidly clicking the physical power button 5 times within 3.5 seconds launches a background Android Foreground Service that begins streaming location and audio even if the screen is locked or in a pocket.

### 4. 🎙️ Real-Time Audio Intelligence & Threat NLP
* **Ambient Speech-to-Text:** Live transcription on the victim device streamed over encrypted WebSockets to the dispatcher console.
* **Multilingual Danger Keyword Spotter:** Scans conversations for distress and threat terminology (*"gun"*, *"knife"*, *"fire"*, *"accident"*, *"blood"*, *"chaku"*, *"goli"*, *"bachao"*), instantly elevating incident priority.

### 5. 📄 System-Generated Incident Evidence Support Report
* **1-Click Incident Report & Export (PDF / JSON):** Generates a system-generated Police Incident Report including:
  * Unique Incident Case ID (`INC-YYYYMMDD-XXXXXX`).
  * Citizen terminal ID, reverse-geocoded street address, and high-precision GPS coordinates.
  * 3D Building Floor elevation and Crash G-Force telemetry.
  * Time-stamped event timeline and optional captured snapshots (recording OFF by default pending SP approval; 30-day retention auto-purge when enabled).
  * **SHA-256 integrity hash** for evidence support (legal admissibility requires a certificate under **Bharatiya Sakshya Adhiniyam (BSA), 2023 Section 63**).
  * Duty officer and SHO review blocks.

### 6. 📱 Disguised Stealth Calculator Mode
* **Dual Disguise Interface:** Functional arithmetic calculator interface to protect victims under surveillance or hostage situations.
* **Secret Unlock Sequence:** Entering `112=` or triple-tapping the header restores the full emergency HUD.

### 7. 📡 Offline Blackbox GPS Caching & Zero-Network 2G SMS Gateway
* **Local Trail Buffering:** Stores GPS breadcrumbs in `localStorage` when network connectivity is lost.
* **Automated Zero-Touch SMS Dispatch (Native Android App):** When cellular 4G/5G data drops during an active SOS or severe vehicular crash, the native background service automatically dispatches a pre-formatted emergency SMS directly to `112` via hardware GSM modem (`SmsManager`) with **zero user interaction required**.
* **1-Tap Direct SMS Fallback (Web PWA):** In web browsers where sandbox security prevents silent SMS, the UI instantly generates a 1-tap pre-addressed emergency SMS containing exact Google Maps latitude/longitude coordinates to `112` over standard 2G cellular channels.
* **Automatic Cloud Sync:** Flushes the offline blackbox trail to central dispatch the moment data connectivity resumes.

---

## 🏗️ Architecture Overview

```
                        ┌────────────────────────────────────────────────────────┐
                        │              Victim Client Terminal                    │
                        │    (Android Native Service / Progressive Web App)       │
                        └──────────┬───────────────────────────────┬─────────────┘
                                   │                               │
                      WebRTC Video │ & Ambient Mic                 │ WebSocket Telemetry
                      (DTLS-SRTP)  │                               │ (GPS, 3D Floor, Crash, NLP)
                                   ▼                               ▼
                        ┌────────────────────────────────────────────────────────┐
                        │        FastAPI Central Dispatch & Signaling Server     │
                        │                (Python 3.10+ / Uvicorn)                │
                        └──────────────────────────┬─────────────────────────────┘
                                                   │
                                                   ▼
                        ┌────────────────────────────────────────────────────────┐
                        │            112 CAD Command Dispatcher Dashboard        │
                        │     - HD Leaflet / Google Maps Satellite Tracking       │
                        │     - Dual Camera Live Surveillance (Front / Rear)      │
                        │     - Multi-Agency CAD Fleet Dispatch (112, 108, 101)  │
                        │     - System-Generated Incident Export (PDF / JSON)    │
                        └────────────────────────────────────────────────────────┘
```

---

## 🚀 Quick Start & Deployment

### Method 1: India-Region VPS Production Stack (Recommended — Do NOT Use Free Render)

> [!IMPORTANT]
> `render.yaml` is kept strictly as a **DEMO ONLY** reference. Free Render spins down after inactivity and uses ephemeral storage. For a live district pilot, deploy on an **India-region VPS** (e.g. Mumbai / Bangalore / NIC cloud) using `docker-compose.yml`.

1. **Configure `.env`:**
   ```bash
   cp .env.example .env
   # Set SERVER_SECRET, TURN_SECRET, SERVER_URL, SERVER_DOMAIN, TURN_HOST, DISTRICT_NAME, SMS_PROVIDER
   ```
2. **Start App + Caddy (Let's Encrypt TLS) + Coturn (TURN/STUN) + SQLite Volume + Daily Backups:**
   ```bash
   docker compose up -d --build
   ```
   - Optional Nginx TLS config is provided in `deploy/nginx.conf`.
   - Daily online-safe SQLite backups run automatically via `scripts/daily_backup.sh`.

Access the services:
* **CAD Dispatcher Dashboard:** `https://<SERVER_DOMAIN>/dashboard`
* **Citizen Web Terminal:** `https://<SERVER_DOMAIN>/target`
* **Health Check (DB-verified, non-leaking):** `https://<SERVER_DOMAIN>/api/health`

---

### Method 2: Local Python Environment

1. **Install Dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

2. **Launch Central Server:**
   ```bash
   python server.py
   ```
   Or:
   ```bash
   uvicorn server.py:app --host 0.0.0.0 --port 8000 --reload
   ```

---

### Method 3: Native Android App Compilation

1. Open the `/android` directory in Android Studio or compile using Gradle:
   ```bash
   cd android
   ./gradlew assembleDebug
   ```
2. The output APK will be generated at:
   `android/app/build/outputs/apk/debug/app-debug.apk`

---

## 🗺️ Kaimur Pilot Station Directory & Pre-Go-Live Verification (`stations.json`)

> [!IMPORTANT]
> **SP Office Verification Required Before Go-Live:** All police station telephone numbers, duty mobile numbers, and GPS coordinates in `stations.json` are seeded pilot data (`verified_with_sp: false`) and **must be verified with the Kaimur District SP office before pilot launch**. Unverified numbers must never be presented to citizens or officers as official.

* Police station configuration lives in `stations.json` (not hardcoded in Python) with fields: `id`, `name`, `short_name`, `lat`, `lng`, `phone`, `duty_mobile`, `active`, `verified_with_sp`, and optional `polygon` (`[[lat, lng], ...]`).
* **Startup Validation:** On boot, `validate_stations_config()` warns about duplicate phone/duty numbers across stations (for example, Mohania & Durgawati sharing `9031826579`, or Kucchila & Nuaon sharing `06187-253308`) and unverified entries.
* **Geofence & Routing Order:**
  1. Outside Kaimur District bounds, the server rejects station routing and informs the citizen: `"pilot covers only Kaimur, call 112 now"`.
  2. Missing GPS coordinates (`null`) never default to "inside".
  3. Inside Kaimur, routing evaluates optional per-station `polygon` jurisdiction boundaries first (point-in-polygon), then falls back to nearest Haversine distance across active stations.

---

## 🔒 Security & Privacy Architecture

* **Zero Pre-SOS Transmission:** Camera, microphone, and location tracking remain strictly dormant in Armed Standby mode until explicitly triggered by the user or confirmed high-G impact.
* **Encrypted WebRTC Feeds:** Video and audio streams are encrypted end-to-end using standard DTLS-SRTP.
* **Data Sovereignty:** Entire backend is self-hostable with zero external cloud dependencies.

---

## 📄 License

This project is licensed under the MIT License.