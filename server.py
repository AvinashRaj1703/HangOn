import os
import re
import uuid
import json
import math
import hmac
import hashlib
import secrets
import smtplib
import asyncio
import time
import urllib.request
import urllib.parse
from email.message import EmailMessage
from typing import Optional, Tuple
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Response, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
import uvicorn

import sajag_db
from stations import DISTRICT_STATIONS, resolve_station

app = FastAPI(title="District Police Pilot - Emergency Response & Dual-Station CAD System")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SERVER_SECRET = sajag_db.get_server_secret(require_strong=True)
sajag_db.init_db()

LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
REVOCATION_CHECK_INTERVAL_SECONDS = 15


def get_client_ip(conn) -> str:
    try:
        fwd = conn.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
        if conn.client and conn.client.host:
            return conn.client.host
    except Exception:
        pass
    return "unknown"

# Kaimur District Official Geographic Pilot Boundaries (Bihar)
# Lat: 24.55° N to 25.38° N | Lng: 83.25° E to 83.92° E
KAIMUR_DISTRICT_BOUNDS = {
    "min_lat": 24.55,
    "max_lat": 25.38,
    "min_lng": 83.25,
    "max_lng": 83.92,
    "district_name": "Kaimur (Bhabhua)",
    "state": "Bihar"
}

def is_within_kaimur_district(lat: float, lng: float) -> bool:
    """Validates whether victim GPS coordinates fall within Kaimur District pilot launch territory."""
    if lat is None or lng is None:
        return True # Default to True while GPS is acquiring lock
    return (KAIMUR_DISTRICT_BOUNDS["min_lat"] <= lat <= KAIMUR_DISTRICT_BOUNDS["max_lat"] and
            KAIMUR_DISTRICT_BOUNDS["min_lng"] <= lng <= KAIMUR_DISTRICT_BOUNDS["max_lng"])

def verify_police_token(token: str) -> Optional[dict]:
    """Strictly validates signed police JWT (8h) and ensures officer is approved in DB."""
    auth_data = sajag_db.verify_police_jwt(token, SERVER_SECRET)
    if not auth_data:
        return None
    resolved = resolve_station(auth_data["station_id"])
    if not resolved:
        return None
    return auth_data

def is_controller_authorized_for_target(ctrl_info: dict, meta: dict) -> bool:
    """Strictly allows ONLY the victim's Nearest Thana and Resident Thana to access data/video."""
    if not ctrl_info or not meta:
        return False
    dual = meta.get("dual_dispatch")
    if not dual:
        return False
    ctrl_stn_id = ctrl_info.get("station_id")
    allowed = {dual.get("nearest_station_id"), dual.get("resident_station_id")}
    allowed.discard(None)
    return ctrl_stn_id in allowed

# Active targets: {target_id: {"ws": websocket, "native_ws": websocket|None, "meta": dict}}
active_targets: dict[str, dict] = {}
# Active controllers: {websocket: {"controller_id": str, "officer_id": str, "station_id": str, "station_name": str, "seen_targets": set}}
controller_sockets: dict[WebSocket, dict] = {}

# No-Store Cache Control prevents browsers from showing stale cached 112/old versions
NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0"
}

# PWA Static Routes
@app.api_route("/manifest.json", methods=["GET", "HEAD"])
async def get_manifest():
    manifest_path = os.path.join(BASE_DIR, "manifest.json")
    if os.path.exists(manifest_path):
        return FileResponse(manifest_path, media_type="application/manifest+json", headers=NO_CACHE_HEADERS)
    return JSONResponse(content={"error": "Manifest not found"}, status_code=404)

@app.api_route("/sw.js", methods=["GET", "HEAD"])
async def get_service_worker():
    sw_path = os.path.join(BASE_DIR, "sw.js")
    if os.path.exists(sw_path):
        headers = {"Service-Worker-Allowed": "/", **NO_CACHE_HEADERS}
        return FileResponse(sw_path, media_type="application/javascript", headers=headers)
    return Response(content="// sw not found", media_type="application/javascript", headers=NO_CACHE_HEADERS)

# Web Views

