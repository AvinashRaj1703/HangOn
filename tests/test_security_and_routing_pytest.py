import asyncio
import json
import os
import tempfile
import time

import jwt
import pytest


class _MockReq:
    def __init__(self, body=None, headers=None, ip="10.90.0.1"):
        self._body = body or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def json(self):
        return self._body


class _FakeWS:
    def __init__(self, query_params=None, incoming=None, ip="10.90.0.5"):
        self.query_params = query_params or {}
        self.headers = {}
        self.client = type("Client", (), {"host": ip})()
        self.accepted = False
        self.closed = False
        self.close_code = None
        self.sent = []
        self._incoming = list(incoming or [])

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=""):
        self.closed = True
        self.close_code = code

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def receive_text(self):
        if not self._incoming:
            from fastapi import WebSocketDisconnect
            raise WebSocketDisconnect(code=1000)
        return self._incoming.pop(0)


@pytest.fixture(scope="module")
def env_ctx():
    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ["SAJAG_DB_PATH"] = os.path.join(tmpdir, "pytest_sajag.db")
        os.environ["SERVER_SECRET"] = "pytest-strong-secret-key-at-least-32-chars-0123456789"
        os.environ.pop("DEBUG", None)

        import sajag_db
        import stations
        import server

        yield sajag_db, stations, server


def _make_approved_officer(sajag_db, server, officer_id, station_id):
    code, _ = sajag_db.create_enrollment_code(officer_id, station_id)
    ok, msg = sajag_db.register_officer_with_code(officer_id, f"Officer {officer_id}", station_id, code, "StrongPass#2026")
    assert ok, msg
    ok, msg = sajag_db.approve_officer(officer_id)
    assert ok, msg
    return sajag_db.issue_police_jwt(officer_id, station_id, server.SERVER_SECRET)


def test_auth_forged_expired_revoked_and_wrong_station_denied(env_ctx):
    db, _, srv = env_ctx

    # 1. Forged token rejected
    forged = jwt.encode(
        {"sub": "PNO-PT-1", "role": "police", "station_id": "STN-BHABHUA", "exp": int(time.time()) + 3600},
        "wrong-signing-key",
        algorithm="HS256",
    )
    assert srv.verify_police_token(forged) is None
    assert srv.verify_police_token("TOKEN-KAIMUR-FORGED") is None

    # 2. Expired token rejected
    bhb_jwt = _make_approved_officer(db, srv, "PNO-PT-1", "STN-BHABHUA")
    expired = jwt.encode(
        {"sub": "PNO-PT-1", "role": "police", "station_id": "STN-BHABHUA", "exp": int(time.time()) - 10},
        srv.SERVER_SECRET,
        algorithm="HS256",
    )
    assert srv.verify_police_token(expired) is None

    ws_exp = _FakeWS(query_params={"token": expired})
    asyncio.run(srv.controller_endpoint(ws_exp))
    assert not ws_exp.accepted
    assert ws_exp.close_code == 4003

    # 3. Wrong-station access denied (403 on ACK/export/close)
    wrong_jwt = _make_approved_officer(db, srv, "PNO-PT-WRONG", "STN-CHAND")
    cit = db.upsert_citizen_profile("Asha", "9876549001", "asha@ex.com", "STN-MOHANIA", "DEV-PT-1", "phone", "9876549001")
    inc = db.create_incident("SOS-PT1", cit["citizen_id"], "Asha", "9876549001", "STN-BHABHUA", "STN-MOHANIA")

    deny_ack = asyncio.run(
        srv.acknowledge_police_incident(inc["incident_id"], _MockReq(headers={"authorization": f"Bearer {wrong_jwt}"}))
    )
    assert deny_ack.status_code == 403

    deny_exp = asyncio.run(
        srv.export_incident_endpoint(inc["incident_id"], _MockReq(headers={"authorization": f"Bearer {wrong_jwt}"}), format="json")
    )
    assert deny_exp.status_code == 403

    deny_cls = asyncio.run(
        srv.close_police_incident_endpoint(
            inc["incident_id"],
            _MockReq({"reason": "unauthorized attempt"}, headers={"authorization": f"Bearer {wrong_jwt}"}),
        )
    )
    assert deny_cls.status_code == 403

    # 4. Revoked officer immediately rejected on REST & WS
    assert srv.verify_police_token(bhb_jwt) is not None
    ok, _ = db.revoke_officer("PNO-PT-1")
    assert ok
    assert srv.verify_police_token(bhb_jwt) is None
    ws_rev = _FakeWS(query_params={"token": bhb_jwt})
    asyncio.run(srv.controller_endpoint(ws_rev))
    assert ws_rev.close_code == 4003


