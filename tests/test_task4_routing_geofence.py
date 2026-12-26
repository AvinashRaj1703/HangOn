import asyncio
import json
import os
import tempfile
import unittest


class MockRequest:
    def __init__(self, body=None, headers=None, ip="10.40.0.1"):
        self._body = body or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def json(self):
        return self._body


class FakeWebSocket:
    def __init__(self, query_params=None, headers=None, incoming=None, ip="10.40.0.5"):
        self.query_params = query_params or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()
        self.accepted = False
        self.closed = False
        self.sent_messages = []
        self._incoming = list(incoming or [])

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=""):
        self.closed = True

    async def send_text(self, text):
        self.sent_messages.append(json.loads(text))

    async def receive_text(self):
        if not self._incoming:
            from fastapi import WebSocketDisconnect
            raise WebSocketDisconnect(code=1000)
        return self._incoming.pop(0)


class Task4RoutingGeofenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task4.db")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"

        import sajag_db
        import stations
        import server
        cls.sajag_db = sajag_db
        cls.stations = stations
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_stations_json_validation_warns_duplicates_and_unverified(self):
        warnings = self.stations.validate_stations_config(log_warnings=False)
        joined = "\n".join(warnings)
        self.assertIn("STN-MOHANIA", joined)
        self.assertIn("STN-DURGAWATI", joined)
        self.assertIn("STN-KUCCHILA", joined)
        self.assertIn("STN-NUAON", joined)
        self.assertIn("verified_with_sp=false", joined)

        client_list = self.stations.serialize_stations_for_client()
        self.assertTrue(len(client_list) >= 16)
        for stn in client_list:
            # All seeded stations have verified_with_sp=false -> unverified numbers must not be exposed as official
            self.assertFalse(stn["verified_with_sp"])
            self.assertNotIn("phone", stn)
            self.assertNotIn("duty_mobile", stn)

    def test_polygon_routing_priority_and_nearest_fallback(self):
        # Custom test stations: STN-A is farther by point distance, but has a polygon enclosing (25.10, 83.60)
        custom_stations = [
            {
                "id": "STN-FAR-POLY",
                "name": "Polygon Station",
                "short_name": "PolyStn",
                "lat": 25.30,
                "lng": 83.80,
                "phone": "0001",
                "duty_mobile": "9000000001",
                "active": True,
                "verified_with_sp": True,
                "polygon": [
                    [25.08, 83.58],
                    [25.12, 83.58],
                    [25.12, 83.62],
                    [25.08, 83.62],
                ],
            },
            {
                "id": "STN-CLOSE-PT",
                "name": "Close Center Station",
                "short_name": "CloseStn",
                "lat": 25.101,
                "lng": 83.601,
                "phone": "0002",
                "duty_mobile": "9000000002",
                "active": True,
                "verified_with_sp": True,
                "polygon": [],
            },
            {
                "id": "STN-INACTIVE",
                "name": "Inactive Station",
                "short_name": "InactiveStn",
                "lat": 25.100,
                "lng": 83.600,
                "phone": "0003",
                "duty_mobile": "9000000003",
                "active": False,
                "verified_with_sp": True,
                "polygon": [],
            },
        ]

        # Inside polygon -> chooses STN-FAR-POLY even though STN-CLOSE-PT center is much closer
        stn, _dist, method = self.stations.route_station_for_gps(25.10, 83.60, stations=custom_stations)
        self.assertEqual(method, "polygon")
        self.assertEqual(stn["id"], "STN-FAR-POLY")

        # Outside polygon -> falls back to nearest active station (ignoring STN-INACTIVE)
        stn2, _dist2, method2 = self.stations.route_station_for_gps(25.05, 83.55, stations=custom_stations)
        self.assertEqual(method2, "nearest_distance")
        self.assertEqual(stn2["id"], "STN-CLOSE-PT")

    def test_geofence_missing_gps_and_outside_district_behavior(self):
        srv = self.server
        db = self.sajag_db

        # Missing GPS must NOT default to "inside"
        self.assertFalse(srv.is_within_kaimur_district(None, None))
        inside_none, status_none = srv.evaluate_geofence(None, None)
        self.assertFalse(inside_none)
        self.assertEqual(status_none, "missing_gps")

        missing_resp = asyncio.run(srv.calculate_nearest_station(MockRequest({"lat": None, "lng": None})))
        self.assertFalse(missing_resp["in_pilot_area"])
        self.assertIsNone(missing_resp["nearest_station"])

        # Outside Kaimur (New Delhi coordinates): must return exact message and NO station routing
        outside_resp = asyncio.run(srv.calculate_nearest_station(MockRequest({"lat": 28.6139, "lng": 77.2090})))
        self.assertFalse(outside_resp["routed"])
        self.assertFalse(outside_resp["in_pilot_area"])
        self.assertIsNone(outside_resp["nearest_station"])
        self.assertEqual(outside_resp["out_of_area_msg"], "pilot covers only Kaimur, call 112 now")

        # WebSocket SOS outside Kaimur: sends exact message and does NOT route to any police controller
        cit = db.upsert_citizen_profile(
            name="Outside Tester",
            phone="9876543999",
            email="out@example.com",
            resident_station_id="STN-BHABHUA",
            device_id="DEV-OUT-1",
            verified_channel="phone",
            verified_dest="9876543999",
        )
        cit_token = db.issue_citizen_jwt(cit["citizen_id"], "DEV-OUT-1", srv.SERVER_SECRET)
        ctrl_msgs = []

        class DummyCtrl:
            async def send_text(self, text):
                ctrl_msgs.append(json.loads(text))

        ctrl_ws = DummyCtrl()
        srv.controller_sockets[ctrl_ws] = {
            "controller_id": "CTRL-OUT",
            "station_id": "STN-BHABHUA",
            "seen_targets": set(),
        }
        try:
            cit_ws = FakeWebSocket(
                query_params={"token": cit_token, "device_id": "DEV-OUT-1"},
                incoming=[
                    json.dumps({
                        "type": "sos_trigger",
                        "is_sos": True,
                        "gps": {"lat": 28.6139, "lng": 77.2090, "accuracy": 15},
                    })
                ],
            )
            asyncio.run(srv.target_endpoint(cit_ws))

            oob_alerts = [m for m in cit_ws.sent_messages if m.get("type") == "out_of_pilot_area"]
            self.assertEqual(len(oob_alerts), 1)
            self.assertEqual(oob_alerts[0]["message"], "pilot covers only Kaimur, call 112 now")

            dd_msgs = [m for m in cit_ws.sent_messages if m.get("type") == "dual_dispatch_info"]
            self.assertEqual(dd_msgs[0]["dual_dispatch"]["notified_stations"], [])
            self.assertIsNone(dd_msgs[0]["dual_dispatch"]["nearest_station_id"])
            self.assertEqual(dd_msgs[0]["dual_dispatch"]["out_of_area_warning"], "pilot covers only Kaimur, call 112 now")

            # Police controller must NOT receive target_joined or sos_alert for out-of-district SOS
            self.assertEqual([m for m in ctrl_msgs if m.get("type") in ("target_joined", "sos_alert")], [])
        finally:
            srv.controller_sockets.pop(ctrl_ws, None)


if __name__ == "__main__":
    unittest.main()