@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/app", methods=["GET", "HEAD"])
@app.api_route("/citizen", methods=["GET", "HEAD"])
@app.api_route("/sos", methods=["GET", "HEAD"])
@app.api_route("/target", methods=["GET", "HEAD"])
@app.api_route("/target_web.html", methods=["GET", "HEAD"])
async def get_citizen_app():
    return FileResponse(os.path.join(BASE_DIR, "target_web.html"), headers=NO_CACHE_HEADERS)

@app.api_route("/police", methods=["GET", "HEAD"])
@app.api_route("/dashboard", methods=["GET", "HEAD"])
@app.api_route("/dashboard.html", methods=["GET", "HEAD"])
@app.api_route("/dispatch", methods=["GET", "HEAD"])
async def get_police_dashboard():
    return FileResponse(os.path.join(BASE_DIR, "dashboard.html"), headers=NO_CACHE_HEADERS)

@app.api_route("/download-apk", methods=["GET", "HEAD"])
@app.api_route("/Kaimur_Police_SOS.apk", methods=["GET", "HEAD"])
@app.api_route("/app.apk", methods=["GET", "HEAD"])
async def download_apk():
    for candidate in ("Kaimur_Police_SOS.apk", "112_SOS_System.apk"):
        apk_path = os.path.join(BASE_DIR, candidate)
        if os.path.exists(apk_path):
            return FileResponse(
                apk_path,
                media_type="application/vnd.android.package-archive",
                filename="Kaimur_Police_SOS.apk"
            )
    return JSONResponse(content={"error": "APK not found"}, status_code=404)

# District Pilot API Endpoints
@app.get("/api/police/stations")
async def get_police_stations():
    return DISTRICT_STATIONS