def test_routing_nearest_polygon_missing_gps_and_out_of_district(env_ctx):
    _, stns, srv = env_ctx

    # Nearest by distance inside Kaimur (near Mohania)
    res_mhn = asyncio.run(srv.calculate_nearest_station(_MockReq({"lat": 25.1678, "lng": 83.6189})))
    assert res_mhn["routed"] is True
    assert res_mhn["nearest_station"]["id"] == "STN-MOHANIA"

    # Optional polygon jurisdiction overrides closer point center
    poly_stations = [
        {
            "id": "STN-POLY-TEST",
            "name": "Poly Station",
            "short_name": "Poly",
            "lat": 25.30,
            "lng": 83.80,
            "active": True,
            "polygon": [[25.00, 83.55], [25.06, 83.55], [25.06, 83.65], [25.00, 83.65]],
        },
        {
            "id": "STN-CENTER-TEST",
            "name": "Center Station",
            "short_name": "Center",
            "lat": 25.041,
            "lng": 83.612,
            "active": True,
            "polygon": [],
        },
    ]
    picked, _, method = stns.route_station_for_gps(25.04, 83.61, stations=poly_stations)
    assert method == "polygon"
    assert picked["id"] == "STN-POLY-TEST"

    # Out of district -> no station routed, returns exact 112 instruction
    res_out = asyncio.run(srv.calculate_nearest_station(_MockReq({"lat": 28.6139, "lng": 77.2090})))
    assert res_out["routed"] is False
    assert res_out["nearest_station"] is None
    assert res_out["out_of_area_msg"] == "pilot covers only Kaimur, call 112 now"

    # Missing GPS -> never defaults to inside
    assert srv.is_within_kaimur_district(None, None) is False


def test_otp_limits_and_sos_rate_limits(env_ctx):
    db, _, srv = env_ctx

    orig_cd = srv.OTP_RESEND_COOLDOWN_SECONDS
    orig_sms = srv._deliver_sms_otp_sync
    orig_email = srv._deliver_email_otp_sync
    srv.OTP_RESEND_COOLDOWN_SECONDS = 0
    srv._deliver_sms_otp_sync = lambda p, c: True
    srv._deliver_email_otp_sync = lambda e, c, name="": True
    try:
        # Both phone and email OTP verification channels work & enforce daily limits
        for _ in range(srv.OTP_DAILY_CAP_DEST):
            ok_otp = asyncio.run(srv.send_citizen_otp(_MockReq({"channel": "phone", "destination": "9888800001"}, ip="10.91.0.1")))
            assert ok_otp["success"] is True
        capped_dest = asyncio.run(srv.send_citizen_otp(_MockReq({"channel": "phone", "destination": "9888800001"}, ip="10.91.0.2")))
        assert capped_dest.status_code == 429

        ok_email = asyncio.run(srv.send_citizen_otp(_MockReq({"channel": "email", "destination": "cit_pt@example.com"}, ip="10.91.0.3")))
        assert ok_email["success"] is True

        # Per-IP daily cap (20)
        for idx in range(srv.OTP_DAILY_CAP_IP):
            ok_ip = asyncio.run(srv.send_citizen_otp(_MockReq({"channel": "phone", "destination": f"977770{1000 + idx}"}, ip="10.91.0.99")))
            assert ok_ip["success"] is True
        capped_ip = asyncio.run(srv.send_citizen_otp(_MockReq({"channel": "phone", "destination": "9777799999"}, ip="10.91.0.99")))
        assert capped_ip.status_code == 429
    finally:
        srv.OTP_RESEND_COOLDOWN_SECONDS = orig_cd
        srv._deliver_sms_otp_sync = orig_sms
        srv._deliver_email_otp_sync = orig_email

    # SOS rate limit: max 3 new SOS per 10 min per citizen
    cit = db.upsert_citizen_profile("Rate Test", "", "rate@ex.com", "STN-BHABHUA", "DEV-PT-RL", "email", "rate@ex.com")
    cit_tok = db.issue_citizen_jwt(cit["citizen_id"], "DEV-PT-RL", srv.SERVER_SECRET)
    ws_sos = _FakeWS(
        query_params={"token": cit_tok, "device_id": "DEV-PT-RL"},
        incoming=[
            json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
            json.dumps({"type": "sos_stop"}),
            json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
            json.dumps({"type": "sos_stop"}),
            json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
            json.dumps({"type": "sos_stop"}),
            json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.04, "lng": 83.61}}),
        ],
    )
    asyncio.run(srv.target_endpoint(ws_sos))
    assert any(m.get("type") == "sos_rate_limited" for m in ws_sos.sent)


