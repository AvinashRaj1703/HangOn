# Pilot Standard Operating Procedure (SOP) — Kaimur District

> **Scope:** District-level emergency response pilot (**Kaimur, Bihar**). Independent of national `112 / ERSS`.

---

## 1. Roles & Shift Monitoring

| Role | Responsibility |
| --- | --- |
| **District Nodal Officer / Admin** | Generates 48h station enrollment codes (`admin_tool.py enroll`), approves verified station officers (`approve`), revokes transferred/lost accounts (`revoke`), and reviews `audit_log` exports. |
| **Thana Desk Duty Officer** | Keeps `Sajag_Police_CAD.exe` running on the station PC during duty shift, responds to sirens/flashing taskbar, clicks **✅ Acknowledge** within **30 seconds**, coordinates patrol dispatch, and closes incidents with a mandatory **Closure Outcome**. |
| **Shift Handover / Roster Rules** | - Each officer uses their own personal PNO/Badge ID (never share logins or passwords).<br>- Outgoing officer **must Sign Out** (`logoutOfficer`) at shift end.<br>- Sessions automatically lock after **15 minutes idle** or **8 hours max shift**. |

---

## 2. Incoming Incident Handling (Normal Flow)

1. **Alert Received:** Loud audible siren sounds + Windows taskbar flashes (even if minimized). Card shows whether alert is **Live Emergency** or **🧪 PILOT DRILL (No Siren)**.
2. **Acknowledge (< 30 seconds):**
   - Nearest Station desk clicks **✅ Acknowledge** immediately.
   - If not acknowledged within **30 seconds**, the server **escalates**: a red banner flashes across all connected station dashboards and the Resident Station + duty phone list are flagged.
3. **Verify Privacy & Active Viewers:**
   - Check the **👁️ Active Viewers** strip on the card to confirm which officers/stations have the stream open.
4. **Dispatch & Close:**
   - Dispatch nearest PCR / station patrol; use **↗ Open in Google Maps** (optional external browser link) if navigation turn-by-turn is needed alongside the OSM live tracker.
   - Before closing, click **🔒 Close Incident** and enter a **mandatory closure outcome** (minimum 3 characters, e.g., `"PCR-2 reached spot; citizen safe"`).

---

## 3. Outage & Network-Down Procedure

- **When Station Dashboard Shows `⚠️ DISCONNECTED FROM SERVER`:**
  1. Do **NOT** close the window — the dashboard auto-retries with exponential backoff (up to 30s).
  2. Immediately **call active citizens back directly** using the contact numbers visible on open incident cards or your station call register.
  3. Switch to mobile hotspot / backup station broadband if the station LAN is down.
- **When Citizen Is Outside Kaimur District:**
  - The server rejects station routing and instructs the citizen: **`"pilot covers only Kaimur, call 112 now"`**. Citizens outside the district must call `112` directly.

---

## 4. Monthly Drill Procedure (`🧪 Pilot Drill`)

1. Nodal Officer schedules a 15-minute drill window with 2 test volunteers carrying citizen phones.
2. Volunteers tap **🧪 Run Pilot Drill** on `Sajag SOS` (skips loud station sirens and sideload automated SMS).
3. Test stations practice acknowledging within 30s, verifying **Audio+GPS** fallback if backgrounded, exporting a `SYSTEM GENERATED` JSON/PDF incident report, and closing with reason `"Pilot Drill Completed"`.
4. Verify audit chain integrity post-drill: `GET /api/police/audit/verify` -> `"valid": true`.