@app.post("/api/police/register")
async def police_official_register(request: Request):
    ip = get_client_ip(request)
    try:
        allowed, retry_after = sajag_db.check_and_record_rate_limit(
            f"police_reg_ip:{ip}", max_attempts=10, window_seconds=LOGIN_WINDOW_SECONDS, record_hit=True
        )
        if not allowed:
            sajag_db.log_audit("POLICE_REGISTER_RATELIMIT", ip=ip)
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={"success": False, "error": f"Too many registration attempts. Try again in {retry_after}s."}
            )

        data = await request.json()
        officer_name = (data.get("officer_name") or "").strip()
        officer_id = (data.get("officer_id") or "").strip().upper()
        station_id = (data.get("station_id") or "").strip()
        enrollment_code = (data.get("enrollment_code") or "").strip()
        password = data.get("password") or ""

        station = resolve_station(station_id)
        if not station:
            return JSONResponse(status_code=400, content={"success": False, "error": "Please select one of the 16 authorized Kaimur Police Stations."})

        ok, msg = sajag_db.register_officer_with_code(
            officer_id=officer_id,
            name=officer_name,
            station_id=station["id"],
            enrollment_code=enrollment_code,
            password=password,
        )
        if not ok:
            sajag_db.log_audit("POLICE_REGISTER_FAILED", actor=officer_id, ip=ip, detail=msg)
            return JSONResponse(status_code=400, content={"success": False, "error": msg})

        return JSONResponse(
            status_code=201,
            content={"success": True, "status": "pending", "officer_id": officer_id, "station_id": station["id"], "message": msg}
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.post("/api/police/auth")
async def police_official_auth(request: Request):
    ip = get_client_ip(request)
    try:
        data = await request.json()
        officer_id = (data.get("officer_id") or "").strip().upper()
        password = data.get("password") or ""
        totp_code = (data.get("totp_code") or "").strip()

        if not officer_id or len(officer_id) < 3:
            return JSONResponse(status_code=400, content={"success": False, "error": "Invalid Officer PNO / Badge ID"})

        ip_bucket = f"police_login_ip:{ip}"
        id_bucket = f"police_login_id:{officer_id}"
        if (sajag_db.count_rate_limit_hits(ip_bucket, LOGIN_WINDOW_SECONDS) >= LOGIN_MAX_FAILURES or
                sajag_db.count_rate_limit_hits(id_bucket, LOGIN_WINDOW_SECONDS) >= LOGIN_MAX_FAILURES):
            sajag_db.log_audit("POLICE_LOGIN_RATELIMIT", actor=officer_id, ip=ip, detail="rate limit exceeded")
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(LOGIN_WINDOW_SECONDS)},
                content={"success": False, "error": "Too many failed login attempts. Try again in 15 minutes."}
            )

        officer = sajag_db.get_officer(officer_id)
        if not officer or not password or not sajag_db.verify_password(officer["password_hash"], password):
            sajag_db.check_and_record_rate_limit(ip_bucket, LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS, record_hit=True)
            sajag_db.check_and_record_rate_limit(id_bucket, LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS, record_hit=True)
            sajag_db.log_audit("POLICE_LOGIN_FAILED", actor=officer_id, ip=ip, detail="invalid credentials")
            return JSONResponse(status_code=401, content={"success": False, "error": "Invalid Officer ID or password."})

        if officer["status"] == "pending":
            sajag_db.log_audit("POLICE_LOGIN_BLOCKED", actor=officer_id, ip=ip, detail="status=pending")
            return JSONResponse(status_code=403, content={"success": False, "error": "Account is pending approval by your station in-charge / nodal officer."})
        if officer["status"] != "approved":
            sajag_db.log_audit("POLICE_LOGIN_BLOCKED", actor=officer_id, ip=ip, detail=f"status={officer['status']}")
            return JSONResponse(status_code=403, content={"success": False, "error": "Officer access has been revoked."})

        if officer.get("totp_secret"):
            if not totp_code:
                return JSONResponse(
                    status_code=401,
                    content={"success": False, "totp_required": True, "error": "6-digit TOTP authenticator code is required."}
                )
            if not sajag_db.verify_totp_code(officer["totp_secret"], totp_code):
                sajag_db.check_and_record_rate_limit(ip_bucket, LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS, record_hit=True)
                sajag_db.check_and_record_rate_limit(id_bucket, LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS, record_hit=True)
                sajag_db.log_audit("POLICE_LOGIN_FAILED", actor=officer_id, ip=ip, detail="invalid totp")
                return JSONResponse(status_code=401, content={"success": False, "totp_required": True, "error": "Invalid TOTP authenticator code."})

        # Bind station strictly from DB (never from client)
        station = resolve_station(officer["station_id"])
        if not station:
            return JSONResponse(status_code=403, content={"success": False, "error": "Officer station assignment is invalid."})

        token = sajag_db.issue_police_jwt(officer["officer_id"], station["id"], SERVER_SECRET, ttl_seconds=8 * 3600)
        sajag_db.clear_rate_limit(id_bucket)
        sajag_db.log_audit("POLICE_LOGIN_SUCCESS", actor=officer["officer_id"], ip=ip, detail=f"station={station['id']}")

        officer_info = {
            "officer_name": officer["name"],
            "officer_id": officer["officer_id"],
            "station_id": station["id"],
            "station_name": station["name"],
            "station_short": station["short_name"],
            "jurisdiction": station["jurisdiction"],
            "phone": station["phone"],
            "mobile": station["mobile"],
            "incharge": station.get("incharge", "")
        }
        return {
            "success": True,
            "token": token,
            "officer": officer_info,
            "officer_name": officer["name"],
            "officer_id": officer["officer_id"],
            "station": station
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.post("/api/police/verify-token")
async def police_verify_token(request: Request):
    try:
        data = await request.json()
        token = data.get("token")
        auth_data = verify_police_token(token)
        if not auth_data:
            return JSONResponse(status_code=401, content={"success": False, "error": "Invalid, expired, or revoked police token"})

        station = resolve_station(auth_data["station_id"])
        if not station:
            return JSONResponse(status_code=401, content={"success": False, "error": "Invalid station assignment"})
        return {
            "success": True,
            "officer_id": auth_data["officer_id"],
            "officer_name": auth_data.get("officer_name"),
            "station": station
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

# Citizen OTP Verification Store: {(channel, normalized_dest): dict}
pending_citizen_otps: dict[Tuple[str, str], dict] = {}
OTP_EXPIRY_SECONDS = 300
OTP_RESEND_COOLDOWN_SECONDS = 15
OTP_MAX_ATTEMPTS = 5


def normalize_otp_destination(channel: str, raw_dest: str) -> Tuple[Optional[str], Optional[str]]:
    val = (raw_dest or "").strip()
    if channel == "email":
        val_lower = val.lower()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", val_lower):
            return None, "Please enter a valid Email ID."
        return val_lower, None
    if channel == "phone":
        digits = re.sub(r"\D", "", val)
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if len(digits) < 10 or len(digits) > 15:
            return None, "Please enter a valid 10-digit mobile number."
        return digits, None
    return None, "Invalid OTP channel. Choose 'email' or 'phone'."


def mask_otp_destination(channel: str, dest: str) -> str:
    if channel == "email":
        local, _, domain = dest.partition("@")
        prefix = local[:2] if len(local) > 2 else local[:1]
        return f"{prefix}***@{domain}"
    return f"******{dest[-4:]}" if len(dest) >= 4 else dest


def hash_otp_code(channel: str, dest: str, otp_code: str) -> str:
    payload = f"{channel}:{dest}:{otp_code}".encode("utf-8")
    return hmac.new(SERVER_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _deliver_email_otp_sync(to_email: str, otp_code: str, citizen_name: str = "") -> bool:
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    if not (smtp_host and smtp_user and smtp_pass):
        return False
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_from = os.environ.get("SMTP_FROM", smtp_user).strip()

    msg = EmailMessage()
    msg["Subject"] = f"Sajag Verification Code: {otp_code}"
    msg["From"] = smtp_from
    msg["To"] = to_email
    greeting = f"Hello {citizen_name},\n\n" if citizen_name else "Hello,\n\n"
    msg.set_content(
        f"{greeting}Your Sajag Emergency SOS verification OTP is: {otp_code}\n"
        f"This code expires in 5 minutes. Do not share it with anyone.\n"
    )
    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
    return True


def _deliver_sms_otp_sync(to_phone: str, otp_code: str) -> bool:
    fast2sms_key = os.environ.get("FAST2SMS_API_KEY", "").strip()
    if fast2sms_key:
        payload = json.dumps({
            "route": "q",
            "message": f"Your Sajag Emergency SOS verification OTP is {otp_code}. Valid for 5 minutes.",
            "numbers": to_phone[-10:]
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://www.fast2sms.com/dev/bulkV2",
            data=payload,
            headers={"authorization": fast2sms_key, "Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300

    tw_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    tw_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    tw_from = os.environ.get("TWILIO_FROM", "").strip()
    if tw_sid and tw_token and tw_from:
        e164_phone = f"+91{to_phone}" if len(to_phone) == 10 else f"+{to_phone}"
        form = urllib.parse.urlencode({
            "To": e164_phone,
            "From": tw_from,
            "Body": f"Your Sajag Emergency SOS verification OTP is {otp_code}. Valid for 5 minutes."
        }).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{tw_sid}/Messages.json",
            data=form,
            method="POST"
        )
        creds = f"{tw_sid}:{tw_token}".encode("utf-8")
        import base64
        req.add_header("Authorization", "Basic " + base64.b64encode(creds).decode("ascii"))
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300

    return False


@app.post("/api/citizen/send-otp")
async def send_citizen_otp(request: Request):
    try:
        data = await request.json()
        channel = (data.get("channel") or "").strip().lower()
        raw_dest = data.get("destination") or ""
        citizen_name = (data.get("name") or "").strip()

        normalized_dest, err = normalize_otp_destination(channel, raw_dest)
        if err:
            return JSONResponse(status_code=400, content={"success": False, "error": err})

        key = (channel, normalized_dest)
        now = time.time()
        existing = pending_citizen_otps.get(key)
        if existing and now - existing["sent_at"] < OTP_RESEND_COOLDOWN_SECONDS:
            wait_sec = int(OTP_RESEND_COOLDOWN_SECONDS - (now - existing["sent_at"])) + 1
            return JSONResponse(
                status_code=429,
                content={"success": False, "error": f"Please wait {wait_sec}s before requesting another OTP."}
            )

        otp_code = f"{secrets.randbelow(900000) + 100000}"
        pending_citizen_otps[key] = {
            "otp_hash": hash_otp_code(channel, normalized_dest, otp_code),
            "expires_at": now + OTP_EXPIRY_SECONDS,
            "sent_at": now,
            "attempts": 0
        }

        delivered = False
        delivery_mode = "server_log"
        try:
            if channel == "email":
                delivered = await asyncio.to_thread(_deliver_email_otp_sync, normalized_dest, otp_code, citizen_name)
                if delivered:
                    delivery_mode = "smtp"
            else:
                delivered = await asyncio.to_thread(_deliver_sms_otp_sync, normalized_dest, otp_code)
                if delivered:
                    delivery_mode = "sms"
        except Exception as deliver_err:
            print(f"[!] External OTP delivery failed ({channel}): {deliver_err}")
            delivered = False

        if not delivered:
            print(f"[OTP SERVICE] Channel={channel} | Destination={normalized_dest} | OTP={otp_code}")

        return {
            "success": True,
            "channel": channel,
            "destination": normalized_dest,
            "masked_destination": mask_otp_destination(channel, normalized_dest),
            "expires_in": OTP_EXPIRY_SECONDS,
            "delivery_mode": delivery_mode
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.post("/api/citizen/verify-otp")
async def verify_citizen_otp(request: Request):
    try:
        data = await request.json()
        channel = (data.get("channel") or "").strip().lower()
        raw_dest = data.get("destination") or ""
        otp_input = re.sub(r"\s+", "", str(data.get("otp") or ""))

        normalized_dest, err = normalize_otp_destination(channel, raw_dest)
        if err:
            return JSONResponse(status_code=400, content={"success": False, "error": err})

        if not re.match(r"^\d{6}$", otp_input):
            return JSONResponse(status_code=400, content={"success": False, "error": "Please enter the 6-digit OTP code."})

        key = (channel, normalized_dest)
        record = pending_citizen_otps.get(key)
        if not record:
            return JSONResponse(status_code=400, content={"success": False, "error": "No active OTP found. Please request a new OTP."})

        now = time.time()
        if now > record["expires_at"]:
            pending_citizen_otps.pop(key, None)
            return JSONResponse(status_code=400, content={"success": False, "error": "OTP expired. Please request a new code."})

        if record["attempts"] >= OTP_MAX_ATTEMPTS:
            pending_citizen_otps.pop(key, None)
            return JSONResponse(status_code=429, content={"success": False, "error": "Too many failed attempts. Please request a new OTP."})

        record["attempts"] += 1
        candidate_hash = hash_otp_code(channel, normalized_dest, otp_input)
        if not hmac.compare_digest(candidate_hash, record["otp_hash"]):
            remaining = OTP_MAX_ATTEMPTS - record["attempts"]
            return JSONResponse(
                status_code=401,
                content={"success": False, "error": f"Incorrect OTP. {remaining} attempt(s) remaining."}
            )

        pending_citizen_otps.pop(key, None)
        ts = int(now)
        token_payload = f"CITIZEN:{channel}:{normalized_dest}:{ts}"
        sig = hmac.new(SERVER_SECRET.encode("utf-8"), token_payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return {
            "success": True,
            "channel": channel,
            "destination": normalized_dest,
            "verified_token": f"{token_payload}:{sig}"
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.post("/api/citizen/nearest-station")
async def calculate_nearest_station(request: Request):
    try:
        data = await request.json()
        lat = data.get("lat")
        lng = data.get("lng")
        nearest_stn, dist_km = find_nearest_police_station(lat, lng)
        in_pilot_area = is_within_kaimur_district(lat, lng)
        return {
            "nearest_station": nearest_stn,
            "distance_km": dist_km,
            "in_pilot_area": in_pilot_area,
            "district": "Kaimur (Bhabhua), Bihar",
            "out_of_area_msg": None if in_pilot_area else "You are out of the pilot coverage area (Kaimur District). Direct Dual-Thana live dispatch operates within Kaimur only."
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.get("/api/health")
async def health_check():
    return {
        "status": "healthy",
        "service": "District Police Pilot - Dual-Station Emergency Response System",
        "active_targets": len(active_targets),
        "active_police_controllers": len(controller_sockets),
        "district_stations_count": len(DISTRICT_STATIONS)
    }

# WebSockets
@app.websocket("/ws/target")
@app.websocket("/ws/target/{explicit_target_id}")
async def target_endpoint(websocket: WebSocket, explicit_target_id: str = None):
    await websocket.accept()
    target_id = explicit_target_id if explicit_target_id else f"SOS-{uuid.uuid4().hex[:6].upper()}"
    is_native_aux = False

    if explicit_target_id and explicit_target_id in active_targets:
        is_native_aux = True
        active_targets[target_id]["native_ws"] = websocket
        print(f"[+] Native Background Channel attached for {target_id}")
    else:
        active_targets[target_id] = {
            "ws": websocket,
            "native_ws": None,
            "meta": {
                "targetId": target_id,
                "sos_active": False,
                "gps": None,
                "battery": None,
                "camera": "user",
                "citizen_profile": None,
                "dual_dispatch": None
            }
        }
        print(f"[+] Citizen Emergency Terminal connected: {target_id}")

    # Send assigned target ID back to citizen
    await websocket.send_text(json.dumps({"type": "target_init", "targetId": target_id}))
    await websocket.send_text(json.dumps({"type": "init", "targetId": target_id}))

    try:
        while True:
            raw_data = await websocket.receive_text()
            officer_check = sajag_db.get_officer(auth_data["officer_id"])
            if not officer_check or officer_check.get("status") != "approved" or time.time() > float(auth_data.get("exp") or 0):
                await websocket.close(code=4003, reason="Forbidden: Officer access revoked or expired")
                break
            try:
                msg = json.loads(raw_data)
            except Exception:
                continue

            # Heartbeat ping
            if msg.get("type") == "ping":
                try:
                    await websocket.send_text(json.dumps({"type": "pong"}))
                except Exception:
                    break
                continue

            msg_type = msg.get("type")
            if target_id in active_targets:
                meta = active_targets[target_id]["meta"]

                # Ingest citizen profile (Name, Phone, Resident Thana) & GPS from any telemetry frame
                if "citizen_profile" in msg and msg["citizen_profile"]:
                    meta["citizen_profile"] = msg["citizen_profile"]
                if "gps" in msg and msg["gps"]:
                    meta["gps"] = msg["gps"]

                if msg_type in ("sos_alert", "sos_activated", "sos_trigger", "emergency"):
                    meta["sos_active"] = True
                    msg["type"] = "sos_alert"
                    msg["sos_active"] = True
                    if "crash_telemetry" in msg:
                        meta["crash_telemetry"] = msg["crash_telemetry"]
                elif msg_type in ("sos_cancelled", "sos_stop", "stop_sos"):
                    meta["sos_active"] = False
                    msg["type"] = "sos_cancelled"
                    msg["sos_active"] = False
                else:
                    if msg.get("is_sos") is True:
                        meta["sos_active"] = True
                        msg["sos_active"] = True
                    if msg_type == "gps_update" and "crash_telemetry" in msg:
                        meta["crash_telemetry"] = msg["crash_telemetry"]
                    elif msg_type == "battery_update" and "battery" in msg:
                        meta["battery"] = msg["battery"]
                    elif msg_type == "camera_info" and "camera" in msg:
                        meta["camera"] = msg["camera"]

                # Resolve Resident Thana strictly from the 16 Kaimur Thanas
                resident_ref = None
                if meta.get("citizen_profile") and meta["citizen_profile"].get("home_police_station"):
                    resident_ref = meta["citizen_profile"]["home_police_station"]
                elif msg.get("home_police_station"):
                    resident_ref = msg["home_police_station"]
                resident_stn = resolve_station(resident_ref)

                # Compute Dynamic Dual-Station Police Routing (Nearest Thana + Resident Thana ONLY - no Central SP Cell)
                lat = meta.get("gps", {}).get("lat") if meta.get("gps") else None
                lng = meta.get("gps", {}).get("lng") if meta.get("gps") else None

                dual_routing = None
                if resident_stn or (lat is not None and lng is not None) or meta.get("sos_active"):
                    if not resident_stn:
                        resident_stn = DISTRICT_STATIONS[0]
                    nearest_stn, dist_km = find_nearest_police_station(lat, lng, fallback_stn=resident_stn)
                    in_pilot_area = is_within_kaimur_district(lat, lng)

                    notified_list = [nearest_stn["name"]]
                    if resident_stn["id"] != nearest_stn["id"]:
                        notified_list.append(resident_stn["name"])

                    dual_routing = {
                        "nearest_station_id": nearest_stn["id"],
                        "nearest_station_name": nearest_stn["name"],
                        "nearest_station_short": nearest_stn["short_name"],
                        "nearest_distance_km": dist_km,
                        "nearest_phone": nearest_stn["phone"],
                        "nearest_mobile": nearest_stn.get("mobile", ""),
                        "nearest_incharge": nearest_stn["incharge"],
                        "resident_station_id": resident_stn["id"],
                        "resident_station_name": resident_stn["name"],
                        "resident_station_short": resident_stn["short_name"],
                        "resident_phone": resident_stn["phone"],
                        "in_pilot_area": in_pilot_area,
                        "out_of_area_warning": None if in_pilot_area else "You are out of the pilot coverage area (Kaimur District). Direct Dual-Thana live dispatch operates within Kaimur only.",
                        "notified_stations": notified_list
                    }
                    meta["dual_dispatch"] = dual_routing
                    msg["dual_dispatch"] = dual_routing

                if meta.get("citizen_profile"):
                    msg["citizen_profile"] = meta["citizen_profile"]

                # Inform victim app of dual police station dispatch routing
                if dual_routing:
                    try:
                        await websocket.send_text(json.dumps({
                            "type": "dual_dispatch_info",
                            "dual_dispatch": dual_routing
                        }))
                    except Exception:
                        pass

                msg["targetId"] = target_id
                payload = json.dumps(msg)
                intended_ctrl_id = msg.get("controllerId")

                # Synchronize station-level privacy & relay strictly to Nearest Thana and Resident Thana ONLY
                # Only broadcast to police dashboards when the citizen has actively pressed the SOS button
                is_sos_live = bool(meta.get("sos_active"))
                for ctrl, ctrl_info in list(controller_sockets.items()):
                    authorized = is_sos_live and is_controller_authorized_for_target(ctrl_info, meta)
                    seen_set = ctrl_info.setdefault("seen_targets", set())

                    if authorized:
                        try:
                            if target_id not in seen_set:
                                join_msg = json.dumps({
                                    "type": "target_joined",
                                    "targetId": target_id,
                                    "meta": meta
                                })
                                await ctrl.send_text(join_msg)
                                seen_set.add(target_id)

                            # Route targeted WebRTC signaling only to the requesting Thana controller
                            if intended_ctrl_id and ctrl_info.get("controller_id") != intended_ctrl_id:
                                continue

                            await ctrl.send_text(payload)
                        except Exception:
                            controller_sockets.pop(ctrl, None)
                    else:
                        if target_id in seen_set:
                            seen_set.discard(target_id)
                            try:
                                await ctrl.send_text(json.dumps({"type": "target_left", "targetId": target_id}))
                            except Exception:
                                controller_sockets.pop(ctrl, None)
    except WebSocketDisconnect:
        pass
    finally:
        target_entry = active_targets.get(target_id)
        if target_entry:
            if is_native_aux or target_entry.get("native_ws") == websocket:
                target_entry["native_ws"] = None
            if target_entry.get("ws") == websocket:
                target_entry["ws"] = None

            if target_entry.get("ws") is None and target_entry.get("native_ws") is None:
                active_targets.pop(target_id, None)
                print(f"[-] Citizen Emergency Terminal disconnected: {target_id}")
                leave_notification = json.dumps({"type": "target_left", "targetId": target_id})
                for ctrl, ctrl_info in list(controller_sockets.items()):
                    seen_set = ctrl_info.get("seen_targets")
                    if seen_set and target_id in seen_set:
                        seen_set.discard(target_id)
                        try:
                            await ctrl.send_text(leave_notification)
                        except Exception:
                            controller_sockets.pop(ctrl, None)
            else:
                print(f"[-] Auxiliary socket closed for {target_id}, primary stream still alive.")

async def _controller_revocation_watcher():
    while True:
        await asyncio.sleep(REVOCATION_CHECK_INTERVAL_SECONDS)
        for ctrl_ws, ctrl_info in list(controller_sockets.items()):
            officer_id = ctrl_info.get("officer_id")
            exp = ctrl_info.get("exp")
            officer = sajag_db.get_officer(officer_id) if officer_id else None
            expired = exp is not None and time.time() > float(exp)
            if not officer or officer.get("status") != "approved" or expired:
                controller_sockets.pop(ctrl_ws, None)
                sajag_db.log_audit("POLICE_WS_REVOKED", actor=officer_id or "", detail="disconnected due to revocation or expiry")
                try:
                    await ctrl_ws.close(code=4003, reason="Forbidden: Officer access revoked or expired")
                except Exception:
                    pass


@app.on_event("startup")
async def _start_background_tasks():
    sajag_db.init_db()
    asyncio.create_task(_controller_revocation_watcher())


@app.websocket("/ws/controller")
async def controller_endpoint(websocket: WebSocket):
    ip = get_client_ip(websocket)
    token = websocket.query_params.get("token")
    auth_data = verify_police_token(token) if token else None

    if not auth_data:
        sajag_db.log_audit("POLICE_WS_DENIED", ip=ip, detail="invalid, expired, or unapproved token")
        await websocket.close(code=4003, reason="Forbidden: Unauthorized Thana Command Access")
        return

    await websocket.accept()
    station = resolve_station(auth_data["station_id"])
    if not station:
        await websocket.close(code=4003, reason="Forbidden: Invalid station assignment")
        return
    controller_id = f"CTRL-{uuid.uuid4().hex[:6].upper()}"
    controller_info = {
        "controller_id": controller_id,
        "officer_id": auth_data["officer_id"],
        "station_id": station["id"],
        "station_name": station["name"],
        "exp": auth_data.get("exp"),
        "seen_targets": set(),
        "connected_at": time.time()
    }
    controller_sockets[websocket] = controller_info
    sajag_db.log_audit("POLICE_WS_CONNECTED", actor=auth_data["officer_id"], ip=ip, detail=f"station={station['id']}")

    # Strict Privacy Filter: Send ONLY active SOS incidents routed to this Thana (Nearest or Resident)
    authorized_targets_data = []
    authorized_target_ids = []
    for t_id, t_info in active_targets.items():
        if t_info["meta"].get("sos_active") and is_controller_authorized_for_target(controller_info, t_info["meta"]):
            authorized_targets_data.append(t_info["meta"])
            authorized_target_ids.append(t_id)
            controller_info["seen_targets"].add(t_id)

    initial_targets = json.dumps({
        "type": "active_targets",
        "controllerId": controller_id,
        "targets": authorized_target_ids,
        "targets_data": authorized_targets_data,
        "station_info": station,
        "officer_id": auth_data["officer_id"]
    })
    await websocket.send_text(initial_targets)

    try:
        while True:
            raw_data = await websocket.receive_text()
            officer_check = sajag_db.get_officer(auth_data["officer_id"])
            if not officer_check or officer_check.get("status") != "approved" or time.time() > float(auth_data.get("exp") or 0):
                await websocket.close(code=4003, reason="Forbidden: Officer access revoked or expired")
                break
            try:
                msg = json.loads(raw_data)
            except Exception:
                continue

            if msg.get("type") == "ping":
                try:
                    await websocket.send_text(json.dumps({"type": "pong"}))
                except Exception:
                    break
                continue

            target_id = msg.get("targetId")
            # Forward signaling / dispatch commands ONLY if this Thana is authorized for that target
            if target_id and target_id in active_targets:
                target_entry = active_targets[target_id]
                if not is_controller_authorized_for_target(controller_info, target_entry["meta"]):
                    print(f"[!] Privacy Block: {station['id']} tried accessing unauthorized target {target_id}")
                    continue

                msg["controllerId"] = controller_id
                msg["station_id"] = station["id"]
                out_payload = json.dumps(msg)

                target_ws = target_entry.get("ws") or target_entry.get("native_ws")
                if target_ws:
                    try:
                        await target_ws.send_text(out_payload)
                    except Exception:
                        if target_entry.get("native_ws") and target_entry.get("native_ws") != target_ws:
                            try:
                                await target_entry["native_ws"].send_text(out_payload)
                            except Exception:
                                pass
    except WebSocketDisconnect:
        pass
    finally:
        controller_sockets.pop(websocket, None)
        print(f"[-] Police Thana Terminal Disconnected [{controller_id}]: Officer {auth_data.get('officer_id')}")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)

