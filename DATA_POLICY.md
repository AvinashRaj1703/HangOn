# Data Governance, Privacy & Retention Policy — Sajag Pilot

## 1. Data Stored in System Database (`sajag.db`)

| Table / Data | Fields Stored | Purpose | Access Scope |
| --- | --- | --- | --- |
| `officers` | `officer_id`, `name`, `station_id`, Argon2id `password_hash`, optional TOTP secret, `status` | Authenticate & authorize police station access | District Nodal Admin only (hashes never exposed via API) |
| `citizens` | `citizen_id`, `name`, `phone`/`email`, chosen `resident_station_id`, `device_id` | Verify identity via OTP & bind SOS resident station routing | Seen only by Nearest + Resident stations **while SOS is active** |
| `incidents` & `incident_events` | Incident ID, status, GPS trail, timestamps, ack/escalation/closure outcomes | Dispatch tracking & post-incident accountability timeline | Authorized stations (`Nearest`, `Resident`) & District HQ |
| `evidence_files` *(OFF by default)* | File path, media type, **SHA-256**, size, `expires_at` (`30` days) | Evidence support when explicitly enabled by SP order (`EVIDENCE_RECORDING_ENABLED=true`) | Authorized station officers |
| `audit_log` | Timestamp, event type, actor, IP, details, `prev_hash`, `entry_hash` | Tamper-evident append-only auditability of logins, stream opens, exports, revocations, deletions | Nodal Admin / Auditor |

---

## 2. Confidentiality & Evidentiary Notice

* **Zero Pre-SOS Streaming:** Standby clients do not stream camera, microphone, or live video to police dashboards until the user explicitly triggers SOS.
* **Evidentiary Support (Not Self-Authenticating):** Exports (`PDF` / `JSON`) are labelled **`SYSTEM GENERATED`** with SHA-256 hashes solely for integrity verification. Legal admissibility in Indian courts requires an accompanying **Section 63 certificate under the Bharatiya Sakshya Adhiniyam (BSA), 2023**.

---

## 3. Retention & Automatic Purge

* **Media Recording (`EVIDENCE_RECORDING_ENABLED`):** **OFF by default.** If enabled for the pilot, files are retained for **30 days** (`EVIDENCE_RETENTION_DAYS=30`) and automatically deleted from disk by `_incident_escalation_and_purge_watcher`, logging `EVIDENCE_PURGED`.
* **Daily Backups:** `scripts/daily_backup.sh` rotates compressed database backups every **30 days** (`BACKUP_RETENTION_DAYS=30`).

---

## 4. Digital Personal Data Protection (DPDP) Act, 2023 Alignment

* **Notice & Explicit Consent:** Citizen app presents a bilingual (English + हिन्दी) Privacy Notice detailing what is collected, who sees it, retention, and deletion **before** profile creation.
* **Purpose Limitation:** Citizen contact and live media/GPS are processed strictly for user-initiated emergency response within the Kaimur pilot.
* **Right to Erasure (In-App Deletion):** Citizens can delete their account anytime via **🗑️ Delete My Account & Data** (`DELETE /api/citizen/account`), which deletes their row from `citizens`, anonymizes PII (`citizen_name = '[DELETED]'`, `citizen_phone = ''`) on historical incidents, immediately invalidates their JWT, and wipes `AndroidKeyStore` storage.
* **Privacy Policy URL & Grievance Redressal:** Hosted at `/privacy` (`PRIVACY_POLICY_URL`) with district nodal officer contact details set before launch.