class _MockRawReq:
    def __init__(self, body_dict=None, headers=None, ip="10.92.0.1"):
        self._raw = json.dumps(body_dict or {}).encode("utf-8")
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def body(self):
        return self._raw

    async def json(self):
        return json.loads(self._raw.decode("utf-8"))


def test_low_network_sjg1_beacon_encode_ingest_and_police_decode(env_ctx):
    db, _, srv = env_ctx

    cit = db.upsert_citizen_profile("Beacon User", "", "beacon@ex.com", "STN-MOHANIA", "DEV-BCN-1", "email", "beacon@ex.com")
    cit_tok = db.issue_citizen_jwt(cit["citizen_id"], "DEV-BCN-1", srv.SERVER_SECRET)
    bhabhua_jwt = _make_approved_officer(db, srv, "PNO-BCN-BHB", "STN-BHABHUA")
    chand_jwt = _make_approved_officer(db, srv, "PNO-BCN-CHD", "STN-CHAND")

    # Citizen device creates compact unsigned SJG1 packet (for offline queue)
    client_pkt = srv.encode_sajag_beacon({"lat": 25.0417, "lng": 83.6128, "acc": 12, "bat": 78, "ts": int(time.time())}, sign=False)
    assert client_pkt.startswith("SJG1.")
    decoded_local, err = srv.decode_sajag_beacon(client_pkt)
    assert err is None and decoded_local["lat"] == 25.0417 and decoded_local["hmac_valid"] is False

    # Unauthenticated beacon rejected
    unauth = asyncio.run(srv.ingest_low_network_beacon(_MockRawReq({"packet": client_pkt})))
    assert unauth.status_code == 401

    # Connected Bhabhua (nearest) dashboard receives live sos_beacon broadcast over WS
    bhabhua_ws = _FakeWS()
    srv.controller_sockets[bhabhua_ws] = {
        "controller_id": "CTRL-BCN-BHB",
        "station_id": "STN-BHABHUA",
        "station_name": "Bhabhua Police Station",
        "is_district_hq": False,
        "officer_id": "PNO-BCN-BHB",
        "seen_targets": set(),
    }
    try:
        ingest_res = asyncio.run(
            srv.ingest_low_network_beacon(
                _MockRawReq(
                    {"packets": [client_pkt]},
                    headers={"authorization": f"Bearer {cit_tok}", "x-device-id": "DEV-BCN-1"},
                )
            )
        )
        assert isinstance(ingest_res, dict) and ingest_res["success"] is True
        assert ingest_res["routed"] is True
        assert ingest_res["dual_dispatch"]["nearest_station_id"] == "STN-BHABHUA"
        assert ingest_res["dual_dispatch"]["resident_station_id"] == "STN-MOHANIA"
        signed_pkt = ingest_res["packet"]
        assert signed_pkt.count(".") == 2

        beacon_events = [m for m in bhabhua_ws.sent if m.get("type") == "sos_beacon"]
        assert len(beacon_events) == 1
        assert beacon_events[0]["packet"] == signed_pkt
        assert beacon_events[0]["decoded"]["hmac_valid"] is True

        # Continuous subsequent location beacons update the same incident & keep broadcasting without SOS limit
        for step_idx in range(1, 5):
            next_pkt = srv.encode_sajag_beacon(
                {"tid": ingest_res["target_id"], "lat": 25.0417 + step_idx * 0.001, "lng": 83.6128 + step_idx * 0.001, "acc": 10, "ts": int(time.time()) + step_idx},
                sign=False,
            )
            cont_res = asyncio.run(
                srv.ingest_low_network_beacon(
                    _MockRawReq(
                        {"packets": [next_pkt], "target_id": ingest_res["target_id"]},
                        headers={"authorization": f"Bearer {cit_tok}", "x-device-id": "DEV-BCN-1"},
                    )
                )
            )
            assert cont_res["success"] is True
            assert cont_res["incident_id"] == ingest_res["incident_id"]
        assert len([m for m in bhabhua_ws.sent if m.get("type") == "sos_beacon"]) == 5

        # Wrong-station officer cannot decode this citizen's beacon
        deny_dec = asyncio.run(
            srv.decode_beacon_for_police(_MockRawReq({"packet": signed_pkt}, headers={"authorization": f"Bearer {chand_jwt}"}))
        )
        assert deny_dec.status_code == 403

        # Authorized nearest-station officer decodes & verifies HMAC -> gets map ping coords
        ok_dec = asyncio.run(
            srv.decode_beacon_for_police(_MockRawReq({"packet": signed_pkt}, headers={"authorization": f"Bearer {bhabhua_jwt}"}))
        )
        assert isinstance(ok_dec, dict) and ok_dec["success"] is True
        assert ok_dec["hmac_valid"] is True
        assert ok_dec["gps"]["lat"] == 25.0417

        # BLE Community Relay: unauthenticated helper rejected (401)
        unauth_relay = asyncio.run(srv.relay_ble_beacon_endpoint(_MockRawReq({"packets": [client_pkt]})))
        assert unauth_relay.status_code == 401

        # Authenticated passing Sajag helper relays dead-zone victim's BLE beacon without seeing victim PII
        helper_cit = db.upsert_citizen_profile("Passerby Helper", "9876549055", "helper@ex.com", "STN-CHAND", "DEV-HELPER-1", "phone", "9876549055")
        helper_tok = db.issue_citizen_jwt(helper_cit["citizen_id"], "DEV-HELPER-1", srv.SERVER_SECRET)
        victim_ble_pkt = srv.encode_sajag_beacon(
            {"cid": cit["citizen_id"], "lat": 25.0431, "lng": 83.6142, "acc": 18, "bat": 44, "ts": int(time.time()) + 10},
            sign=False,
        )
        relay_res = asyncio.run(
            srv.relay_ble_beacon_endpoint(
                _MockRawReq(
                    {"packets": [victim_ble_pkt]},
                    headers={"authorization": f"Bearer {helper_tok}", "x-device-id": "DEV-HELPER-1"},
                )
            )
        )
        assert isinstance(relay_res, dict) and relay_res["success"] is True
        assert relay_res["relayed_count"] == 1
        assert "citizen" not in relay_res and "citizen_name" not in relay_res
        ble_events = [m for m in bhabhua_ws.sent if m.get("type") == "sos_beacon" and m.get("ble_relayed") is True]
        assert len(ble_events) == 1
        assert ble_events[0]["gps"]["lat"] == 25.0431
    finally:
        srv.controller_sockets.pop(bhabhua_ws, None)
        if isinstance(locals().get("ingest_res"), dict):
            srv.active_targets.pop(ingest_res["target_id"], None)


