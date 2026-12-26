import asyncio
import base64
import hashlib
import hmac
import json
import os
import tempfile
import unittest


class MockRequest:
    def __init__(self, body=None, headers=None, ip="10.50.0.1"):
        self._body = body or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def json(self):
        return self._body


class FakeWebSocket:
    def __init__(self, query_params=None, headers=None, incoming=None, ip="10.50.0.5"):
        self.query_params = query_params or {}
        self.headers = headers or {}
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


class Task5WebRtcMetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task5.db")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"
        os.environ["TURN_SECRET"] = "test-turn-shared-secret-key-987654321"
        os.environ["TURN_HOST"] = "turn.kaimur.sajag.in"

        import sajag_db
        import server
        cls.sajag_db = sajag_db
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("TURN_SECRET", None)
        os.environ.pop("TURN_HOST", None)
        cls.tmpdir.cleanup()

    def test_authenticated_turn_rest_ice_config_and_tcp_443_fallback(self):
        srv = self.server
        db = self.sajag_db

        # Unauthenticated request rejected
        unauth = asyncio.run(srv.get_webrtc_ice_config(MockRequest()))
        self.assertEqual(unauth.status_code, 401)

        # Authenticated citizen receives time-limited HMAC TURN credentials + TCP/443 fallback + STUN
        cit = db.upsert_citizen_profile(
            name="Turn Tester",
            phone="9876544111",
            email="turn@example.com",
            resident_station_id="STN-BHABHUA",
            device_id="DEV-TURN-1",
            verified_channel="phone",
            verified_dest="9876544111",
        )
        cit_token = db.issue_citizen_jwt(cit["citizen_id"], "DEV-TURN-1", srv.SERVER_SECRET)
        res = asyncio.run(
            srv.get_webrtc_ice_config(
                MockRequest(headers={"authorization": f"Bearer {cit_token}", "x-device-id": "DEV-TURN-1"})
            )
        )
        self.assertTrue(res["success"])
        self.assertTrue(res["turn_enabled"])
        self.assertEqual(res["adaptive_profile"]["height"], 360)
        self.assertEqual(res["adaptive_profile"]["fps"], 15)

        all_urls = []
        turn_entry = None
        for item in res["iceServers"]:
            urls = item.get("urls", [])
            if isinstance(urls, str):
                urls = [urls]
            all_urls.extend(urls)
            if "username" in item and turn_entry is None:
                turn_entry = item

        self.assertIsNotNone(turn_entry)
        self.assertTrue(any("turn:turn.kaimur.sajag.in:443?transport=tcp" in u for u in all_urls))
        self.assertTrue(any("turns:turn.kaimur.sajag.in:443?transport=tcp" in u for u in all_urls))
        self.assertTrue(any(u.startswith("stun:turn.kaimur.sajag.in:3478") for u in all_urls))

        # Verify TURN REST API HMAC-SHA1 credential formula matches coturn use-auth-secret
        username = turn_entry["username"]
        expected_cred = base64.b64encode(
            hmac.new(b"test-turn-shared-secret-key-987654321", username.encode("utf-8"), hashlib.sha1).digest()
        ).decode("ascii")
        self.assertEqual(turn_entry["credential"], expected_cred)

    def test_no_hardcoded_google_stun_in_clients(self):
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("target_web.html", "dashboard.html", "android/app/src/main/assets/target_web.html"):
            with open(os.path.join(repo_dir, rel), "r", encoding="utf-8") as f:
                content = f.read()
            self.assertNotIn("stun.l.google.com", content)
            self.assertNotIn("stun.cloudflare.com", content)
            self.assertIn("/api/webrtc/ice-config", content)

    def test_server_metrics_tracks_streams_bandwidth_and_turn_usage(self):
        srv = self.server
        db = self.sajag_db

        code, _ = db.create_enrollment_code("PNO-MET-1", "STN-BHABHUA")
        db.register_officer_with_code("PNO-MET-1", "Metrics Officer", "STN-BHABHUA", code, "Pass#2026!")
        db.approve_officer("PNO-MET-1")
        police_jwt = db.issue_police_jwt("PNO-MET-1", "STN-BHABHUA", srv.SERVER_SECRET)

        cit = db.upsert_citizen_profile(
            name="Stream Metric Cit",
            phone="9876544222",
            email="met@example.com",
            resident_station_id="STN-BHABHUA",
            device_id="DEV-MET-1",
            verified_channel="phone",
            verified_dest="9876544222",
        )
        cit_token = db.issue_citizen_jwt(cit["citizen_id"], "DEV-MET-1", srv.SERVER_SECRET)

        ws_cit = FakeWebSocket(
            query_params={"token": cit_token, "device_id": "DEV-MET-1"},
            incoming=[
                json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
                json.dumps({
                    "type": "webrtc_stats",
                    "bitrate_kbps": 650,
                    "rtt_ms": 180,
                    "packet_loss_pct": 1.2,
                    "quality": "good",
                    "mode": "video_360p_15fps",
                    "using_turn": True,
                    "bytes_sent": 250000,
                }),
            ],
        )
        # Keep active_targets entry intact during metrics check by inspecting before disconnect?
        # target_endpoint removes disconnected sockets in finally; test metrics cumulatives + active snapshot
        before_starts = srv.STREAM_METRICS["total_streams_started"]
        asyncio.run(srv.target_endpoint(ws_cit))

        m = asyncio.run(srv.get_server_metrics(MockRequest(headers={"authorization": f"Bearer {police_jwt}"})))
        self.assertTrue(m["success"])
        self.assertGreaterEqual(m["total_streams_started"], before_starts + 1)
        self.assertGreater(m["total_bytes_relayed"], 0)
        self.assertGreaterEqual(m["turn_credentials_issued"], 1)


if __name__ == "__main__":
    unittest.main()
