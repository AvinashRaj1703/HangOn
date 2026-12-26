import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest


class MockRequest:
    def __init__(self, body=None, headers=None, ip="10.30.0.1"):
        self._body = body or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def json(self):
        return self._body


class FakeWebSocket:
    def __init__(self, query_params=None, headers=None, incoming=None, ip="10.30.0.5"):
        self.query_params = query_params or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()
        self.accepted = False
        self.closed = False
        self.close_code = None
        self.sent_messages = []
        self._incoming = list(incoming or [])

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=""):
        self.closed = True
        self.close_code = code

    async def send_text(self, text):
        self.sent_messages.append(json.loads(text))

    async def receive_text(self):
        if not self._incoming:
            from fastapi import WebSocketDisconnect
            raise WebSocketDisconnect(code=1000)
        return self._incoming.pop(0)


class Task3PersistenceAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task3.db")
        cls.evidence_dir = os.path.join(cls.tmpdir.name, "evidence")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["EVIDENCE_DIR"] = cls.evidence_dir
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"
        os.environ.pop("EVIDENCE_RECORDING_ENABLED", None)

        import sajag_db
        import server
        cls.sajag_db = sajag_db
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("EVIDENCE_RECORDING_ENABLED", None)
        os.environ.pop("ACK_TIMEOUT_SECONDS", None)
        cls.tmpdir.cleanup()

    def _create_approved_officer(self, officer_id, station_id):
        db = self.sajag_db
        code, _ = db.create_enrollment_code(officer_id, station_id)
        ok, msg = db.register_officer_with_code(officer_id, f"Officer {officer_id}", station_id, code, "StrongPass#2026")
        self.assertTrue(ok, msg)
        ok, msg = db.approve_officer(officer_id)
        self.assertTrue(ok, msg)
        return db.issue_police_jwt(officer_id, station_id, self.server.SERVER_SECRET)

    def test_append_only_hash_chained_audit_log_and_sqlalchemy_tables(self):
        db = self.sajag_db
        db.log_audit("TEST_EVENT_1", actor="PNO-1", ip="1.2.3.4", detail="alpha")
        db.log_audit("TEST_EVENT_2", actor="PNO-2", ip="1.2.3.5", detail="beta")

        valid, count, broken_id = db.verify_audit_chain()
        self.assertTrue(valid, f"Audit chain broken at id={broken_id}")
        self.assertGreaterEqual(count, 2)

        # Append-only SQLite trigger blocks UPDATE and DELETE
        conn = db.get_db_conn()
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE audit_log SET detail = 'tampered' WHERE id = 1")
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM audit_log WHERE id = 1")

            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for expected in ("officers", "stations", "citizens", "incidents", "incident_events", "audit_log", "evidence_files"):
                self.assertIn(expected, tables)
        finally:
            conn.close()

    def test_incident_survival_ack_escalation_evidence_and_export(self):
        db = self.sajag_db
        srv = self.server

        # Create citizen & approved officers for Nearest (Bhabhua) and Resident (Mohania)
        cit = db.upsert_citizen_profile(
            name="Seema Devi",
            phone="9876543219",
            email="seema@example.com",
            resident_station_id="STN-MOHANIA",
            device_id="ANDROID-SEEMA",
            verified_channel="phone",
            verified_dest="9876543219",
        )
        cit_token = db.issue_citizen_jwt(cit["citizen_id"], "ANDROID-SEEMA", srv.SERVER_SECRET)
        bhabhua_jwt = self._create_approved_officer("PNO-BHB-1", "STN-BHABHUA")
        mohania_jwt = self._create_approved_officer("PNO-MHN-1", "STN-MOHANIA")

        # 1) Trigger SOS near Bhabhua (25.0417, 83.6128) with 1s ACK timeout -> persists across simulated restart
        os.environ["ACK_TIMEOUT_SECONDS"] = "1"
        ws_cit = FakeWebSocket(
            query_params={"token": cit_token, "device_id": "ANDROID-SEEMA"},
            incoming=[
                json.dumps({
                    "type": "sos_trigger",
                    "is_sos": True,
                    "gps": {"lat": 25.0417, "lng": 83.6128, "accuracy": 12},
                }),
                json.dumps({
                    "type": "gps_update",
                    "is_sos": True,
                    "gps": {"lat": 25.0422, "lng": 83.6132, "accuracy": 10},
                }),
            ],
        )
        # Keep incident open cleanly (on disconnect server closes ws but does NOT auto-close SOS incident in DB)
        asyncio.run(srv.target_endpoint(ws_cit))

        open_incidents = db.list_incidents(include_closed=False)
        self.assertTrue(len(open_incidents) >= 1)
        inc = [i for i in open_incidents if i["citizen_id"] == cit["citizen_id"]][0]
        inc_id = inc["incident_id"]
        self.assertEqual(inc["nearest_station_id"], "STN-BHABHUA")
        self.assertEqual(inc["resident_station_id"], "STN-MOHANIA")
        self.assertEqual(inc["status"], "active")

        # Simulate server restart: clear in-memory active_targets and restore from SQLite
        srv.active_targets.clear()
        restored = srv.restore_open_incidents_from_db()
        self.assertGreaterEqual(restored, 1)
        self.assertIn(inc["target_id"], srv.active_targets)

        # 2) Attach connected dashboard socket and wait past 1s ACK timeout -> escalation fires + red banner sent to all
        dash_ws = FakeWebSocket()
        srv.controller_sockets[dash_ws] = {
            "controller_id": "CTRL-MHN",
            "officer_id": "PNO-MHN-1",
            "station_id": "STN-MOHANIA",
            "seen_targets": set(),
        }
        try:
            time.sleep(1.15)
            escalated = asyncio.run(srv.process_overdue_escalations_once())
            self.assertTrue(any(e["incident_id"] == inc_id for e in escalated))
            self.assertTrue(any(m.get("type") == "incident_escalated" and m.get("incident_id") == inc_id for m in dash_ws.sent_messages))

            # Acknowledge via API endpoint
            ack_res = asyncio.run(
                srv.acknowledge_police_incident(
                    inc_id,
                    MockRequest(headers={"authorization": f"Bearer {mohania_jwt}"}, ip="10.30.1.5"),
                )
            )
            self.assertTrue(ack_res["success"])
            self.assertEqual(ack_res["incident"]["status"], "acknowledged")
            self.assertTrue(any(m.get("type") == "incident_acknowledged" and m.get("incident_id") == inc_id for m in dash_ws.sent_messages))
        finally:
            srv.controller_sockets.pop(dash_ws, None)

        # 3) Recording OFF by default -> 403; when SP enables -> saves with SHA-256 & 30d retention + purges expired
        payload_b64 = base64.b64encode(b"test-jpeg-evidence-bytes").decode("ascii")
        expected_sha = hashlib.sha256(b"test-jpeg-evidence-bytes").hexdigest()

        denied_ev = asyncio.run(
            srv.store_incident_evidence_endpoint(
                inc_id,
                MockRequest(
                    {"data_base64": payload_b64, "media_type": "image/jpeg", "ext": "jpg"},
                    headers={"authorization": f"Bearer {bhabhua_jwt}"},
                ),
            )
        )
        self.assertEqual(denied_ev.status_code, 403)

        os.environ["EVIDENCE_RECORDING_ENABLED"] = "true"
        ok_ev = asyncio.run(
            srv.store_incident_evidence_endpoint(
                inc_id,
                MockRequest(
                    {"data_base64": payload_b64, "media_type": "image/jpeg", "ext": "jpg"},
                    headers={"authorization": f"Bearer {bhabhua_jwt}"},
                ),
            )
        )
        self.assertTrue(ok_ev["success"])
        self.assertEqual(ok_ev["evidence"]["sha256"], expected_sha)
        self.assertIn("BSA", ok_ev["notice"])
        self.assertNotIn("court-admissible", ok_ev["notice"].lower())
        ev_file_path = ok_ev["evidence"]["file_path"]
        self.assertTrue(os.path.exists(ev_file_path))

        # 4) Export JSON and PDF with timeline + hashes + "SYSTEM GENERATED" + BSA 2023 s.63 notice
        json_resp = asyncio.run(
            srv.export_incident_endpoint(
                inc_id,
                MockRequest(headers={"authorization": f"Bearer {bhabhua_jwt}"}),
                format="json",
            )
        )
        export_json = json.loads(json_resp.body.decode("utf-8"))
        self.assertEqual(export_json["label"], "SYSTEM GENERATED")
        self.assertIn("BSA", export_json["notice"])
        self.assertIn("s.63", export_json["notice"].lower().replace("section 63", "s.63"))
        self.assertEqual(len(export_json["evidence_files"]), 1)
        self.assertEqual(export_json["evidence_files"][0]["sha256"], expected_sha)
        self.assertGreaterEqual(len(export_json["timeline"]), 3)

        pdf_resp = asyncio.run(
            srv.export_incident_endpoint(
                inc_id,
                MockRequest(headers={"authorization": f"Bearer {bhabhua_jwt}"}),
                format="pdf",
            )
        )
        self.assertEqual(pdf_resp.media_type, "application/pdf")
        self.assertTrue(pdf_resp.body.startswith(b"%PDF-1.4"))
        self.assertIn(b"SYSTEM GENERATED", pdf_resp.body)
        self.assertIn(expected_sha.encode("ascii"), pdf_resp.body)

        # Verify auto-delete purge removes expired evidence
        purged = db.purge_expired_evidence(now_ts=time.time() + 31 * 86400)
        self.assertEqual(purged, 1)
        self.assertFalse(os.path.exists(ev_file_path))

        # Finally verify the full audit chain remains intact after all events
        valid, count, broken_id = db.verify_audit_chain()
        self.assertTrue(valid, f"Audit chain broken at id={broken_id}")
        self.assertGreaterEqual(count, 5)


if __name__ == "__main__":
    unittest.main()