def test_dashboard_queue_mode_and_multi_victim_controller_delivery(env_ctx):
    db, _stations, srv = env_ctx

    dash_html = open(os.path.join(os.path.dirname(__file__), "..", "dashboard.html"), encoding="utf-8").read()
    # Ensure previous JS syntax/reference regressions never come back
    for bad_tok in ("audioCt x", "oscTo Stop", "lfoTo Stop", "policeOfficerToken", "cons frontImg", "playEmergency Siren", "activeStre ", "video.style.di splay", "setatS", " sion.videoRear"):
        assert bad_tok not in dash_html, f"Corrupted JS token present: {bad_tok}"
    assert "function getPoliceOfficerToken()" in dash_html

    # If JavaScriptCore (macOS) or Node is available, validate the entire inline <script> parses cleanly
    jsc_bin = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
    if os.path.exists(jsc_bin):
        import subprocess
        for html_name in ("dashboard.html", "target_web.html"):
            html_src = open(os.path.join(os.path.dirname(__file__), "..", html_name), encoding="utf-8").read()
            js_body = html_src[html_src.rfind("<script>") + len("<script>"):html_src.rfind("</script>")]
            with tempfile.NamedTemporaryFile(suffix=".js", mode="w", delete=False) as tf:
                tf.write(js_body)
                js_path = tf.name
            try:
                chk = subprocess.run([jsc_bin, "-e", f"new Function(read({json.dumps(js_path)}))"], capture_output=True, text=True)
                assert chk.returncode == 0, f"{html_name} JS parse error: {chk.stdout} {chk.stderr}"
            finally:
                if os.path.exists(js_path):
                    os.remove(js_path)
    # Ensure Waiting Queue + Focused Victim Stage layout & camera controls are present
    for marker in (
        'id="cadSplitWorkspace"',
        'id="incidentQueuePane"',
        'id="focusedIncidentStage"',
        'id="incidentQueueList"',
        'id="activeVictimTabsBar"',
        "function focusIncident(",
        "function createQueueCard(",
        "function updateQueueCardUI(",
        "function activateCameraPane(",
        "function adjustZoomLevel(",
        "CAMERA_ZOOM_LEVELS = [0.75, 0.85, 1.0,",
        "openSectionFullscreen('${targetId}', 'front')",
        "openSectionFullscreen('${targetId}', 'rear')",
        "openSectionFullscreen('${targetId}', 'map')",
        ".target-card:not(.is-focused)",
    ):
        assert marker in dash_html, f"Missing queue/focus/camera marker: {marker}"
    assert "handleSectionClick('${targetId}'" not in dash_html

    # Verify two simultaneous SOS victims are both pushed to an authorized controller socket
    off_jwt = _make_approved_officer(db, srv, "PNO-Q-1", "STN-BHABHUA")

    class _RawRegReq:
        def __init__(self, body, ip):
            self._body = json.dumps(body).encode("utf-8")
            self.headers = {}
            self.client = type("Client", (), {"host": ip})()

        async def body(self):
            return self._body

        async def json(self):
            return json.loads(self._body.decode("utf-8"))

    async def _reg_cit(name, dev_id, ip):
        return await srv.register_citizen_without_otp(
            _RawRegReq({"name": name, "home_police_station": "STN-BHABHUA", "device_id": dev_id}, ip)
        )

    c1 = asyncio.run(_reg_cit("Victim Queue One", "DEV-VQ-1", "10.95.0.1"))
    c2 = asyncio.run(_reg_cit("Victim Queue Two", "DEV-VQ-2", "10.95.0.2"))
    assert c1["success"] and c2["success"]

    srv.active_targets["SOS-Q1"] = {
        "ws": None,
        "native_ws": None,
        "meta": {
            "targetId": "SOS-Q1",
            "sos_active": True,
            "is_drill": False,
            "gps": {"lat": 25.0417, "lng": 83.6128, "accuracy": 10},
            "citizen_profile": {"citizen_id": c1["citizen"]["citizen_id"], "name": "Victim Queue One", "home_police_station": "Bhabhua Police Station (भभुआ थाना)"},
            "dual_dispatch": {"nearest_station_id": "STN-BHABHUA", "nearest_station_name": "Bhabhua Police Station", "nearest_station_short": "Bhabhua", "nearest_distance_km": 0.4, "resident_station_id": "STN-BHABHUA", "resident_station_name": "Bhabhua Police Station", "resident_station_short": "Bhabhua", "geofence_status": "inside_kaimur"},
        },
    }
    srv.active_targets["SOS-Q2"] = {
        "ws": None,
        "native_ws": None,
        "meta": {
            "targetId": "SOS-Q2",
            "sos_active": True,
            "is_drill": False,
            "gps": {"lat": 25.0460, "lng": 83.6180, "accuracy": 12},
            "citizen_profile": {"citizen_id": c2["citizen"]["citizen_id"], "name": "Victim Queue Two", "home_police_station": "Bhabhua Police Station (भभुआ थाना)"},
            "dual_dispatch": {"nearest_station_id": "STN-BHABHUA", "nearest_station_name": "Bhabhua Police Station", "nearest_station_short": "Bhabhua", "nearest_distance_km": 0.8, "resident_station_id": "STN-BHABHUA", "resident_station_name": "Bhabhua Police Station", "resident_station_short": "Bhabhua", "geofence_status": "inside_kaimur"},
        },
    }
    try:
        ctrl_ws = _FakeWS(query_params={"token": off_jwt}, incoming=[], ip="10.95.0.10")
        asyncio.run(srv.controller_endpoint(ctrl_ws))
        assert ctrl_ws.accepted is True
        active_msgs = [m for m in ctrl_ws.sent if m.get("type") == "active_targets"]
        assert len(active_msgs) == 1
        assert set(active_msgs[0]["targets"]) >= {"SOS-Q1", "SOS-Q2"}
    finally:
        srv.active_targets.pop("SOS-Q1", None)
        srv.active_targets.pop("SOS-Q2", None)


