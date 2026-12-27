import asyncio
import json
import os
import tempfile
import unittest


class MockRequest:
    def __init__(self, body=None, headers=None, ip="10.80.0.1"):
        self._body = body or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def json(self):
        return self._body


class FakeWebSocket:
    def __init__(self, query_params=None, incoming=None, ip="10.80.0.5"):
        self.query_params = query_params or {}
        self.headers = {}
        self.client = type("Client", (), {"host": ip})()
        self.accepted = False
        self.sent_messages = []
        self._incoming = list(incoming or [])

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=""):
        pass

    async def send_text(self, text):
        self.sent_messages.append(json.loads(text))

    async def receive_text(self):
        if not self._incoming:
            from fastapi import WebSocketDisconnect
            raise WebSocketDisconnect(code=1000)
        return self._incoming.pop(0)


class Task8DesktopOpsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task8.db")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"

        import sajag_db
        import server
        cls.sajag_db = sajag_db
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_desktop_version_manifest_and_mandatory_close_outcome(self):
        srv = self.server
        db = self.sajag_db

        ver = asyncio.run(srv.desktop_version_manifest())
        self.assertIn("version", ver)
        self.assertEqual(ver["session_max_hours"], 8)
        self.assertEqual(ver["idle_timeout_minutes"], 15)

        code, _ = db.create_enrollment_code("PNO-DSK-1", "STN-BHABHUA")
        db.register_officer_with_code("PNO-DSK-1", "Inspector Rakesh", "STN-BHABHUA", code, "DeskPass#2026")
        db.approve_officer("PNO-DSK-1")
        police_jwt = db.issue_police_jwt("PNO-DSK-1", "STN-BHABHUA", srv.SERVER_SECRET)

        cit = db.upsert_citizen_profile(
            name="Close Test",
            phone="9876548000",
            email="close@example.com",
            resident_station_id="STN-BHABHUA",
            device_id="DEV-CLS-1",
            verified_channel="phone",
            verified_dest="9876548000",
        )
        inc = db.create_incident(
            target_id="SOS-CLS1",
            citizen_id=cit["citizen_id"],
            citizen_name="Close Test",
            citizen_phone="9876548000",
            nearest_station_id="STN-BHABHUA",
            resident_station_id="STN-BHABHUA",
        )
        inc_id = inc["incident_id"]

        # Blank reason rejected with 400
        bad_close = asyncio.run(
            srv.close_police_incident_endpoint(
                inc_id,
                MockRequest({"reason": ""}, headers={"authorization": f"Bearer {police_jwt}"}),
            )
        )
        self.assertEqual(bad_close.status_code, 400)

        # Valid reason accepted, incident closed, audited
        ok_close = asyncio.run(
            srv.close_police_incident_endpoint(
                inc_id,
                MockRequest(
                    {"reason": "PCR Dispatched - Victim Assisted safely"},
                    headers={"authorization": f"Bearer {police_jwt}"},
                ),
            )
        )
        self.assertTrue(ok_close["success"])
        self.assertEqual(ok_close["incident"]["status"], "closed")

        # Stream viewers broadcast when controller opens a live stream
        srv.active_targets["SOS-VIEW1"] = {
            "ws": FakeWebSocket(),
            "native_ws": None,
            "meta": {
                "targetId": "SOS-VIEW1",
                "incident_id": inc_id,
                "sos_active": True,
                "dual_dispatch": {"nearest_station_id": "STN-BHABHUA", "resident_station_id": "STN-BHABHUA"},
            },
        }
        try:
            ctrl_ws = FakeWebSocket(
                query_params={"token": police_jwt},
                incoming=[json.dumps({"type": "request_offer", "targetId": "SOS-VIEW1"})],
            )
            asyncio.run(srv.controller_endpoint(ctrl_ws))
            viewer_msgs = [m for m in ctrl_ws.sent_messages if m.get("type") == "stream_viewers"]
            self.assertEqual(len(viewer_msgs), 1)
            self.assertEqual(viewer_msgs[0]["viewers"][0]["officer_id"], "PNO-DSK-1")
        finally:
            srv.active_targets.pop("SOS-VIEW1", None)

    def test_desktop_program_security_dpapi_and_installer_present(self):
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo_dir, "desktop/Program.cs"), "r", encoding="utf-8") as f:
            cs = f.read()
        self.assertIn("CryptProtectData", cs)
        self.assertIn("CryptUnprotectData", cs)
        self.assertIn("X-Sajag-Local-Token", cs)
        self.assertIn("FlashWindowEx", cs)
        self.assertIn("SHA256.HashData", cs)
        self.assertIn("NavigationStarting", cs)
        self.assertIn("SessionMaxMinutes = 480", cs)
        self.assertIn("IdleTimeoutMinutes = 15", cs)

        self.assertTrue(os.path.exists(os.path.join(repo_dir, "desktop/installer/SajagPoliceCAD.iss")))


if __name__ == "__main__":
    unittest.main()
