# Security Policy & Threat Model — Sajag Pilot

## 1. Security Architecture Summary

| Asset / Surface | Threat | Implemented Control |
| --- | --- | --- |
| **Police Command Access** | Leaked shared passkey / forged tokens / cross-station snooping | Per-station 48h 1-time enrollment codes (SHA-256 hashed), pending->approved lifecycle, Argon2id password hashes, optional TOTP, 8h JWT bound to DB `station_id`, 5 failures/15m lockout, periodic WS revocation (`4003`), strict dual-station authorization filter |
| **Citizen WebSocket & Profile** | Anonymous socket spam, station spoofing, device hijacking | Device-bound JWT verified on `/ws/target` (`4001` on invalid/wrong device), `resident_station_id` read strictly from SQLite, rate-limited `PUT /api/citizen/profile`, max `3` SOS / `10` min, `25` msg/s, `64 KB` payload cap (`1009`) |
| **OTP / SMS Abuse** | SMS-bombing financial drain or log scraping | Per-destination daily cap (`5`/24h), per-IP daily cap (`20`/24h), resend cooldown; OTP codes never logged when `DEBUG=false` |
| **Incident & Audit Integrity** | Silent tampering or deleting police access logs | Append-only SQLite `audit_log` with SHA-256 hash chaining (`prev_hash` + row hash) + SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers (`ABORT`), `verify_audit_chain()` verification |
| **WebRTC & TURN Costs** | Open TURN relay abuse & firewall traversal failure | Self-hosted `coturn` with HMAC time-limited REST credentials issued only to authenticated JWT holders; TCP/443 fallback; private-IP `denied-peer-ip`; 360p/15fps bitrate cap (`~700 kbps`) |
| **Windows CAD Workstation** | Plaintext token extraction, cross-site navigation, shared PC leave-open | Zero secrets in binary, Windows DPAPI token storage, 8h session / 15m idle auto-logout, random per-session `127.0.0.1` bridge token (`X-Sajag-Local-Token`), WebView2 origin allowlist, SHA-256 update verification |
| **Android Client App** | Play policy violations, backup extraction, JS bridge abuse | Play flavor omits `SEND_SMS`/`READ_PHONE_STATE`; `allowBackup="false"`; R8 minification; WebView debugging off in release; `https://localassets.sajag.internal` sandboxed origin |

---

## 2. Out-of-Scope / Residual Operational Risks

1. **SP Office Station Directory Verification:** Initial telephone/mobile numbers and coordinates in [stations.json](./stations.json) are marked `verified_with_sp: false`. They must be verified before pilot go-live.
2. **Physical Access to Station PCs:** If an officer leaves a logged-in Windows workstation unlocked before the 15-minute idle timer fires, local screen access can view open streams. Officers must lock Windows (`Win+L`) when stepping away.
3. **Single-VPS Availability:** A single India VPS reduces complexity for a district pilot, but remains a single infrastructure failure domain. Follow offline phone-call escalation in [PILOT_SOP.md](./PILOT_SOP.md) during outages.

---

## 3. Secret Rotation & Incident Response

- **`SERVER_SECRET` Compromise:** Generate a new secret (`python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`), update `.env`, and restart the container (`docker compose up -d`). All active police and citizen JWTs invalidate immediately.
- **Compromised Officer Account:** Immediately run:
  ```bash
  python admin_tool.py revoke --officer PNO-XXXX
  ```
  Active WebSocket sessions disconnect within 15 seconds (`_controller_revocation_watcher`).
- **Compromised `TURN_SECRET`:** Update `TURN_SECRET` in `.env` and restart `sajag-app` and `coturn`.

---

## 4. Reporting Security Issues

Do **not** open public GitHub issues for unpatched vulnerabilities, leaked credentials, or active pilot bugs. Report directly to the District Nodal Security Officer / Project Maintainer with reproduction steps, affected component (`server.py`, `desktop`, `android`), and audit log timestamps.