def test_open_pilot_officer_registration_without_code_and_admin_portal(env_ctx):
    _db, _stations, srv = env_ctx
    dash_html = open(os.path.join(os.path.dirname(__file__), "..", "dashboard.html"), encoding="utf-8").read()
    assert "gateEnrollmentCode" not in dash_html

    # Register officer without any one-time enrollment code
    reg = asyncio.run(
        srv.police_official_register(
            _MockReq({
                "officer_name": "Insp. Open Pilot",
                "officer_id": "PNO-OPEN-1",
                "station_id": "STN-MOHANIA",
                "password": "StrongPilotPassword!1",
            }, ip="10.96.0.1")
        )
    )
    assert reg.status_code == 201

    # Pending officer cannot log in until approved
    pending_login = asyncio.run(
        srv.police_official_auth(_MockReq({"officer_id": "PNO-OPEN-1", "password": "StrongPilotPassword!1"}, ip="10.96.0.2"))
    )
    assert pending_login.status_code == 403

    # Admin API requires configured ADMIN_KEY (>= 16 chars)
    prev_adm = os.environ.pop("ADMIN_KEY", None)
    try:
        unconf = asyncio.run(srv.admin_list_officers(_MockReq(headers={"x-admin-key": "anything"}, ip="10.96.0.3")))
        assert unconf.status_code == 503

        os.environ["ADMIN_KEY"] = "pilot-nodal-admin-key-at-least-16"
        bad = asyncio.run(srv.admin_list_officers(_MockReq(headers={"x-admin-key": "wrong-key"}, ip="10.96.0.4")))
        assert bad.status_code == 401

        listed = asyncio.run(srv.admin_list_officers(_MockReq(headers={"x-admin-key": "pilot-nodal-admin-key-at-least-16"}, ip="10.96.0.5")))
        assert listed["success"] is True
        assert any(o["officer_id"] == "PNO-OPEN-1" and o["status"] == "pending" for o in listed["officers"])

        approved = asyncio.run(srv.admin_approve_officer("PNO-OPEN-1", _MockReq(headers={"x-admin-key": "pilot-nodal-admin-key-at-least-16"}, ip="10.96.0.5")))
        assert approved["success"] is True
    finally:
        if prev_adm is not None:
            os.environ["ADMIN_KEY"] = prev_adm
        else:
            os.environ.pop("ADMIN_KEY", None)

    login_ok = asyncio.run(
        srv.police_official_auth(_MockReq({"officer_id": "PNO-OPEN-1", "password": "StrongPilotPassword!1"}, ip="10.96.0.6"))
    )
    assert login_ok["success"] is True
    assert login_ok["station"]["id"] == "STN-MOHANIA"


