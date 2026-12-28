import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest


class MockRequest:
    def __init__(self, body, headers=None, ip="10.20.0.1"):
        self._body = body
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def json(self):
        return self._body


class FakeWebSocket:
    def __init__(self, query_params=None, headers=None, incoming=None, ip="10.20.0.5"):
        self.query_params = query_params or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()
        self.accepted = False
        self.closed = False
        self.close_code = None
        self.close_reason = None
        self.sent_messages = []
        self._incoming = list(incoming or [])

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=""):
        self.closed = True
        self.close_code = code
        self.close_reason = reason

    async def send_text(self, text):
        self.sent_messages.append(json.loads(text))

    async def receive_text(self):
        if not self._incoming:
            from fastapi import WebSocketDisconnect
            raise WebSocketDisconnect(code=1000)
        return self._incoming.pop(0)


class Task2CitizenAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task2.db")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"
        os.environ.pop("DEBUG", None)

        import sajag_db
        import server
        cls.sajag_db = sajag_db
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("DEBUG", None)
        cls.tmpdir.cleanup()

    def test_otp_rate_limits_and_no_secret_leak_when_debug_false(self):
        srv = self.server

        # Temporarily bypass cooldown inside this test when hitting daily cap
        orig_cooldown = srv.OTP_RESEND_COOLDOWN_SECONDS
        orig_sms_fn = srv._deliver_sms_otp_sync
        try:
            # 1) DEBUG not enabled + delivery fails -> 503 and NO OTP printed to stdout
            srv._deliver_sms_otp_sync = lambda phone, otp: False
            os.environ["DEBUG"] = "false"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                resp = asyncio.run(
                    srv.send_citizen_otp(
                        MockRequest({"channel": "phone", "destination": "9876543210", "name": "Ravi"}, ip="10.20.1.1")
                    )
                )
            self.assertEqual(resp.status_code, 503)
            self.assertNotIn("[DEBUG OTP]", buf.getvalue())

            # 2) DEBUG=true + delivery fails -> succeeds & logs OTP; daily cap = 5 per destination
            os.environ["DEBUG"] = "true"
            srv.OTP_RESEND_COOLDOWN_SECONDS = 0
            for i in range(srv.OTP_DAILY_CAP_DEST):
                res = asyncio.run(
                    srv.send_citizen_otp(
                        MockRequest({"channel": "phone", "destination": "9111111111", "name": "Ravi"}, ip="10.20.1.2")
                    )
                )
                self.assertTrue(isinstance(res, dict) and res.get("success") is True, f"Attempt {i} failed: {res}")

            capped = asyncio.run(
                srv.send_citizen_otp(
                    MockRequest({"channel": "phone", "destination": "9111111111", "name": "Ravi"}, ip="10.20.1.3")
                )
            )
            self.assertEqual(capped.status_code, 429)

            # 3) Per-IP daily cap = 20 across different destinations
            ip = "10.20.1.99"
            for i in range(srv.OTP_DAILY_CAP_IP):
                dest = f"922222{1000 + i}"
                res = asyncio.run(
                    srv.send_citizen_otp(MockRequest({"channel": "phone", "destination": dest}, ip=ip))
                )
                self.assertTrue(isinstance(res, dict) and res.get("success") is True)

            ip_capped = asyncio.run(
                srv.send_citizen_otp(MockRequest({"channel": "phone", "destination": "9222229999"}, ip=ip))
            )
            self.assertEqual(ip_capped.status_code, 429)
        finally:
            srv.OTP_RESEND_COOLDOWN_SECONDS = orig_cooldown
            srv._deliver_sms_otp_sync = orig_sms_fn
            os.environ.pop("DEBUG", None)

    def _register_citizen_via_otp(self, channel="phone", destination="9876500001", email="", device_id="DEV-UNIT-1", station="Bhabhua Police Station", ip="10.20.2.1"):
        srv = self.server
        captured = {}
        orig_sms = srv._deliver_sms_otp_sync
        orig_email = srv._deliver_email_otp_sync
        orig_cooldown = srv.OTP_RESEND_COOLDOWN_SECONDS
        srv._deliver_sms_otp_sync = lambda p, code: captured.setdefault("otp", code) or True
        srv._deliver_email_otp_sync = lambda e, code, name="": captured.setdefault("otp", code) or True
        srv.OTP_RESEND_COOLDOWN_SECONDS = 0
        try:
            send_res = asyncio.run(
                srv.send_citizen_otp(MockRequest({"channel": channel, "destination": destination, "name": "Aman Kumar"}, ip=ip))
            )
            self.assertTrue(isinstance(send_res, dict) and send_res.get("success"))
            verify_res = asyncio.run(
                srv.verify_citizen_otp(
                    MockRequest(
                        {
                            "channel": channel,
                            "destination": destination,
                            "otp": captured["otp"],
                            "name": "Aman Kumar",
                            "phone": destination if channel == "phone" else "",
                            "email": email or (destination if channel == "email" else ""),
                            "home_police_station": station,
                            "device_id": device_id,
                        },
                        ip=ip,
                    )
                )
            )
            self.assertTrue(isinstance(verify_res, dict) and verify_res.get("success"), f"Verify failed: {verify_res}")
            return verify_res
        finally:
            srv._deliver_sms_otp_sync = orig_sms
            srv._deliver_email_otp_sync = orig_email
            srv.OTP_RESEND_COOLDOWN_SECONDS = orig_cooldown

    def test_citizen_jwt_device_binding_and_profile_update_rate_limit(self):
        srv = self.server
        db = self.sajag_db
        reg = self._register_citizen_via_otp(channel="phone", destination="9876500002", device_id="ANDROID-DEV-A", station="Mohania Police Station")
        token = reg["citizen_token"]
        cid = reg["citizen_id"]
        self.assertTrue(token)

        # Device mismatch rejected on verify_citizen_jwt & profile update
        self.assertIsNone(db.verify_citizen_jwt(token, srv.SERVER_SECRET, expected_device_id="WRONG-DEV"))
        bad_upd = asyncio.run(
            srv.update_citizen_profile_endpoint(
                MockRequest(
                    {"home_police_station": "Bhabhua Police Station"},
                    headers={"authorization": f"Bearer {token}", "x-device-id": "WRONG-DEV"},
                    ip="10.20.2.10",
                )
            )
        )
        self.assertEqual(bad_upd.status_code, 401)

        # Valid device updates resident station in DB up to 5 times / 15 min
        for i in range(srv.PROFILE_UPDATE_MAX_ATTEMPTS):
            target_stn = "Chainpur Police Station" if i % 2 == 0 else "Mohania Police Station"
            ok_upd = asyncio.run(
                srv.update_citizen_profile_endpoint(
                    MockRequest(
                        {"home_police_station": target_stn},
                        headers={"authorization": f"Bearer {token}", "x-device-id": "ANDROID-DEV-A"},
                        ip="10.20.2.11",
                    )
                )
            )
            self.assertTrue(isinstance(ok_upd, dict) and ok_upd.get("success"))

        db_row = db.get_citizen(cid)
        self.assertEqual(db_row["resident_station_id"], "STN-CHAINPUR")

        # 6th update -> 429 rate limited
        lim_upd = asyncio.run(
            srv.update_citizen_profile_endpoint(
                MockRequest(
                    {"home_police_station": "Bhabhua Police Station"},
                    headers={"authorization": f"Bearer {token}", "x-device-id": "ANDROID-DEV-A"},
                    ip="10.20.2.11",
                )
            )
        )
        self.assertEqual(lim_upd.status_code, 429)

    def test_direct_citizen_register_without_otp_issues_device_bound_jwt(self):
        srv = self.server
        db = self.sajag_db
        cfg = asyncio.run(srv.get_citizen_app_config())
        self.assertFalse(cfg["otp_required"])

        reg = asyncio.run(
            srv.register_citizen_without_otp(
                MockRequest(
                    {
                        "name": "Direct Pilot User",
                        "phone": "9876500099",
                        "email": "direct@example.com",
                        "home_police_station": "Mohania Police Station",
                        "device_id": "ANDROID-NO-OTP-1",
                    },
                    ip="10.20.2.90",
                )
            )
        )
        self.assertTrue(isinstance(reg, dict) and reg.get("success") is True)
        self.assertTrue(reg.get("citizen_token"))
        cit = db.verify_citizen_jwt(reg["citizen_token"], srv.SERVER_SECRET, expected_device_id="ANDROID-NO-OTP-1")
        self.assertIsNotNone(cit)
        self.assertEqual(cit["resident_station_id"], "STN-MOHANIA")

    def test_target_ws_auth_station_antispoof_limits_and_drill(self):
        srv = self.server
        reg = self._register_citizen_via_otp(
            channel="email",
            destination="dev.b@example.com",
            device_id="ANDROID-DEV-B",
            station="Mohania Police Station",
            ip="10.20.3.1",
        )
        token = reg["citizen_token"]

        # 1) Anonymous WS rejected with 4001
        anon_ws = FakeWebSocket(query_params={}, ip="10.20.3.2")
        asyncio.run(srv.target_endpoint(anon_ws))
        self.assertFalse(anon_ws.accepted)
        self.assertEqual(anon_ws.close_code, 4001)

        # 2) Wrong device_id rejected with 4001
        wrong_dev_ws = FakeWebSocket(query_params={"token": token, "device_id": "HIJACKED-DEV"}, ip="10.20.3.2")
        asyncio.run(srv.target_endpoint(wrong_dev_ws))
        self.assertFalse(wrong_dev_ws.accepted)
        self.assertEqual(wrong_dev_ws.close_code, 4001)

        # 3) Oversize message (> 64 KB) closes with 1009
        oversize_payload = json.dumps({"type": "gps_update", "pad": "X" * 70000})
        big_ws = FakeWebSocket(
            query_params={"token": token, "device_id": "ANDROID-DEV-B"},
            incoming=[oversize_payload],
            ip="10.20.3.3",
        )
        asyncio.run(srv.target_endpoint(big_ws))
        self.assertTrue(big_ws.accepted)
        self.assertEqual(big_ws.close_code, 1009)

        # 4) Authenticated WS ignores client spoofed home_police_station, respects DB resident_station,
        #    propagates is_drill flag, enforces 25 msg/s per-socket cap and 3 new SOS / 10 min cap
        captured_broadcasts = []

        class DummyControllerWs:
            async def send_text(self, text):
                captured_broadcasts.append(json.loads(text))

        dummy_ctrl = DummyControllerWs()
        srv.controller_sockets[dummy_ctrl] = {
            "controller_id": "CTRL-TEST-1",
            "station_id": "STN-MOHANIA",
            "station_name": "Mohania Police Station",
            "is_district_hq": False,
            "officer_id": "PNO-TEST",
            "seen_targets": set(),
        }
        try:
            incoming_msgs = []
            # Burst 30 quick non-SOS gps_update messages with spoofed station; expect >25 to trigger rate_limited
            for _ in range(30):
                incoming_msgs.append(
                    json.dumps({
                        "type": "gps_update",
                        "gps": {"lat": 25.04, "lng": 83.61},
                        "home_police_station": "Durgawati Police Station",
                        "citizen_profile": {"name": "SPOOFED HACKER", "home_police_station": "Durgawati Police Station"},
                    })
                )
            spam_ws = FakeWebSocket(
                query_params={"token": token, "device_id": "ANDROID-DEV-B"},
                incoming=incoming_msgs,
                ip="10.20.3.4",
            )
            asyncio.run(srv.target_endpoint(spam_ws))
            self.assertTrue(any(m.get("type") == "rate_limited" for m in spam_ws.sent_messages))

            # Verify dual_dispatch_info used DB resident station (Mohania), NOT spoofed Durgawati
            dd_msgs = [m for m in spam_ws.sent_messages if m.get("type") == "dual_dispatch_info"]
            self.assertTrue(len(dd_msgs) > 0)
            self.assertEqual(dd_msgs[0]["dual_dispatch"]["resident_station_id"], "STN-MOHANIA")

            # Now test 3 SOS triggers allowed + 4th SOS rejected with sos_rate_limited
            # Also test is_drill propagation on controller broadcast
            sos_incoming = [
                json.dumps({"type": "sos_trigger", "is_sos": True, "is_drill": True, "mode": "drill", "gps": {"lat": 25.04, "lng": 83.61}}),
                json.dumps({"type": "sos_stop"}),
                json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
                json.dumps({"type": "sos_stop"}),
                json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
                json.dumps({"type": "sos_stop"}),
                json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
            ]
            sos_ws = FakeWebSocket(
                query_params={"token": token, "device_id": "ANDROID-DEV-B"},
                incoming=sos_incoming,
                ip="10.20.3.5",
            )
            asyncio.run(srv.target_endpoint(sos_ws))

            self.assertTrue(any(m.get("type") == "sos_rate_limited" for m in sos_ws.sent_messages))
            drill_alerts = [m for m in captured_broadcasts if m.get("type") == "sos_alert" and m.get("is_drill") is True]
            self.assertEqual(len(drill_alerts), 1)
            self.assertEqual(drill_alerts[0]["citizen_profile"]["name"], "Aman Kumar")
            self.assertEqual(drill_alerts[0]["citizen_profile"]["home_police_station"], "Mohania Police Station (मोहनिया थाना)")
        finally:
            srv.controller_sockets.pop(dummy_ctrl, None)


if __name__ == "__main__":
    unittest.main()