def test_valid_officer_not_blocked_by_other_failures_on_same_ip_and_click_fx(env_ctx):
    db, _stations, srv = env_ctx
    _make_approved_officer(db, srv, "PNO-VALID-SAMEIP", "STN-BHABHUA")

    # 5 wrong attempts on a non-existent/different ID from the same shared IP should lock THAT ID, not block a valid officer
    shared_ip = "10.97.0.50"
    for _ in range(5):
        bad = asyncio.run(srv.police_official_auth(_MockReq({"officer_id": "PNO-TYPO", "password": "wrong"}, ip=shared_ip)))
        assert bad.status_code == 401
    locked_typo = asyncio.run(srv.police_official_auth(_MockReq({"officer_id": "PNO-TYPO", "password": "wrong"}, ip=shared_ip)))
    assert locked_typo.status_code == 429

    valid_res = asyncio.run(srv.police_official_auth(_MockReq({"officer_id": "PNO-VALID-SAMEIP", "password": "StrongPass#2026"}, ip=shared_ip)))
    assert isinstance(valid_res, dict) and valid_res["success"] is True

    # Tactile click feedback present in both dashboard and citizen app
    for html_name in ("dashboard.html", "target_web.html"):
        html_src = open(os.path.join(os.path.dirname(__file__), "..", html_name), encoding="utf-8").read()
        assert "sajag-btn-ripple" in html_src
        assert "sajagRippleAnim" in html_src


def test_dashboard_autofetch_incidents_and_persists_after_citizen_ws_drop(env_ctx):
    db, _stations, srv = env_ctx
    dash_html = open(os.path.join(os.path.dirname(__file__), "..", "dashboard.html"), encoding="utf-8").read()
    assert " ideoFront." not in dash_html
    assert "function fetchActiveVictims()" in dash_html
    assert "function startVictimAutoSync()" in dash_html

    police_jwt = _make_approved_officer(db, srv, "PNO-AUTO-1", "STN-BHABHUA")
    cit = db.upsert_citizen_profile("Sita Kumari", "", "", "STN-BHABHUA", "DEV-AUTO-1", "device", "device:DEV-AUTO-1")
    cit_jwt = db.issue_citizen_jwt(cit["citizen_id"], "DEV-AUTO-1", srv.SERVER_SECRET)

    ws_cit = _FakeWS(
        query_params={"token": cit_jwt, "device_id": "DEV-AUTO-1"},
        incoming=[json.dumps({"type": "sos_trigger", "is_sos": True, "gps": {"lat": 25.0417, "lng": 83.6128, "accuracy": 10}})],
        ip="10.98.0.5",
    )
    asyncio.run(srv.target_endpoint(ws_cit))

    # Even after citizen WS disconnects without sos_stop, HTTP auto-fetch still returns active victim for dashboard
    resp = asyncio.run(
        srv.list_police_incidents(_MockReq(headers={"authorization": f"Bearer {police_jwt}"}), include_closed=False, limit=100)
    )
    assert resp["success"] is True
    matched = [item for item in resp["active_targets_data"] if item.get("citizen_profile", {}).get("citizen_id") == cit["citizen_id"]]
    assert len(matched) >= 1
    tid = matched[0]["targetId"]
    inc_id = matched[0]["incident_id"]
    assert matched[0]["connection_lost"] is True

    # Officer closes incident -> cleared from auto-fetch active_targets_data
    cls = asyncio.run(
        srv.close_police_incident_endpoint(inc_id, _MockReq({"reason": "Assisted victim safely"}, headers={"authorization": f"Bearer {police_jwt}"}))
    )
    assert cls["success"] is True
    resp2 = asyncio.run(
        srv.list_police_incidents(_MockReq(headers={"authorization": f"Bearer {police_jwt}"}), include_closed=False, limit=100)
    )
    assert not any(item.get("targetId") == tid for item in resp2["active_targets_data"])

    tw_html = open(os.path.join(os.path.dirname(__file__), "..", "target_web.html"), encoding="utf-8").read()
    assert "async function ensureValidCitizenSession()" in tw_html
    assert tw_html.index('type: "sos_trigger"') < tw_html.index("await ensureLiveMediaStreamAndReplace()", tw_html.index("async function triggerEmergencySos("))


def test_continuous_local_proof_recording_and_victim_camera_preview():
    root = os.path.join(os.path.dirname(__file__), "..")
    tw_html = open(os.path.join(root, "target_web.html"), encoding="utf-8").read()
    tw_asset = open(os.path.join(root, "android", "app", "src", "main", "assets", "target_web.html"), encoding="utf-8").read()
    dash_html = open(os.path.join(root, "dashboard.html"), encoding="utf-8").read()
    prog_cs = open(os.path.join(root, "desktop", "Program.cs"), encoding="utf-8").read()
    main_java = open(os.path.join(root, "android", "app", "src", "main", "java", "com", "sos112", "system", "MainActivity.java"), encoding="utf-8").read()

    # Citizen asset stays in sync with target_web.html
    assert tw_html == tw_asset

    # 'Run Pilot Drill' button removed from victim UI, while camera preview + switch lens added
    assert 'id="btnPilotDrill"' not in tw_html
    assert "Run Pilot Drill" not in tw_html
    for marker in (
        'id="btnToggleCamPreviewArmed"',
        'id="btnToggleCamPreviewEmergency"',
        'id="btnCitizenSwitchCam"',
        'id="citizenSelfPreviewVideo"',
        "function toggleCitizenCameraPreview(",
        "function switchCitizenPreviewCamera()",
        "sajag_citizen_proof_db",
        "function startCitizenLocalRecording(",
        "function rotateCitizenRecordingBeforeTrackChange()",
        "function finalizeCitizenLocalRecording(",
        "appendLocalProofChunk",
    ):
        assert marker in tw_html, f"Missing victim proof/camera marker: {marker}"

    # Verify non-corrupting segment rotation executes BEFORE stopping tracks on switchActiveCamera
    sw_pos = tw_html.index("async function switchActiveCamera(")
    rot_pos = tw_html.index("await rotateCitizenRecordingBeforeTrackChange();", sw_pos)
    stop_pos = tw_html.index("localStream.getVideoTracks().forEach(", sw_pos)
    assert rot_pos < stop_pos

    # Dashboard records continuous Video+Audio into IndexedDB + Desktop bridge regardless of speaker mute state
    for marker in (
        "sajag_police_proof_db",
        "scheduleTargetLocalRecording(targetId)",
        "function startTargetLocalRecording(",
        "function finalizeTargetRecording(",
        "function saveTargetProofNow(",
        "function openPoliceProofModal()",
        "/__local/recording?file=",
        'id="policeProofModal"',
    ):
        assert marker in dash_html, f"Missing police proof marker: {marker}"

    # Native bridges for uncorrupted direct-to-disk chunk writing on Windows .exe & Android APK
    assert 'path == "/__local/recording"' in prog_cs
    assert "SajagRecordings" in prog_cs
    assert "appendLocalProofChunk" in main_java
    assert "SajagProof" in main_java

    # Prevent 0 KB muted-track recordings and prefer QuickTime/Windows-compatible MP4 first
    assert "getUnmutedLiveTracks" in dash_html
    assert "policeIdbDeleteSegment" in dash_html
    assert "idbDeleteCitizenSegment" in tw_html
    assert dash_html.index("'video/mp4;codecs=avc1.42E01E,mp4a.40.2'") < dash_html.index("'video/webm;codecs=vp8,opus'")
    assert tw_html.index("'video/mp4;codecs=avc1.42E01E,mp4a.40.2'") < tw_html.index("'video/webm;codecs=vp8,opus'")

    # Prevent WebRTC request_offer reset loop, typo crash, and enable WS snapshot fallback + camera fallbacks
    assert "isPcHealthyOrInFlight" in dash_html
    assert "playNativePcmAudio(msg.targetId" in dash_html
    assert "playNativePcmAudi(" not in dash_html
    assert "acquireCitizenCameraStream" in tw_html
    assert "startSnapshotRelayFallback" in tw_html



