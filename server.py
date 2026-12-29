import os
import re
import uuid
import json
import math
import hmac
import hashlib
import base64
import secrets
import smtplib
import asyncio
import time
import urllib.request
import urllib.parse
from collections import deque
from email.message import EmailMessage
from typing import Optional, Tuple
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Response, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
import uvicorn

import sajag_db
from stations import (
    DISTRICT_STATIONS,
    haversine_km,
    resolve_station,
    route_station_for_gps,
    serialize_stations_for_client,
    validate_stations_config,
)


def get_server_url() -> str:
    return (os.environ.get("SERVER_URL") or "").strip().rstrip("/")


def get_district_name() -> str:
    return (os.environ.get("DISTRICT_NAME") or "Kaimur (Bhabhua)").strip()


def get_allowed_cors_origins() -> list:
    origins = []
    srv = get_server_url()
    if srv and srv != "*":
        origins.append(srv)
    raw_extra = (os.environ.get("CORS_ORIGINS") or "").strip()
    for part in raw_extra.split(","):
        cleaned = part.strip().rstrip("/")
        if cleaned and cleaned != "*" and cleaned not in origins:
            origins.append(cleaned)
    for app_origin in (
        "https://localassets.sajag.internal",
        "capacitor://localhost",
        "https://localhost",
        "http://localhost",
        "http://127.0.0.1:8000",
    ):
        if app_origin not in origins:
            origins.append(app_origin)
    return origins


app = FastAPI(title="District Police Pilot - Emergency Response & Dual-Station CAD System")

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_allowed_cors_origins(),
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Device-Id"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    print(f"[ERROR] Unhandled exception on {request.url.path}: {exc}")
    return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SERVER_SECRET = sajag_db.get_server_secret(require_strong=True)
sajag_db.init_db()
validate_stations_config(DISTRICT_STATIONS)
sajag_db.sync_stations_to_db(DISTRICT_STATIONS)

LOGIN_MAX_FAILURES = 5
LOGIN_MAX_IP_FAILURES = 20
LOGIN_WINDOW_SECONDS = 15 * 60
REVOCATION_CHECK_INTERVAL_SECONDS = 15
OTP_DAILY_CAP_DEST = 5
OTP_DAILY_CAP_IP = 20
OTP_DAILY_WINDOW_SECONDS = 24 * 3600
PROFILE_UPDATE_MAX_ATTEMPTS = 5
PROFILE_UPDATE_WINDOW_SECONDS = 15 * 60
SOS_RATE_LIMIT_COUNT = 3
SOS_RATE_LIMIT_WINDOW_SECONDS = 10 * 60
WS_MAX_MSG_BYTES = 65536
WS_MAX_MSGS_PER_SEC = 25


def get_turn_secret() -> str:
    return (os.environ.get("TURN_SECRET") or "").strip()


def get_turn_host() -> str:
    custom = (os.environ.get("TURN_HOST") or "").strip()
    if custom:
        return custom
    srv_url = (os.environ.get("SERVER_URL") or "").strip()
    if srv_url:
        try:
            parsed = urllib.parse.urlparse(srv_url if "://" in srv_url else f"https://{srv_url}")
            if parsed.hostname:
                return parsed.hostname
        except Exception:
            pass
    return "localhost"


def get_turn_port() -> int:
    try:
        return int(os.environ.get("TURN_PORT", "3478"))
    except Exception:
        return 3478


def get_turn_tls_port() -> int:
    try:
        return int(os.environ.get("TURN_TLS_PORT", "443"))
    except Exception:
        return 443


def get_turn_ttl_seconds() -> int:
    try:
        return max(60, int(os.environ.get("TURN_CREDENTIAL_TTL_SECONDS", "3600")))
    except Exception:
        return 3600


def generate_turn_rest_credentials(actor_id: str, secret: str, ttl_seconds: int = 3600) -> Tuple[str, str, int]:
    expiry = int(time.time()) + int(ttl_seconds)
    username = f"{expiry}:{actor_id}"
    digest = hmac.new(secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
    credential = base64.b64encode(digest).decode("ascii")
    return username, credential, int(ttl_seconds)


STREAM_METRICS = {
    "total_streams_started": 0,
    "turn_credentials_issued": 0,
    "ws_bytes_received": 0,
    "ws_bytes_sent": 0,
}


def get_ack_timeout_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("ACK_TIMEOUT_SECONDS", "30")))
    except Exception:
        return 30.0


def is_evidence_recording_enabled() -> bool:
    return os.environ.get("EVIDENCE_RECORDING_ENABLED", "false").strip().lower() in ("1", "true", "yes")


def get_evidence_retention_days() -> int:
    try:
        return max(1, int(os.environ.get("EVIDENCE_RETENTION_DAYS", "30")))
    except Exception:
        return 30


def get_evidence_dir() -> str:
    custom = (os.environ.get("EVIDENCE_DIR") or "").strip()
    return os.path.abspath(custom) if custom else os.path.join(BASE_DIR, "evidence_store")


def is_debug_mode() -> bool:
    return os.environ.get("DEBUG", "false").strip().lower() in ("1", "true", "yes")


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

def evaluate_geofence(lat: Optional[float], lng: Optional[float]) -> Tuple[bool, str]:
    """
    Evaluates Kaimur pilot coverage:
    - Missing GPS returns (False, 'missing_gps') -- never defaults to 'inside'.
    - Inside Kaimur bounding box returns (True, 'inside_kaimur').
    - Outside bounds returns (False, 'outside_kaimur').
    """
    if lat is None or lng is None:
        return False, "missing_gps"
    try:
        f_lat = float(lat)
        f_lng = float(lng)
    except Exception:
        return False, "missing_gps"
    if (
        KAIMUR_DISTRICT_BOUNDS["min_lat"] <= f_lat <= KAIMUR_DISTRICT_BOUNDS["max_lat"]
        and KAIMUR_DISTRICT_BOUNDS["min_lng"] <= f_lng <= KAIMUR_DISTRICT_BOUNDS["max_lng"]
    ):
        return True, "inside_kaimur"
    return False, "outside_kaimur"


def is_within_kaimur_district(lat: Optional[float], lng: Optional[float]) -> bool:
    """Validates whether victim GPS coordinates fall within Kaimur District pilot boundaries."""
    inside, _ = evaluate_geofence(lat, lng)
    return inside


def find_nearest_police_station(lat: float, lng: float, fallback_stn: dict = None):
    stn, dist, _method = route_station_for_gps(lat, lng, fallback_stn=fallback_stn)
    return stn, dist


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
    if not dual or dual.get("geofence_status") == "outside_kaimur":
        return False
    ctrl_stn_id = ctrl_info.get("station_id")
    allowed = {dual.get("nearest_station_id"), dual.get("resident_station_id")}
    allowed.discard(None)
    if not allowed:
        return False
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


@app.api_route("/vendor/leaflet/{asset_name}", methods=["GET", "HEAD"])
async def get_vendored_leaflet_asset(asset_name: str):
    allowed = {"leaflet.css": "text/css; charset=utf-8", "leaflet.js": "application/javascript; charset=utf-8"}
    if asset_name not in allowed:
        return JSONResponse(status_code=404, content={"error": "Asset not found"})
    asset_path = os.path.join(BASE_DIR, "vendor", "leaflet", asset_name)
    if not os.path.exists(asset_path):
        return JSONResponse(status_code=404, content={"error": "Vendored asset missing"})
    return FileResponse(asset_path, media_type=allowed[asset_name])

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


def _require_nodal_admin_key(request: Request) -> Optional[JSONResponse]:
    configured = (os.environ.get("ADMIN_KEY") or "").strip()
    if len(configured) < 16:
        return JSONResponse(status_code=503, content={"success": False, "error": "ADMIN_KEY is not configured on the server (minimum 16 chars required)."})
    ip = get_client_ip(request)
    allowed, retry_after = sajag_db.check_and_record_rate_limit(f"admin_auth_fail:{ip}", max_attempts=10, window_seconds=900, record_hit=False)
    if not allowed:
        return JSONResponse(status_code=429, headers={"Retry-After": str(retry_after)}, content={"success": False, "error": "Too many failed admin attempts."})
    supplied = (request.headers.get("x-admin-key") or _extract_bearer_token(request) or "").strip()
    if not supplied or not hmac.compare_digest(supplied, configured):
        sajag_db.check_and_record_rate_limit(f"admin_auth_fail:{ip}", max_attempts=10, window_seconds=900, record_hit=True)
        sajag_db.log_audit("ADMIN_AUTH_FAILED", ip=ip)
        return JSONResponse(status_code=401, content={"success": False, "error": "Invalid Admin Key."})
    return None


@app.get("/admin")
async def get_nodal_admin_portal():
    html = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sajag Nodal Officer Approval Portal</title>
<style>
  body{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;max-width:960px;margin:24px auto;padding:0 16px;}
  .card{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:18px;margin-bottom:16px;}
  input,button{padding:9px 12px;border-radius:8px;border:1px solid #475569;font-size:14px;}
  input{background:#0f172a;color:#f8fafc;width:280px;max-width:100%;}
  button{cursor:pointer;font-weight:700;background:#0284c7;color:#fff;border:none;}
  button.ok{background:#059669;} button.rev{background:#dc2626;}
  table{width:100%;border-collapse:collapse;font-size:13px;}
  th,td{text-align:left;padding:10px 8px;border-bottom:1px solid #334155;}
  .badge{padding:3px 8px;border-radius:999px;font-weight:700;font-size:11px;text-transform:uppercase;}
  .pending{background:#f59e0b33;color:#fbbf24;} .approved{background:#10b98133;color:#34d399;} .revoked{background:#ef444433;color:#f87171;}
</style></head>
<body>
  <div class="card">
    <h2 style="margin:0 0 6px;">🛡️ Sajag Nodal Officer Approval Portal</h2>
    <p style="margin:0 0 12px;color:#94a3b8;font-size:13px;">Enter your server <code>ADMIN_KEY</code> to approve or revoke Police Station accounts in one click (no CLI needed).</p>
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <input type="password" id="admKey" placeholder="Enter ADMIN_KEY" />
      <button onclick="loadOfficers()">Load Officers</button>
      <span id="msg" style="font-size:13px;color:#38bdf8;"></span>
    </div>
  </div>
  <div class="card">
    <table><thead><tr><th>Badge / PNO</th><th>Officer Name</th><th>Station</th><th>Status</th><th>Action</th></tr></thead>
    <tbody id="rows"><tr><td colspan="5" style="color:#94a3b8;">Enter ADMIN_KEY and click Load Officers.</td></tr></tbody></table>
  </div>
<script>
async function loadOfficers(){
  const k = document.getElementById('admKey').value.trim();
  const msg = document.getElementById('msg');
  const tb = document.getElementById('rows');
  msg.textContent = 'Loading...';
  try{
    const r = await fetch('/api/admin/officers',{headers:{'X-Admin-Key':k}});
    const d = await r.json();
    if(!r.ok){ msg.textContent = d.error || 'Error'; return; }
    msg.textContent = d.officers.length + ' officer(s) loaded';
    tb.innerHTML = d.officers.length ? '' : '<tr><td colspan="5">No officer registrations yet.</td></tr>';
    d.officers.forEach(o=>{
      const tr = document.createElement('tr');
      tr.innerHTML = `<td><b>${o.officer_id}</b></td><td>${o.name}</td><td>${o.station_name || o.station_id}</td>
        <td><span class="badge ${o.status}">${o.status}</span></td>
        <td style="display:flex;gap:6px;">
          ${o.status!=='approved'?`<button class="ok" onclick="act('${o.officer_id}','approve')">Approve</button>`:''}
          ${o.status!=='revoked'?`<button class="rev" onclick="act('${o.officer_id}','revoke')">Revoke</button>`:''}
        </td>`;
      tb.appendChild(tr);
    });
  }catch(e){ msg.textContent = 'Network error'; }
}
async function act(id, action){
  const k = document.getElementById('admKey').value.trim();
  const r = await fetch(`/api/admin/officers/${encodeURIComponent(id)}/${action}`,{method:'POST',headers:{'X-Admin-Key':k}});
  if(r.ok) loadOfficers();
}
</script></body></html>"""
    return Response(content=html, media_type="text/html", headers=NO_CACHE_HEADERS)


@app.get("/api/admin/officers")
async def admin_list_officers(request: Request, status: Optional[str] = None):
    err = _require_nodal_admin_key(request)
    if err is not None:
        return err
    officers = sajag_db.list_officers(status_filter=status)
    for o in officers:
        stn = resolve_station(o.get("station_id"))
        o["station_name"] = stn["name"] if stn else o.get("station_id")
    return {"success": True, "officers": officers}


@app.post("/api/admin/officers/{officer_id}/approve")
async def admin_approve_officer(officer_id: str, request: Request):
    err = _require_nodal_admin_key(request)
    if err is not None:
        return err
    ok, msg = sajag_db.approve_officer(officer_id)
    if not ok:
        return JSONResponse(status_code=404, content={"success": False, "error": msg})
    sajag_db.clear_rate_limit(f"police_login_ip:{get_client_ip(request)}")
    sajag_db.log_audit("ADMIN_APPROVED_OFFICER", actor=officer_id.strip().upper(), ip=get_client_ip(request))
    return {"success": True, "message": msg}


@app.post("/api/admin/officers/{officer_id}/revoke")
async def admin_revoke_officer(officer_id: str, request: Request):
    err = _require_nodal_admin_key(request)
    if err is not None:
        return err
    ok, msg = sajag_db.revoke_officer(officer_id)
    if not ok:
        return JSONResponse(status_code=404, content={"success": False, "error": msg})
    sajag_db.log_audit("ADMIN_REVOKED_OFFICER", actor=officer_id.strip().upper(), ip=get_client_ip(request))
    return {"success": True, "message": msg}

@app.api_route("/download-apk", methods=["GET", "HEAD"])
@app.api_route("/Kaimur_Police_SOS.apk", methods=["GET", "HEAD"])
@app.api_route("/app.apk", methods=["GET", "HEAD"])
async def download_apk():
    for candidate in ("dist/Sajag_Victim_Android/Sajag-release.apk", "Sajag-release.apk"):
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
    return serialize_stations_for_client(DISTRICT_STATIONS)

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

        if enrollment_code:
            ok, msg = sajag_db.register_officer_with_code(
                officer_id=officer_id,
                name=officer_name,
                station_id=station["id"],
                enrollment_code=enrollment_code,
                password=password,
            )
        else:
            ok, msg = sajag_db.register_officer_open(
                officer_id=officer_id,
                name=officer_name,
                station_id=station["id"],
                password=password,
            )
        if not ok:
            sajag_db.log_audit("POLICE_REGISTER_FAILED", actor=officer_id, ip=ip, detail=msg)
            return JSONResponse(status_code=400, content={"success": False, "error": msg})

        sajag_db.clear_rate_limit(f"police_login_ip:{ip}")
        return JSONResponse(
            status_code=201,
            content={"success": True, "status": "pending", "officer_id": officer_id, "station_id": station["id"], "message": msg}
        )
    except Exception as e:
        print(f"[ERROR] Server endpoint error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})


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
        if (sajag_db.count_rate_limit_hits(ip_bucket, LOGIN_WINDOW_SECONDS) >= LOGIN_MAX_IP_FAILURES or
                sajag_db.count_rate_limit_hits(id_bucket, LOGIN_WINDOW_SECONDS) >= LOGIN_MAX_FAILURES):
            sajag_db.log_audit("POLICE_LOGIN_RATELIMIT", actor=officer_id, ip=ip, detail="rate limit exceeded")
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(LOGIN_WINDOW_SECONDS)},
                content={"success": False, "error": "Too many failed login attempts. Try again in 15 minutes."}
            )

        officer = sajag_db.get_officer(officer_id)
        if not officer or not password or not sajag_db.verify_password(officer["password_hash"], password):
            sajag_db.check_and_record_rate_limit(ip_bucket, LOGIN_MAX_IP_FAILURES, LOGIN_WINDOW_SECONDS, record_hit=True)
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
                sajag_db.check_and_record_rate_limit(ip_bucket, LOGIN_MAX_IP_FAILURES, LOGIN_WINDOW_SECONDS, record_hit=True)
                sajag_db.check_and_record_rate_limit(id_bucket, LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS, record_hit=True)
                sajag_db.log_audit("POLICE_LOGIN_FAILED", actor=officer_id, ip=ip, detail="invalid totp")
                return JSONResponse(status_code=401, content={"success": False, "totp_required": True, "error": "Invalid TOTP authenticator code."})

        # Bind station strictly from DB (never from client)
        station = resolve_station(officer["station_id"])
        if not station:
            return JSONResponse(status_code=403, content={"success": False, "error": "Officer station assignment is invalid."})

        token = sajag_db.issue_police_jwt(officer["officer_id"], station["id"], SERVER_SECRET, ttl_seconds=8 * 3600)
        sajag_db.clear_rate_limit(id_bucket)
        sajag_db.clear_rate_limit(ip_bucket)
        sajag_db.log_audit("POLICE_LOGIN_SUCCESS", actor=officer["officer_id"], ip=ip, detail=f"station={station['id']}")

        officer_info = {
            "officer_name": officer["name"],
            "officer_id": officer["officer_id"],
            "station_id": station["id"],
            "station_name": station["name"],
            "station_short": station["short_name"],
            "jurisdiction": station["jurisdiction"],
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
        print(f"[ERROR] Server endpoint error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})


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
        print(f"[ERROR] Server endpoint error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})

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
        local, _, domain = (dest or "").partition("@")
        if domain:
            prefix = local[:2] if len(local) > 2 else local[:1]
            return f"{prefix}***@{domain}"
        return "***"
    return f"******{dest[-4:]}" if len(dest or "") >= 4 else (dest or "***")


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
    provider = os.environ.get("SMS_PROVIDER", "").strip().lower()
    if provider == "disabled":
        return False

    fast2sms_key = os.environ.get("FAST2SMS_API_KEY", "").strip()
    if fast2sms_key and provider in ("", "fast2sms"):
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
        req.add_header("Authorization", "Basic " + base64.b64encode(creds).decode("ascii"))
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300

    return False


@app.post("/api/citizen/send-otp")
async def send_citizen_otp(request: Request):
    ip = get_client_ip(request)
    try:
        data = await request.json()
        channel = (data.get("channel") or "").strip().lower()
        raw_dest = data.get("destination") or ""
        citizen_name = (data.get("name") or "").strip()

        normalized_dest, err = normalize_otp_destination(channel, raw_dest)
        if err:
            return JSONResponse(status_code=400, content={"success": False, "error": err})

        now = time.time()
        existing = sajag_db.get_otp_record(channel, normalized_dest)
        if existing and now - float(existing["sent_at"]) < OTP_RESEND_COOLDOWN_SECONDS:
            wait_sec = int(OTP_RESEND_COOLDOWN_SECONDS - (now - float(existing["sent_at"]))) + 1
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(wait_sec)},
                content={"success": False, "error": f"Please wait {wait_sec}s before requesting another OTP."}
            )

        dest_daily_bucket = f"otp_daily_dest:{channel}:{normalized_dest}"
        ip_daily_bucket = f"otp_daily_ip:{ip}"
        ok_dest, retry_dest = sajag_db.check_and_record_rate_limit(
            dest_daily_bucket, OTP_DAILY_CAP_DEST, OTP_DAILY_WINDOW_SECONDS, record_hit=False
        )
        if not ok_dest:
            sajag_db.log_audit("OTP_DAILY_CAP_DEST", actor=normalized_dest, ip=ip, detail=f"channel={channel}")
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_dest)},
                content={"success": False, "error": "Daily OTP limit reached for this contact. Try again later."}
            )

        ok_ip, retry_ip = sajag_db.check_and_record_rate_limit(
            ip_daily_bucket, OTP_DAILY_CAP_IP, OTP_DAILY_WINDOW_SECONDS, record_hit=False
        )
        if not ok_ip:
            sajag_db.log_audit("OTP_DAILY_CAP_IP", actor=normalized_dest, ip=ip, detail=f"channel={channel}")
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_ip)},
                content={"success": False, "error": "Daily OTP request limit reached from this network. Try again later."}
            )

        sajag_db.check_and_record_rate_limit(dest_daily_bucket, OTP_DAILY_CAP_DEST, OTP_DAILY_WINDOW_SECONDS, record_hit=True)
        sajag_db.check_and_record_rate_limit(ip_daily_bucket, OTP_DAILY_CAP_IP, OTP_DAILY_WINDOW_SECONDS, record_hit=True)

        otp_code = f"{secrets.randbelow(900000) + 100000}"
        sajag_db.store_otp_record(
            channel=channel,
            destination=normalized_dest,
            code_hash=hash_otp_code(channel, normalized_dest, otp_code),
            expires_at=now + OTP_EXPIRY_SECONDS,
            sent_at=now,
        )

        delivered = False
        delivery_mode = "debug_log"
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
            if is_debug_mode():
                print(f"[DEBUG OTP] Channel={channel} | Destination={normalized_dest} | OTP={otp_code}")
                delivery_mode = "debug_log"
            else:
                sajag_db.log_audit("OTP_DELIVERY_FAILED", actor=mask_otp_destination(channel, normalized_dest), ip=ip, detail=f"channel={channel}")
                return JSONResponse(
                    status_code=503,
                    content={"success": False, "error": "OTP delivery service is unavailable right now. Please try again later."}
                )

        sajag_db.log_audit("OTP_SENT", actor=mask_otp_destination(channel, normalized_dest), ip=ip, detail=f"channel={channel}, mode={delivery_mode}")
        return {
            "success": True,
            "channel": channel,
            "destination": normalized_dest,
            "masked_destination": mask_otp_destination(channel, normalized_dest),
            "expires_in": OTP_EXPIRY_SECONDS,
            "delivery_mode": delivery_mode
        }
    except Exception as e:
        print(f"[ERROR] Server endpoint error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})


@app.post("/api/citizen/verify-otp")
async def verify_citizen_otp(request: Request):
    ip = get_client_ip(request)
    try:
        data = await request.json()
        channel = (data.get("channel") or "").strip().lower()
        raw_dest = data.get("destination") or ""
        otp_input = re.sub(r"\s+", "", str(data.get("otp") or ""))
        citizen_name = (data.get("name") or "").strip() or "Citizen"
        citizen_phone = (data.get("phone") or "").strip()
        citizen_email = (data.get("email") or "").strip().lower()
        home_station_ref = (data.get("home_police_station") or "").strip()
        device_id = (data.get("device_id") or "").strip() or f"DEV-{secrets.token_hex(8).upper()}"

        normalized_dest, err = normalize_otp_destination(channel, raw_dest)
        if err:
            return JSONResponse(status_code=400, content={"success": False, "error": err})

        if not re.match(r"^\d{6}$", otp_input):
            return JSONResponse(status_code=400, content={"success": False, "error": "Please enter the 6-digit OTP code."})

        record = sajag_db.get_otp_record(channel, normalized_dest)
        if not record:
            return JSONResponse(status_code=400, content={"success": False, "error": "No active OTP found. Please request a new OTP."})

        now = time.time()
        if now > float(record["expires_at"]):
            sajag_db.delete_otp_record(channel, normalized_dest)
            return JSONResponse(status_code=400, content={"success": False, "error": "OTP expired. Please request a new code."})

        if int(record["attempts"]) >= OTP_MAX_ATTEMPTS:
            sajag_db.delete_otp_record(channel, normalized_dest)
            return JSONResponse(status_code=429, content={"success": False, "error": "Too many failed attempts. Please request a new OTP."})

        sajag_db.increment_otp_attempts(channel, normalized_dest)
        candidate_hash = hash_otp_code(channel, normalized_dest, otp_input)
        if not hmac.compare_digest(candidate_hash, record["code_hash"]):
            remaining = OTP_MAX_ATTEMPTS - (int(record["attempts"]) + 1)
            return JSONResponse(
                status_code=401,
                content={"success": False, "error": f"Incorrect OTP. {remaining} attempt(s) remaining."}
            )

        sajag_db.delete_otp_record(channel, normalized_dest)

        if channel == "phone" and not citizen_phone:
            citizen_phone = normalized_dest
        if channel == "email" and not citizen_email:
            citizen_email = normalized_dest

        station = resolve_station(home_station_ref) or DISTRICT_STATIONS[0]
        citizen = sajag_db.upsert_citizen_profile(
            name=citizen_name,
            phone=citizen_phone,
            email=citizen_email,
            resident_station_id=station["id"],
            device_id=device_id,
            verified_channel=channel,
            verified_dest=normalized_dest,
        )
        citizen_jwt = sajag_db.issue_citizen_jwt(citizen["citizen_id"], citizen["device_id"], SERVER_SECRET)
        sajag_db.log_audit("CITIZEN_VERIFIED", actor=citizen["citizen_id"], ip=ip, detail=f"channel={channel}, station={station['id']}")

        return {
            "success": True,
            "channel": channel,
            "destination": normalized_dest,
            "citizen_id": citizen["citizen_id"],
            "device_id": citizen["device_id"],
            "citizen_token": citizen_jwt,
            "verified_token": citizen_jwt,
            "citizen": {
                "citizen_id": citizen["citizen_id"],
                "name": citizen["name"],
                "phone": citizen["phone"],
                "email": citizen["email"],
                "resident_station_id": station["id"],
                "home_police_station": station["name"],
            }
        }
    except Exception as e:
        print(f"[ERROR] Server endpoint error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})


@app.post("/api/citizen/register")
async def register_citizen_without_otp(request: Request):
    """Registers citizen profile directly (OTP disabled until SMS/email API is connected) and issues device-bound JWT."""
    ip = get_client_ip(request)
    try:
        data = await request.json()
        citizen_name = (data.get("name") or "").strip()
        if not citizen_name:
            return JSONResponse(status_code=400, content={"success": False, "error": "Please enter your full name."})

        home_station_ref = (data.get("home_police_station") or data.get("resident_station_id") or "").strip()
        station = resolve_station(home_station_ref)
        if not station:
            return JSONResponse(status_code=400, content={"success": False, "error": "Please select a valid Native Police Station."})

        device_id = (data.get("device_id") or "").strip() or f"DEV-{secrets.token_hex(8).upper()}"
        ok_ip, retry_ip = sajag_db.check_and_record_rate_limit(f"cit_reg_ip:{ip}", 20, 15 * 60, record_hit=True)
        if not ok_ip:
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_ip)},
                content={"success": False, "error": f"Too many registrations from this network. Try again in {retry_ip}s."}
            )

        raw_email = (data.get("email") or "").strip().lower()
        raw_phone = re.sub(r"\D", "", str(data.get("phone") or ""))
        if len(raw_phone) == 12 and raw_phone.startswith("91"):
            raw_phone = raw_phone[2:]
        elif len(raw_phone) == 11 and raw_phone.startswith("0"):
            raw_phone = raw_phone[1:]

        dest = f"device:{device_id}"
        channel = "device"
        if raw_phone and 10 <= len(raw_phone) <= 15:
            dest = raw_phone
            channel = "phone"
        elif raw_email and "@" in raw_email:
            dest = raw_email
            channel = "email"

        citizen = sajag_db.upsert_citizen_profile(
            name=citizen_name,
            phone=raw_phone if 10 <= len(raw_phone) <= 15 else "",
            email=raw_email,
            resident_station_id=station["id"],
            device_id=device_id,
            verified_channel=channel,
            verified_dest=dest,
        )
        citizen_jwt = sajag_db.issue_citizen_jwt(citizen["citizen_id"], citizen["device_id"], SERVER_SECRET)
        sajag_db.log_audit("CITIZEN_REGISTERED_NO_OTP", actor=citizen["citizen_id"], ip=ip, detail=f"station={station['id']}")

        return {
            "success": True,
            "otp_required": False,
            "citizen_id": citizen["citizen_id"],
            "device_id": citizen["device_id"],
            "citizen_token": citizen_jwt,
            "verified_token": citizen_jwt,
            "citizen": {
                "citizen_id": citizen["citizen_id"],
                "name": citizen["name"],
                "phone": citizen["phone"],
                "email": citizen["email"],
                "resident_station_id": station["id"],
                "home_police_station": station["name"],
            }
        }
    except Exception as e:
        print(f"[ERROR] Citizen registration error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})


def _extract_bearer_token(request: Request, body_token: str = "") -> str:
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return (body_token or "").strip()


@app.post("/api/citizen/profile/update")
@app.put("/api/citizen/profile")
@app.post("/api/citizen/profile/update")
async def update_citizen_profile_endpoint(request: Request):
    ip = get_client_ip(request)
    try:
        data = await request.json()
        token = _extract_bearer_token(request, data.get("token") or "")
        device_id = (request.headers.get("x-device-id") or data.get("device_id") or "").strip() or None
        citizen = sajag_db.verify_citizen_jwt(token, SERVER_SECRET, expected_device_id=device_id)
        if not citizen:
            sajag_db.log_audit("CITIZEN_PROFILE_UPDATE_DENIED", ip=ip, detail="invalid token")
            return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized: Valid citizen token required."})

        cid = citizen["citizen_id"]
        ok_cid, retry_cid = sajag_db.check_and_record_rate_limit(
            f"cit_prof_id:{cid}", PROFILE_UPDATE_MAX_ATTEMPTS, PROFILE_UPDATE_WINDOW_SECONDS, record_hit=True
        )
        ok_ip, retry_ip = sajag_db.check_and_record_rate_limit(
            f"cit_prof_ip:{ip}", PROFILE_UPDATE_MAX_ATTEMPTS * 2, PROFILE_UPDATE_WINDOW_SECONDS, record_hit=True
        )
        if not ok_cid or not ok_ip:
            retry = max(retry_cid, retry_ip)
            sajag_db.log_audit("CITIZEN_PROFILE_UPDATE_RATELIMIT", actor=cid, ip=ip)
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry)},
                content={"success": False, "error": f"Profile update rate limit exceeded. Try again in {retry}s."}
            )

        station_ref = (data.get("home_police_station") or data.get("resident_station_id") or "").strip()
        new_station_id = None
        if station_ref:
            stn = resolve_station(station_ref)
            if not stn:
                return JSONResponse(status_code=400, content={"success": False, "error": "Invalid Resident Police Station."})
            new_station_id = stn["id"]

        old_station = citizen["resident_station_id"]
        updated = sajag_db.update_citizen_profile_in_db(
            citizen_id=cid,
            resident_station_id=new_station_id,
            name=data.get("name"),
            phone=data.get("phone"),
        )
        stn_obj = resolve_station(updated["resident_station_id"]) or DISTRICT_STATIONS[0]
        sajag_db.log_audit(
            "CITIZEN_PROFILE_UPDATED",
            actor=cid,
            ip=ip,
            detail=f"station={old_station}->{stn_obj['id']}"
        )
        return {
            "success": True,
            "citizen": {
                "citizen_id": updated["citizen_id"],
                "name": updated["name"],
                "phone": updated["phone"],
                "email": updated["email"],
                "resident_station_id": stn_obj["id"],
                "home_police_station": stn_obj["name"],
            }
        }
    except Exception as e:
        print(f"[ERROR] Server endpoint error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})


@app.get("/api/citizen/app-config")
async def get_citizen_app_config():
    srv_url = get_server_url()
    privacy_url = (os.environ.get("PRIVACY_POLICY_URL") or "").strip() or (
        f"{srv_url}/privacy" if srv_url else "/privacy"
    )
    return {
        "success": True,
        "app_name": "Sajag SOS",
        "district_name": get_district_name(),
        "otp_required": False,
        "low_network_beacon": True,
        "beacon_protocol": "SJG1",
        "privacy_policy_url": privacy_url,
        "retention_days": get_evidence_retention_days(),
        "evidence_recording_enabled": is_evidence_recording_enabled(),
    }


@app.get("/privacy")
async def privacy_policy_page():
    ret_days = get_evidence_retention_days()
    district = get_district_name()
    html = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sajag SOS Privacy Policy</title>
<style>body{{font-family:system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;line-height:1.6;color:#0f172a;}}h1,h2{{color:#0284c7;}}</style>
</head>
<body>
<h1>Sajag SOS — Privacy Notice &amp; Data Policy ({district} Pilot)</h1>
<p><strong>What is collected:</strong> Your name, verified Email ID, selected resident police station, device identifier, and—strictly while you activate an SOS—live GPS location (including low-network encoded location beacons), audio, and front/rear camera stream.</p>
<p><strong>Who sees your data:</strong> Only the two authorized police stations handling your SOS inside Sajag Dashboard (Nearest Station + Selected Resident Station). No phone numbers or external SMS services are used.</p>
<p><strong>Retention &amp; Deletion:</strong> Incident recording is OFF by default. When enabled by district authorities, media files auto-delete after {ret_days} days. You may delete your account and personal profile anytime inside the Sajag SOS app.</p>
<hr/>
<h2>सजग एसओएस — गोपनीयता नीति ({district} पायलट)</h2>
<p><strong>क्या जानकारी ली जाती है:</strong> आपका नाम, सत्यापित ईमेल आईडी, चुना हुआ गृह थाना, डिवाइस आईडी, और केवल SOS दबाने पर लाइव लोकेशन (कम नेटवर्क में एन्कोडेड लोकेशन बीकन सहित), ऑडियो तथा कैमरा स्ट्रीम।</p>
<p><strong>कौन देख सकता है:</strong> केवल दो अधिकृत थाने (निकटतम थाना और आपका गृह थाना) सीधे सजग डैशबोर्ड पर। इसमें किसी फ़ोन नंबर या एसएमएस का उपयोग नहीं होता।</p>
<p><strong>डेटा सुरक्षा और हटाना:</strong> रिकॉर्डिंग डिफ़ॉल्ट रूप से बंद है (सक्षम होने पर {ret_days} दिनों में स्वतः हटती है)। आप ऐप के भीतर कभी भी अपना खाता व डेटा स्थायी रूप से हटा सकते हैं।</p>
</body></html>"""
    return Response(content=html, media_type="text/html")


@app.delete("/api/citizen/account")
@app.post("/api/citizen/account/delete")
async def delete_citizen_account_endpoint(request: Request):
    ip = get_client_ip(request)
    try:
        token = _extract_bearer_token(request)
        device_id = (request.headers.get("x-device-id") or "").strip() or None
        citizen = sajag_db.verify_citizen_jwt(token, SERVER_SECRET, expected_device_id=device_id) if token else None
        if not citizen:
            return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
        deleted = sajag_db.delete_citizen_account(citizen["citizen_id"], ip=ip)
        if not deleted:
            return JSONResponse(status_code=404, content={"success": False, "error": "Account not found"})
        return {"success": True, "message": "Citizen account and personal data deleted."}
    except Exception as e:
        print(f"[ERROR] Citizen account deletion failed: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": "Internal server error."})


@app.post("/api/citizen/nearest-station")
async def calculate_nearest_station(request: Request):
    try:
        data = await request.json()
        lat = data.get("lat")
        lng = data.get("lng")
        in_pilot_area, geo_status = evaluate_geofence(lat, lng)
        if geo_status == "outside_kaimur":
            return {
                "routed": False,
                "nearest_station": None,
                "distance_km": None,
                "routing_method": None,
                "in_pilot_area": False,
                "geofence_status": "outside_kaimur",
                "district": "Kaimur (Bhabhua), Bihar",
                "out_of_area_msg": "pilot covers only Kaimur, call 112 now",
            }
        if geo_status == "missing_gps":
            return {
                "routed": False,
                "nearest_station": None,
                "distance_km": None,
                "routing_method": None,
                "in_pilot_area": False,
                "geofence_status": "missing_gps",
                "district": "Kaimur (Bhabhua), Bihar",
                "out_of_area_msg": "GPS location unavailable; cannot verify Kaimur pilot coverage.",
            }
        nearest_stn, dist_km, routing_method = route_station_for_gps(lat, lng)
        sanitized = None
        if nearest_stn:
            verified = bool(nearest_stn.get("verified_with_sp", False))
            sanitized = {
                "id": nearest_stn["id"],
                "name": nearest_stn["name"],
                "short_name": nearest_stn["short_name"],
                "lat": nearest_stn["lat"],
                "lng": nearest_stn["lng"],
                "verified_with_sp": verified,
                "location_status": "VERIFIED" if verified else "UNVERIFIED - pending boundary/coordinate verification",
            }
        return {
            "routed": True,
            "nearest_station": sanitized,
            "distance_km": dist_km,
            "routing_method": routing_method,
            "in_pilot_area": True,
            "geofence_status": "inside_kaimur",
            "district": "Kaimur (Bhabhua), Bihar",
            "out_of_area_msg": None,
        }
    except Exception as e:
        print(f"[ERROR] /api/citizen/nearest-station failed: {e}")
        return JSONResponse(status_code=500, content={"error": "Internal server error."})

def _extract_police_from_request(request: Request) -> Optional[dict]:
    token = _extract_bearer_token(request)
    return verify_police_token(token) if token else None


def _is_officer_authorized_for_incident(officer: dict, inc: dict) -> bool:
    stn = officer.get("station_id")
    if stn == "STN-DISTRICT-HQ":
        return True
    return stn in (inc.get("nearest_station_id"), inc.get("resident_station_id"))


def _build_escalation_contacts(inc: dict) -> list:
    contacts = []
    for key, role in (("resident_station_id", "resident_station"), ("nearest_station_id", "nearest_station")):
        sid = inc.get(key)
        stn = resolve_station(sid) if sid else None
        if stn:
            contacts.append({
                "role": role,
                "station_id": stn["id"],
                "station_name": stn["name"],
            })
    return contacts


async def _broadcast_escalation_to_all_dashboards(inc: dict, contacts: list) -> None:
    banner_msg = (
        f"ESCALATION ALERT: Incident {inc['incident_id']} unacknowledged for {int(get_ack_timeout_seconds())}s! "
        f"Alerted Resident Station & District HQ on Sajag Dashboard."
    )
    payload = json.dumps({
        "type": "incident_escalated",
        "incident_id": inc["incident_id"],
        "targetId": inc["target_id"],
        "nearest_station_id": inc.get("nearest_station_id"),
        "resident_station_id": inc.get("resident_station_id"),
        "contacts_alerted": contacts,
        "banner_message": banner_msg,
        "escalated_at": inc.get("escalated_at"),
    })
    for ctrl in list(controller_sockets.keys()):
        try:
            await ctrl.send_text(payload)
        except Exception:
            controller_sockets.pop(ctrl, None)


async def process_overdue_escalations_once() -> list:
    overdue = sajag_db.list_overdue_unacknowledged_incidents()
    escalated_list = []
    for inc in overdue:
        contacts = _build_escalation_contacts(inc)
        updated = sajag_db.mark_incident_escalated(inc["incident_id"], contacts)
        if not updated:
            continue
        t_entry = active_targets.get(inc["target_id"])
        if t_entry:
            t_entry["meta"]["escalated_at"] = updated["escalated_at"]
            t_entry["meta"]["escalated_contacts"] = contacts
            t_entry["meta"]["status"] = "escalated"
        await _broadcast_escalation_to_all_dashboards(updated, contacts)
        escalated_list.append(updated)
    return escalated_list


@app.get("/api/police/incidents")
async def list_police_incidents(request: Request, include_closed: bool = True, limit: int = 50):
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
    station_id = officer["station_id"]
    rows = sajag_db.list_incidents(station_id=station_id, include_closed=include_closed, limit=limit)

    # Build live render-ready target snapshots combining in-memory streams and persisted open DB incidents
    ctrl_proxy = {"station_id": station_id}
    targets_by_id: dict[str, dict] = {}
    for t_id, t_info in list(active_targets.items()):
        meta = t_info.get("meta") or {}
        if meta.get("sos_active") and is_controller_authorized_for_target(ctrl_proxy, meta):
            snapshot = dict(meta)
            snapshot["ws_live"] = bool(t_info.get("ws") or t_info.get("native_ws"))
            targets_by_id[t_id] = snapshot

    open_rows = rows if not include_closed else sajag_db.list_incidents(station_id=station_id, include_closed=False, limit=limit)
    for inc in open_rows:
        t_id = inc.get("target_id")
        if t_id and t_id not in targets_by_id:
            targets_by_id[t_id] = _build_meta_from_incident_row(inc)

    return {
        "success": True,
        "incidents": rows,
        "active_targets_data": list(targets_by_id.values()),
        "ack_timeout_seconds": get_ack_timeout_seconds(),
    }


@app.post("/api/police/incidents/{incident_id}/acknowledge")
async def acknowledge_police_incident(incident_id: str, request: Request):
    ip = get_client_ip(request)
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
    inc = sajag_db.get_incident(incident_id)
    if not inc:
        return JSONResponse(status_code=404, content={"success": False, "error": "Incident not found"})
    if not _is_officer_authorized_for_incident(officer, inc):
        return JSONResponse(status_code=403, content={"success": False, "error": "Forbidden for this station"})
    updated = sajag_db.acknowledge_incident(incident_id, officer["officer_id"], officer["station_id"], ip=ip)
    t_entry = active_targets.get(inc["target_id"])
    if t_entry:
        t_entry["meta"]["acknowledged_at"] = updated["acknowledged_at"]
        t_entry["meta"]["acknowledged_by"] = updated["acknowledged_by"]
        t_entry["meta"]["acknowledged_station_id"] = updated["acknowledged_station_id"]
        t_entry["meta"]["status"] = updated["status"]
    ack_payload = json.dumps({
        "type": "incident_acknowledged",
        "incident_id": updated["incident_id"],
        "targetId": updated["target_id"],
        "acknowledged_by": updated["acknowledged_by"],
        "acknowledged_station_id": updated["acknowledged_station_id"],
        "acknowledged_at": updated["acknowledged_at"],
    })
    for ctrl in list(controller_sockets.keys()):
        try:
            await ctrl.send_text(ack_payload)
        except Exception:
            controller_sockets.pop(ctrl, None)
    return {"success": True, "incident": updated}


@app.get("/api/desktop/version.json")
async def desktop_version_manifest():
    srv_url = get_server_url()
    version = (os.environ.get("DESKTOP_LATEST_VERSION") or "1.0.0").strip()
    sha256_hex = (os.environ.get("DESKTOP_INSTALLER_SHA256") or "").strip().lower()
    download_url = (os.environ.get("DESKTOP_DOWNLOAD_URL") or "").strip()
    if not download_url and srv_url:
        download_url = f"{srv_url}/downloads/SajagPoliceCAD-Setup-{version}.exe"
    return {
        "version": version,
        "sha256": sha256_hex,
        "download_url": download_url,
        "mandatory": os.environ.get("DESKTOP_UPDATE_MANDATORY", "false").strip().lower() in ("1", "true", "yes"),
        "notes": os.environ.get("DESKTOP_UPDATE_NOTES", "Station CAD security & stability release"),
        "session_max_hours": 8,
        "idle_timeout_minutes": 15,
    }


@app.post("/api/police/incidents/{incident_id}/close")
async def close_police_incident_endpoint(incident_id: str, request: Request):
    ip = get_client_ip(request)
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
    inc = sajag_db.get_incident(incident_id)
    if not inc:
        return JSONResponse(status_code=404, content={"success": False, "error": "Incident not found"})
    if not _is_officer_authorized_for_incident(officer, inc):
        return JSONResponse(status_code=403, content={"success": False, "error": "Forbidden for this station"})

    body = await request.json()
    reason = (body.get("reason") or body.get("outcome") or "").strip()
    if len(reason) < 3:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Mandatory reason/outcome is required (minimum 3 characters) to close an incident."},
        )

    closed = sajag_db.close_incident(incident_id, actor=officer["officer_id"], reason=reason)
    sajag_db.log_audit(
        "INCIDENT_CLOSED",
        actor=officer["officer_id"],
        ip=ip,
        detail=f"incident={incident_id}, station={officer['station_id']}, outcome={reason}",
    )

    t_id = inc["target_id"]
    t_entry = active_targets.pop(t_id, None)
    if t_entry:
        t_entry["meta"]["sos_active"] = False
        t_entry["meta"]["is_drill"] = False
        t_entry["meta"]["status"] = "closed"
        t_entry["meta"]["active_viewers"] = {}

    close_payload = json.dumps({
        "type": "incident_closed",
        "incident_id": incident_id,
        "targetId": t_id,
        "reason": reason,
        "closed_by": officer["officer_id"],
        "closed_station_id": officer["station_id"],
    })
    for ctrl in list(controller_sockets.keys()):
        try:
            await ctrl.send_text(close_payload)
        except Exception:
            controller_sockets.pop(ctrl, None)

    return {"success": True, "incident": closed, "reason": reason}


@app.post("/api/police/incidents/{incident_id}/evidence")
async def store_incident_evidence_endpoint(incident_id: str, request: Request):
    ip = get_client_ip(request)
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
    if not is_evidence_recording_enabled():
        return JSONResponse(
            status_code=403,
            content={
                "success": False,
                "error": "Evidence recording is OFF by default (EVIDENCE_RECORDING_ENABLED=false pending SP decision).",
            },
        )
    inc = sajag_db.get_incident(incident_id)
    if not inc:
        return JSONResponse(status_code=404, content={"success": False, "error": "Incident not found"})
    if not _is_officer_authorized_for_incident(officer, inc):
        return JSONResponse(status_code=403, content={"success": False, "error": "Forbidden for this station"})

    body = await request.json()
    raw_b64 = (body.get("data_base64") or "").strip()
    media_type = (body.get("media_type") or "application/octet-stream").strip()
    ext = re.sub(r"[^a-zA-Z0-9]", "", (body.get("ext") or "bin"))[:8] or "bin"
    if not raw_b64:
        return JSONResponse(status_code=400, content={"success": False, "error": "data_base64 is required"})
    import base64
    raw_bytes = base64.b64decode(raw_b64.encode("ascii"))
    sha_hex = hashlib.sha256(raw_bytes).hexdigest()
    inc_dir = os.path.join(get_evidence_dir(), incident_id)
    os.makedirs(inc_dir, exist_ok=True)
    fname = f"ev_{int(time.time())}_{sha_hex[:10]}.{ext}"
    fpath = os.path.join(inc_dir, fname)
    with open(fpath, "wb") as f:
        f.write(raw_bytes)
    ev_rec = sajag_db.store_evidence_file(
        incident_id=incident_id,
        file_path=fpath,
        media_type=media_type,
        sha256_hex=sha_hex,
        size_bytes=len(raw_bytes),
        retention_days=get_evidence_retention_days(),
    )
    sajag_db.log_audit("EVIDENCE_STORED", actor=officer["officer_id"], ip=ip, detail=f"incident={incident_id}, sha256={sha_hex}")
    return {"success": True, "evidence": ev_rec, "notice": sajag_db.BSA_2023_NOTICE}


@app.get("/api/police/incidents/{incident_id}/export")
async def export_incident_endpoint(incident_id: str, request: Request, format: str = "json"):
    ip = get_client_ip(request)
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
    inc = sajag_db.get_incident(incident_id)
    if not inc:
        return JSONResponse(status_code=404, content={"success": False, "error": "Incident not found"})
    if not _is_officer_authorized_for_incident(officer, inc):
        return JSONResponse(status_code=403, content={"success": False, "error": "Forbidden for this station"})

    fmt = (format or "json").strip().lower()
    bundle = sajag_db.build_incident_export_bundle(incident_id)
    sajag_db.record_incident_event(
        incident_id=incident_id,
        event_type="export",
        actor=officer["officer_id"],
        station_id=officer["station_id"],
        detail={"format": fmt, "export_sha256": bundle["export_sha256"]},
    )
    sajag_db.log_audit(
        "INCIDENT_EXPORTED",
        actor=officer["officer_id"],
        ip=ip,
        detail=f"incident={incident_id}, format={fmt}, sha256={bundle['export_sha256']}",
    )
    # Refresh bundle after recording export event? Wait: keep canonical SHA consistent with returned payload!
    if fmt == "pdf":
        pdf_bytes = sajag_db.render_incident_export_pdf(bundle)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="Sajag_{incident_id}_System_Generated.pdf"',
                "X-Sajag-Export-Sha256": bundle["export_sha256"],
            },
        )
    return JSONResponse(
        content=bundle,
        headers={
            "Content-Disposition": f'attachment; filename="Sajag_{incident_id}_System_Generated.json"',
            "X-Sajag-Export-Sha256": bundle["export_sha256"],
        },
    )


BEACON_PREFIX = "SJG1."


def _sign_beacon_payload_b64(payload_b64: str) -> str:
    sig = hmac.new(
        SERVER_SECRET.encode("utf-8"),
        f"{BEACON_PREFIX}{payload_b64}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")[:16]


def encode_sajag_beacon(payload: dict, sign: bool = True) -> str:
    compact = {
        "v": 1,
        "cid": str(payload.get("cid") or ""),
        "tid": str(payload.get("tid") or ""),
        "lat": round(float(payload["lat"]), 6),
        "lng": round(float(payload["lng"]), 6),
        "acc": int(round(float(payload.get("acc") or 15))),
        "ts": int(float(payload.get("ts") or time.time())),
        "d": 1 if payload.get("d") else 0,
    }
    if payload.get("bat") is not None:
        compact["bat"] = int(round(float(payload["bat"])))
    if payload.get("spd") is not None:
        compact["spd"] = round(float(payload["spd"]), 1)
    if payload.get("hdg") is not None:
        compact["hdg"] = int(round(float(payload["hdg"])))

    raw = json.dumps(compact, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    if sign:
        return f"{BEACON_PREFIX}{b64}.{_sign_beacon_payload_b64(b64)}"
    return f"{BEACON_PREFIX}{b64}"


def decode_sajag_beacon(packet: str) -> Tuple[Optional[dict], Optional[str]]:
    raw_pkt = (packet or "").strip()
    if not raw_pkt.startswith(BEACON_PREFIX):
        return None, "Invalid beacon format (expected SJG1.<payload>)."
    rest = raw_pkt[len(BEACON_PREFIX):]
    parts = rest.split(".")
    if len(parts) not in (1, 2) or not parts[0]:
        return None, "Malformed beacon segment."
    b64_part = parts[0]
    sig_part = parts[1] if len(parts) == 2 else ""

    hmac_valid = False
    if sig_part:
        expected_sig = _sign_beacon_payload_b64(b64_part)
        hmac_valid = hmac.compare_digest(sig_part, expected_sig)

    padded = b64_part + ("=" * (-len(b64_part) % 4))
    try:
        decoded_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        obj = json.loads(decoded_bytes.decode("utf-8"))
        if not isinstance(obj, dict):
            return None, "Beacon payload must be a JSON object."
        lat = float(obj["lat"])
        lng = float(obj["lng"])
        if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
            return None, "Beacon coordinates out of range."
    except Exception:
        return None, "Unable to decode SJG1 location beacon."

    out = {
        "v": int(obj.get("v") or 1),
        "cid": str(obj.get("cid") or "").strip(),
        "tid": str(obj.get("tid") or "").strip(),
        "lat": round(lat, 6),
        "lng": round(lng, 6),
        "acc": int(round(float(obj.get("acc") or 15))),
        "bat": int(round(float(obj["bat"]))) if obj.get("bat") is not None else None,
        "spd": float(obj.get("spd") or 0.0),
        "hdg": int(round(float(obj.get("hdg") or 0))),
        "ts": int(float(obj.get("ts") or time.time())),
        "d": bool(obj.get("d")),
        "hmac_valid": hmac_valid,
        "signed": bool(sig_part),
    }
    return out, None


def _find_active_target_for_citizen(citizen_id: str, preferred_target_id: str = "") -> Optional[str]:
    if preferred_target_id and preferred_target_id in active_targets:
        owner = active_targets[preferred_target_id].get("meta", {}).get("citizen_id")
        if not owner or owner == citizen_id:
            return preferred_target_id
    for t_id, entry in active_targets.items():
        if entry.get("meta", {}).get("citizen_id") == citizen_id and entry.get("meta", {}).get("sos_active"):
            return t_id
    return None


async def _dispatch_citizen_beacon_packets(
    victim: dict,
    decoded_list: list,
    ip: str,
    preferred_target_id: str = "",
    force_drill: bool = False,
    relayer_actor: Optional[str] = None,
) -> Tuple[Optional[dict], Optional[JSONResponse]]:
    decoded_list = sorted(decoded_list, key=lambda item: item["ts"])
    latest = decoded_list[-1]
    citizen_id = victim["citizen_id"]
    resident_stn = resolve_station(victim["resident_station_id"]) or DISTRICT_STATIONS[0]

    existing_tid = _find_active_target_for_citizen(citizen_id, preferred_target_id)
    target_id = existing_tid or preferred_target_id or f"SOS-BLE-{citizen_id[-6:]}" if relayer_actor else (preferred_target_id or f"SOS-{uuid.uuid4().hex[:6].upper()}")
    if target_id in active_targets:
        owner = active_targets[target_id].get("meta", {}).get("citizen_id")
        if owner and owner != citizen_id:
            return None, JSONResponse(status_code=403, content={"success": False, "error": "Forbidden: Target ID belongs to another citizen."})

    lat = latest["lat"]
    lng = latest["lng"]
    in_pilot_area, geo_status = evaluate_geofence(lat, lng)
    if geo_status == "outside_kaimur":
        sajag_db.log_audit("BEACON_OUTSIDE_KAIMUR", actor=citizen_id, ip=ip, detail=f"target={target_id}, lat={lat}, lng={lng}")
        return {
            "success": True,
            "routed": False,
            "geofence_status": "outside_kaimur",
            "out_of_area_msg": "pilot covers only Kaimur, call 112 now",
        }, None

    nearest_stn, dist_km, routing_method = route_station_for_gps(lat, lng, fallback_stn=resident_stn)
    is_drill = bool(latest["d"] or force_drill)
    existing_entry = active_targets.get(target_id)
    existing_inc_id = existing_entry["meta"].get("incident_id") if existing_entry else None

    if not existing_inc_id:
        open_rows = sajag_db.list_incidents(station_id="STN-DISTRICT-HQ", include_closed=False, limit=100)
        for row in open_rows:
            if row.get("citizen_id") == citizen_id:
                existing_inc_id = row["incident_id"]
                break

    if not existing_inc_id:
        allowed_sos, retry_sos = sajag_db.check_and_record_rate_limit(
            f"citizen_sos:{citizen_id}",
            SOS_RATE_LIMIT_COUNT,
            SOS_RATE_LIMIT_WINDOW_SECONDS,
            record_hit=True,
        )
        if not allowed_sos:
            sajag_db.log_audit("SOS_RATE_LIMITED", actor=citizen_id, ip=ip, detail=f"beacon retry_after={retry_sos}")
            return None, JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_sos)},
                content={"success": False, "error": f"SOS rate limit exceeded (max {SOS_RATE_LIMIT_COUNT} per 10 minutes)."},
            )
        inc_row = sajag_db.create_incident(
            target_id=target_id,
            citizen_id=citizen_id,
            citizen_name=victim["name"],
            citizen_phone=victim.get("phone") or "",
            nearest_station_id=nearest_stn["id"],
            resident_station_id=resident_stn["id"],
            is_drill=is_drill,
            ack_timeout_seconds=get_ack_timeout_seconds(),
            lat=lat,
            lng=lng,
            accuracy=latest["acc"],
        )
        inc_id = inc_row["incident_id"]
        ack_deadline = inc_row["ack_deadline_at"]
        inc_status = inc_row["status"]
        sajag_db.log_audit(
            "BEACON_BLE_RELAY_TRIGGERED" if relayer_actor else "BEACON_SOS_TRIGGERED",
            actor=citizen_id,
            ip=ip,
            detail=f"incident={inc_id}, target={target_id}, station={nearest_stn['id']}" + (f", relayer={relayer_actor}" if relayer_actor else ""),
        )
    else:
        inc_id = existing_inc_id
        inc_db = sajag_db.get_incident(inc_id) or {}
        ack_deadline = (existing_entry["meta"].get("ack_deadline_at") if existing_entry else None) or inc_db.get("ack_deadline_at")
        inc_status = (existing_entry["meta"].get("status") if existing_entry else None) or inc_db.get("status") or "active"

    signed_packets = []
    for item in decoded_list:
        item_payload = dict(item)
        item_payload["cid"] = citizen_id
        item_payload["tid"] = target_id
        signed_pkt = encode_sajag_beacon(item_payload, sign=True)
        signed_packets.append(signed_pkt)
        sajag_db.update_incident_routing_and_gps(
            incident_id=inc_id,
            nearest_station_id=nearest_stn["id"],
            resident_station_id=resident_stn["id"],
            lat=item["lat"],
            lng=item["lng"],
            accuracy=item["acc"],
            record_gps_event=True,
            actor=relayer_actor or citizen_id,
        )
        sajag_db.record_incident_event(
            inc_id,
            "sos_beacon_ble_relay" if relayer_actor else "sos_beacon",
            actor=relayer_actor or citizen_id,
            station_id=nearest_stn["id"],
            detail={"packet": signed_pkt, "acc": item["acc"], "ts": item["ts"], "ble_relayed": bool(relayer_actor)},
            lat=item["lat"],
            lng=item["lng"],
        )

    if relayer_actor:
        sajag_db.log_audit(
            "BEACON_BLE_RELAYED",
            actor=relayer_actor,
            ip=ip,
            detail=f"victim={citizen_id}, incident={inc_id}, count={len(signed_packets)}",
        )

    latest_signed_packet = signed_packets[-1]
    latest_decoded, _ = decode_sajag_beacon(latest_signed_packet)
    gps_obj = {
        "lat": lat,
        "lng": lng,
        "accuracy": latest["acc"],
        "speed": latest["spd"],
        "heading": latest["hdg"],
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(latest["ts"])),
        "beacon_mode": True,
        "ble_relayed": bool(relayer_actor),
    }
    cit_profile = {
        "citizen_id": citizen_id,
        "name": victim["name"],
        "phone": victim.get("phone") or "",
        "email": victim["email"],
        "home_police_station": resident_stn["name"],
    }
    notified_list = [nearest_stn["name"]]
    if resident_stn["id"] != nearest_stn["id"]:
        notified_list.append(resident_stn["name"])
    dual_routing = {
        "nearest_station_id": nearest_stn["id"],
        "nearest_station_name": nearest_stn["name"],
        "nearest_station_short": nearest_stn["short_name"],
        "nearest_distance_km": dist_km,
        "nearest_incharge": nearest_stn.get("incharge", ""),
        "resident_station_id": resident_stn["id"],
        "resident_station_name": resident_stn["name"],
        "resident_station_short": resident_stn["short_name"],
        "routing_method": routing_method,
        "in_pilot_area": in_pilot_area,
        "geofence_status": geo_status,
        "out_of_area_warning": None,
        "notified_stations": notified_list,
    }

    if target_id not in active_targets:
        active_targets[target_id] = {"ws": None, "native_ws": None, "meta": {}}
    meta = active_targets[target_id]["meta"]
    meta.update({
        "targetId": target_id,
        "incident_id": inc_id,
        "citizen_id": citizen_id,
        "sos_active": True,
        "is_drill": is_drill,
        "status": inc_status,
        "ack_deadline_at": ack_deadline,
        "gps": gps_obj,
        "battery": {"level": latest["bat"], "charging": False} if latest.get("bat") is not None else meta.get("battery"),
        "citizen_profile": cit_profile,
        "dual_dispatch": dual_routing,
        "last_beacon_packet": latest_signed_packet,
    })

    beacon_msg = json.dumps({
        "type": "sos_beacon",
        "targetId": target_id,
        "incident_id": inc_id,
        "is_sos": True,
        "is_drill": is_drill,
        "ble_relayed": bool(relayer_actor),
        "relay_source": "BLE Community Relay" if relayer_actor else "Direct Low-Network",
        "packet": latest_signed_packet,
        "packets": signed_packets,
        "decoded": latest_decoded,
        "gps": gps_obj,
        "battery": meta.get("battery"),
        "citizen_profile": cit_profile,
        "dual_dispatch": dual_routing,
    })
    for ctrl, ctrl_info in list(controller_sockets.items()):
        if is_controller_authorized_for_target(ctrl_info, meta):
            seen_set = ctrl_info.setdefault("seen_targets", set())
            try:
                if target_id not in seen_set:
                    await ctrl.send_text(json.dumps({
                        "type": "target_joined",
                        "targetId": target_id,
                        "meta": meta,
                    }))
                    seen_set.add(target_id)
                await ctrl.send_text(beacon_msg)
            except Exception:
                controller_sockets.pop(ctrl, None)

    return {
        "success": True,
        "routed": True,
        "target_id": target_id,
        "incident_id": inc_id,
        "accepted_count": len(signed_packets),
        "packet": latest_signed_packet,
        "decoded": latest_decoded,
        "dual_dispatch": dual_routing,
    }, None


@app.post("/api/sos/beacon")
async def ingest_low_network_beacon(request: Request):
    """Ingests ultra-compact SJG1 location beacons sent by a citizen phone on very weak/intermittent internet."""
    ip = get_client_ip(request)
    try:
        raw_body = await request.body()
        if len(raw_body) > WS_MAX_MSG_BYTES:
            return JSONResponse(status_code=413, content={"success": False, "error": "Beacon payload too large."})
        data = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse(status_code=400, content={"success": False, "error": "Invalid JSON body."})

    token = _extract_bearer_token(request, str(data.get("token") or ""))
    device_id = (request.headers.get("x-device-id") or str(data.get("device_id") or "")).strip() or None
    citizen = sajag_db.verify_citizen_jwt(token, SERVER_SECRET, expected_device_id=device_id) if token else None
    if not citizen:
        sajag_db.log_audit("BEACON_DENIED", ip=ip, detail="invalid citizen JWT")
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized: Valid citizen token required."})

    raw_packets = data.get("packets")
    if raw_packets is None:
        single = data.get("packet") or data.get("p")
        raw_packets = [single] if single else []
    if not isinstance(raw_packets, list) or not raw_packets:
        return JSONResponse(status_code=400, content={"success": False, "error": "At least one SJG1 beacon packet is required."})
    if len(raw_packets) > 50:
        return JSONResponse(status_code=400, content={"success": False, "error": "Maximum 50 queued beacon packets per request."})

    decoded_list = []
    for pkt in raw_packets:
        dec, _ = decode_sajag_beacon(str(pkt or ""))
        if dec:
            decoded_list.append(dec)
    if not decoded_list:
        return JSONResponse(status_code=400, content={"success": False, "error": "No valid SJG1 beacon packets found."})

    res, err_resp = await _dispatch_citizen_beacon_packets(
        victim=citizen,
        decoded_list=decoded_list,
        ip=ip,
        preferred_target_id=str(decoded_list[-1].get("tid") or data.get("target_id") or "").strip(),
        force_drill=bool(data.get("is_drill")),
        relayer_actor=None,
    )
    return err_resp if err_resp is not None else res


@app.post("/api/sos/beacon/relay")
async def relay_ble_beacon_endpoint(request: Request):
    """
    Allows another authenticated Sajag user or officer's phone to upload BLE-captured SJG1 beacons
    on behalf of an unconscious/dead-zone victim without exposing victim PII back to the relayer.
    """
    ip = get_client_ip(request)
    try:
        raw_body = await request.body()
        if len(raw_body) > WS_MAX_MSG_BYTES:
            return JSONResponse(status_code=413, content={"success": False, "error": "Relay payload too large."})
        data = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse(status_code=400, content={"success": False, "error": "Invalid JSON body."})

    token = _extract_bearer_token(request, str(data.get("token") or ""))
    device_id = (request.headers.get("x-device-id") or str(data.get("device_id") or "")).strip() or None
    relayer_actor = None
    citizen_relayer = sajag_db.verify_citizen_jwt(token, SERVER_SECRET, expected_device_id=device_id) if token else None
    if citizen_relayer:
        relayer_actor = citizen_relayer["citizen_id"]
    else:
        police_relayer = verify_police_token(token) if token else None
        if police_relayer:
            relayer_actor = police_relayer["officer_id"]
    if not relayer_actor:
        sajag_db.log_audit("BEACON_RELAY_DENIED", ip=ip, detail="invalid relayer token")
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized: Valid Sajag user or officer token required to relay."})

    ok_rl, retry_rl = sajag_db.check_and_record_rate_limit(f"ble_relay:{relayer_actor}", 30, 60, record_hit=True)
    if not ok_rl:
        return JSONResponse(status_code=429, headers={"Retry-After": str(retry_rl)}, content={"success": False, "error": "Relay rate limit exceeded."})

    raw_packets = data.get("packets")
    if raw_packets is None:
        single = data.get("packet") or data.get("p")
        raw_packets = [single] if single else []
    if not isinstance(raw_packets, list) or not raw_packets:
        return JSONResponse(status_code=400, content={"success": False, "error": "At least one SJG1 beacon packet is required."})
    if len(raw_packets) > 50:
        return JSONResponse(status_code=400, content={"success": False, "error": "Maximum 50 relayed beacon packets per request."})

    grouped: dict[str, list] = {}
    ignored = 0
    for pkt in raw_packets:
        dec, _ = decode_sajag_beacon(str(pkt or ""))
        if not dec or not dec.get("cid"):
            ignored += 1
            continue
        grouped.setdefault(dec["cid"].upper(), []).append(dec)

    relayed_count = 0
    for victim_cid, pkts in grouped.items():
        victim = sajag_db.get_citizen(victim_cid)
        if not victim:
            ignored += len(pkts)
            continue
        res, err_resp = await _dispatch_citizen_beacon_packets(
            victim=victim,
            decoded_list=pkts,
            ip=ip,
            relayer_actor=relayer_actor,
        )
        if res and res.get("success"):
            relayed_count += int(res.get("accepted_count") or len(pkts))
        else:
            ignored += len(pkts)

    # Zero victim PII is returned to the helper phone
    return {
        "success": True,
        "relayed_count": relayed_count,
        "ignored_count": ignored,
    }


@app.post("/api/police/decode-beacon")
async def decode_beacon_for_police(request: Request):
    """Decodes and verifies an SJG1 low-network location beacon for display on the police dashboard map."""
    ip = get_client_ip(request)
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
    try:
        data = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"success": False, "error": "Invalid JSON body."})

    raw_packet = str(data.get("packet") or data.get("p") or "").strip()
    decoded, err = decode_sajag_beacon(raw_packet)
    if not decoded:
        return JSONResponse(status_code=400, content={"success": False, "error": err or "Invalid SJG1 beacon packet."})

    lat = decoded["lat"]
    lng = decoded["lng"]
    in_pilot_area, geo_status = evaluate_geofence(lat, lng)
    citizen_obj = sajag_db.get_citizen(decoded["cid"]) if decoded.get("cid") else None
    resident_stn = resolve_station(citizen_obj["resident_station_id"]) if citizen_obj else None

    if geo_status == "outside_kaimur":
        sajag_db.log_audit("BEACON_DECODED_OUTSIDE", actor=officer["officer_id"], ip=ip, detail=f"lat={lat}, lng={lng}")
        return {
            "success": True,
            "routed": False,
            "geofence_status": "outside_kaimur",
            "out_of_area_msg": "pilot covers only Kaimur, call 112 now",
            "decoded": decoded,
            "hmac_valid": decoded["hmac_valid"],
        }

    nearest_stn, dist_km, routing_method = route_station_for_gps(lat, lng, fallback_stn=resident_stn)
    if citizen_obj and resident_stn and nearest_stn:
        if not _is_officer_authorized_for_incident(
            officer,
            {"nearest_station_id": nearest_stn["id"], "resident_station_id": resident_stn["id"]},
        ):
            return JSONResponse(status_code=403, content={"success": False, "error": "Forbidden for this station"})

    sajag_db.log_audit(
        "BEACON_DECODED",
        actor=officer["officer_id"],
        ip=ip,
        detail=f"cid={decoded.get('cid') or '-'}, lat={lat}, lng={lng}, hmac={decoded['hmac_valid']}",
    )
    return {
        "success": True,
        "routed": True,
        "geofence_status": geo_status,
        "in_pilot_area": in_pilot_area,
        "packet": raw_packet,
        "decoded": decoded,
        "hmac_valid": decoded["hmac_valid"],
        "citizen_name": citizen_obj["name"] if citizen_obj else "Citizen Beacon",
        "citizen_email": citizen_obj["email"] if citizen_obj else "",
        "gps": {
            "lat": lat,
            "lng": lng,
            "accuracy": decoded["acc"],
            "speed": decoded["spd"],
            "heading": decoded["hdg"],
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(decoded["ts"])),
            "beacon_mode": True,
        },
        "dual_dispatch": {
            "nearest_station_id": nearest_stn["id"] if nearest_stn else None,
            "nearest_station_name": nearest_stn["name"] if nearest_stn else None,
            "nearest_station_short": nearest_stn["short_name"] if nearest_stn else None,
            "nearest_distance_km": dist_km,
            "resident_station_id": resident_stn["id"] if resident_stn else None,
            "resident_station_name": resident_stn["name"] if resident_stn else None,
            "resident_station_short": resident_stn["short_name"] if resident_stn else None,
            "routing_method": routing_method,
        },
    }


@app.get("/api/police/audit/verify")
async def verify_audit_chain_endpoint(request: Request):
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})
    valid, count, broken_id = sajag_db.verify_audit_chain()
    return {"success": True, "valid": valid, "count": count, "broken_id": broken_id}


@app.get("/api/webrtc/ice-config")
async def get_webrtc_ice_config(request: Request):
    token = _extract_bearer_token(request)
    device_id = (request.headers.get("x-device-id") or "").strip() or None
    actor_id = None
    role = None

    police = verify_police_token(token) if token else None
    if police:
        actor_id = police["officer_id"]
        role = "police"
    else:
        citizen = sajag_db.verify_citizen_jwt(token, SERVER_SECRET, expected_device_id=device_id) if token else None
        if citizen:
            actor_id = citizen["citizen_id"]
            role = "citizen"

    if not actor_id:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized: Valid token required for ICE config."})

    turn_secret = get_turn_secret()
    turn_host = get_turn_host()
    turn_port = get_turn_port()
    turn_tls_port = get_turn_tls_port()
    ttl = get_turn_ttl_seconds()

    ice_servers = []
    if turn_secret:
        username, credential, _ = generate_turn_rest_credentials(actor_id, turn_secret, ttl_seconds=ttl)
        ice_servers.append({
            "urls": [
                f"turn:{turn_host}:{turn_port}?transport=udp",
                f"turn:{turn_host}:{turn_port}?transport=tcp",
            ],
            "username": username,
            "credential": credential,
        })
        # Restrictive-network fallback over TCP/443 and TLS/443
        ice_servers.append({
            "urls": [
                f"turn:{turn_host}:{turn_tls_port}?transport=tcp",
                f"turns:{turn_host}:{turn_tls_port}?transport=tcp",
            ],
            "username": username,
            "credential": credential,
        })
        STREAM_METRICS["turn_credentials_issued"] += 1

    stun_env = (os.environ.get("STUN_URL") or "").strip()
    custom_turn_host = bool((os.environ.get("TURN_HOST") or "").strip() or turn_secret)
    if stun_env:
        stun_urls = [u.strip() for u in stun_env.split(",") if u.strip()]
    elif custom_turn_host:
        stun_urls = [f"stun:{turn_host}:{turn_port}"]
    else:
        # When self-hosted coturn isn't configured yet (e.g. Render demo), provide working public STUN servers
        stun_urls = [
            "stun:stun.l.google.com:19302",
            "stun:stun1.l.google.com:19302",
            "stun:stun.cloudflare.com:3478",
        ]
    ice_servers.append({"urls": stun_urls})

    return {
        "success": True,
        "role": role,
        "turn_enabled": bool(turn_secret),
        "ttl_seconds": ttl,
        "iceCandidatePoolSize": 4,
        "iceServers": ice_servers,
        "adaptive_profile": {
            "width": 640,
            "height": 360,
            "fps": 15,
            "max_bitrate_bps": 700000,
            "fair_bitrate_bps": 350000,
            "audio_gps_fallback": True,
        },
    }


@app.get("/api/police/metrics")
async def get_server_metrics(request: Request):
    officer = _extract_police_from_request(request)
    if not officer:
        return JSONResponse(status_code=401, content={"success": False, "error": "Unauthorized"})

    per_target = {}
    est_bw_kbps = 0.0
    reported_bytes = 0
    turn_active = 0
    active_sos_count = 0

    for t_id, t_entry in active_targets.items():
        meta = t_entry.get("meta") or {}
        if meta.get("sos_active"):
            active_sos_count += 1
        ns = meta.get("network_stats") or {}
        bw = float(ns.get("bitrate_kbps") or 0.0)
        est_bw_kbps += bw
        reported_bytes += int(ns.get("bytes_sent") or 0)
        if ns.get("using_turn"):
            turn_active += 1
        per_target[t_id] = {
            "incident_id": meta.get("incident_id"),
            "sos_active": bool(meta.get("sos_active")),
            "quality": ns.get("quality", "unknown"),
            "mode": ns.get("mode", "standby"),
            "bitrate_kbps": round(bw, 1),
            "rtt_ms": ns.get("rtt_ms"),
            "packet_loss_pct": ns.get("packet_loss_pct"),
            "using_turn": bool(ns.get("using_turn", False)),
        }

    return {
        "success": True,
        "concurrent_streams": active_sos_count,
        "connected_targets": len(active_targets),
        "connected_controllers": len(controller_sockets),
        "total_streams_started": STREAM_METRICS["total_streams_started"],
        "estimated_bandwidth_kbps": round(est_bw_kbps, 2),
        "total_bytes_relayed": STREAM_METRICS["ws_bytes_received"] + STREAM_METRICS["ws_bytes_sent"] + reported_bytes,
        "ws_bytes_received": STREAM_METRICS["ws_bytes_received"],
        "ws_bytes_sent": STREAM_METRICS["ws_bytes_sent"],
        "turn_credentials_issued": STREAM_METRICS["turn_credentials_issued"],
        "turn_active_streams": turn_active,
        "per_target": per_target,
    }


@app.get("/api/health")
async def health_check():
    try:
        with sajag_db.get_session() as sess:
            sess.execute(text("SELECT 1"))
        return {
            "status": "healthy",
            "database": "ok",
            "district": get_district_name(),
        }
    except Exception as exc:
        print(f"[ERROR] /api/health DB check failed: {exc}")
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "database": "error"},
        )

# WebSockets
@app.websocket("/ws/target")
@app.websocket("/ws/target/{explicit_target_id}")
async def target_endpoint(websocket: WebSocket, explicit_target_id: str = None):
    ip = get_client_ip(websocket)
    token = websocket.query_params.get("token")
    if not token:
        auth_header = websocket.headers.get("authorization") or ""
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
    device_id = (websocket.query_params.get("device_id") or websocket.headers.get("x-device-id") or "").strip() or None

    citizen = sajag_db.verify_citizen_jwt(token, SERVER_SECRET, expected_device_id=device_id) if token else None
    if not citizen:
        sajag_db.log_audit("CITIZEN_WS_DENIED", ip=ip, detail="missing or invalid citizen JWT")
        await websocket.close(code=4001, reason="Unauthorized: Valid citizen token required")
        return

    citizen_id = citizen["citizen_id"]
    resident_stn = resolve_station(citizen["resident_station_id"]) or DISTRICT_STATIONS[0]
    server_profile = {
        "citizen_id": citizen_id,
        "name": citizen["name"],
        "phone": citizen.get("phone") or "",
        "email": citizen["email"],
        "home_police_station": resident_stn["name"],
    }

    await websocket.accept()
    target_id = explicit_target_id if explicit_target_id else f"SOS-{uuid.uuid4().hex[:6].upper()}"
    is_native_aux = False

    if explicit_target_id and explicit_target_id in active_targets:
        existing_entry = active_targets[explicit_target_id]
        existing_owner = existing_entry.get("meta", {}).get("citizen_id")
        if existing_owner and existing_owner != citizen_id:
            await websocket.close(code=4003, reason="Forbidden: Target ID owned by another citizen")
            return
        is_native_aux = True
        existing_entry["native_ws"] = websocket
        print(f"[+] Native Background Channel attached for {target_id} ({citizen_id})")
    else:
        active_targets[target_id] = {
            "ws": websocket,
            "native_ws": None,
            "meta": {
                "targetId": target_id,
                "citizen_id": citizen_id,
                "sos_active": False,
                "is_drill": False,
                "gps": None,
                "battery": None,
                "camera": "user",
                "citizen_profile": server_profile,
                "dual_dispatch": None
            }
        }
        sajag_db.log_audit("CITIZEN_WS_CONNECTED", actor=citizen_id, ip=ip, detail=f"target={target_id}")

    # Send assigned target ID back to citizen
    await websocket.send_text(json.dumps({"type": "target_init", "targetId": target_id}))
    await websocket.send_text(json.dumps({"type": "init", "targetId": target_id}))

    msg_timestamps: deque = deque()

    try:
        while True:
            raw_data = await websocket.receive_text()
            raw_size = len(raw_data.encode("utf-8"))
            STREAM_METRICS["ws_bytes_received"] += raw_size

            # Enforce max message size (64 KB)
            if raw_size > WS_MAX_MSG_BYTES:
                sajag_db.log_audit("CITIZEN_WS_OVERSIZE", actor=citizen_id, ip=ip, detail=f"bytes={len(raw_data.encode('utf-8'))}")
                try:
                    await websocket.send_text(json.dumps({"type": "error", "error": "Message exceeds 64 KB size limit."}))
                except Exception:
                    pass
                await websocket.close(code=1009, reason="Message exceeds 64 KB limit")
                break

            # Enforce max messages/sec per socket
            now_mono = time.monotonic()
            while msg_timestamps and now_mono - msg_timestamps[0] >= 1.0:
                msg_timestamps.popleft()
            if len(msg_timestamps) >= WS_MAX_MSGS_PER_SEC:
                try:
                    await websocket.send_text(json.dumps({"type": "rate_limited", "error": "Too many messages per second."}))
                except Exception:
                    pass
                continue
            msg_timestamps.append(now_mono)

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
                meta["connection_lost"] = False

                # Always load authoritative profile & resident station from DB (ignore client home_police_station/citizen_profile!)
                db_citizen = sajag_db.get_citizen(citizen_id) or citizen
                resident_stn = resolve_station(db_citizen["resident_station_id"]) or DISTRICT_STATIONS[0]
                meta["citizen_profile"] = {
                    "citizen_id": db_citizen["citizen_id"],
                    "name": db_citizen["name"],
                    "phone": db_citizen.get("phone") or "",
                    "email": db_citizen["email"],
                    "home_police_station": resident_stn["name"],
                }

                if "gps" in msg and msg["gps"]:
                    meta["gps"] = msg["gps"]

                wants_drill = bool(msg.get("is_drill") is True or msg.get("mode") == "drill")
                wants_sos = (
                    msg_type in ("sos_alert", "sos_activated", "sos_trigger", "emergency")
                    or msg.get("is_sos") is True
                )

                if msg_type in ("sos_cancelled", "sos_stop", "stop_sos"):
                    meta["sos_active"] = False
                    meta["is_drill"] = False
                    msg["type"] = "sos_cancelled"
                    msg["sos_active"] = False
                    msg["is_drill"] = False
                    if meta.get("incident_id"):
                        closed_inc_id = meta["incident_id"]
                        sajag_db.close_incident(closed_inc_id, actor=citizen_id, reason="sos_stop")
                        sajag_db.log_audit(
                            "SOS_STOPPED",
                            actor=citizen_id,
                            ip=ip,
                            detail=f"incident={closed_inc_id}, target={target_id}",
                        )
                        meta["incident_id"] = None
                        meta["status"] = "closed"
                elif wants_sos:
                    was_sos = bool(meta.get("sos_active"))
                    if not was_sos:
                        allowed_sos, retry_sos = sajag_db.check_and_record_rate_limit(
                            f"citizen_sos:{citizen_id}",
                            SOS_RATE_LIMIT_COUNT,
                            SOS_RATE_LIMIT_WINDOW_SECONDS,
                            record_hit=True,
                        )
                        if not allowed_sos:
                            sajag_db.log_audit("SOS_RATE_LIMITED", actor=citizen_id, ip=ip, detail=f"retry_after={retry_sos}")
                            try:
                                await websocket.send_text(json.dumps({
                                    "type": "sos_rate_limited",
                                    "error": f"SOS rate limit exceeded (max {SOS_RATE_LIMIT_COUNT} per 10 minutes).",
                                    "retry_after": retry_sos
                                }))
                            except Exception:
                                pass
                            continue
                        STREAM_METRICS["total_streams_started"] += 1
                        sajag_db.log_audit(
                            "SOS_DRILL_TRIGGERED" if wants_drill else "SOS_TRIGGERED",
                            actor=citizen_id,
                            ip=ip,
                            detail=f"target={target_id}, station={resident_stn['id']}"
                        )

                    meta["sos_active"] = True
                    meta["is_drill"] = wants_drill or bool(meta.get("is_drill"))
                    if msg_type in ("sos_alert", "sos_activated", "sos_trigger", "emergency"):
                        msg["type"] = "sos_alert"
                    msg["sos_active"] = True
                    msg["is_drill"] = meta["is_drill"]
                    if "crash_telemetry" in msg:
                        meta["crash_telemetry"] = msg["crash_telemetry"]
                else:
                    if msg_type == "gps_update" and "crash_telemetry" in msg:
                        meta["crash_telemetry"] = msg["crash_telemetry"]
                    elif msg_type == "battery_update" and "battery" in msg:
                        meta["battery"] = msg["battery"]
                    elif msg_type == "camera_info" and "camera" in msg:
                        meta["camera"] = msg["camera"]
                    elif msg_type == "webrtc_stats":
                        meta["network_stats"] = {
                            "bitrate_kbps": float(msg.get("bitrate_kbps") or 0.0),
                            "rtt_ms": msg.get("rtt_ms"),
                            "packet_loss_pct": msg.get("packet_loss_pct"),
                            "quality": str(msg.get("quality") or "good"),
                            "mode": str(msg.get("mode") or "video_360p"),
                            "using_turn": bool(msg.get("using_turn", False)),
                            "bytes_sent": int(msg.get("bytes_sent") or 0),
                            "updated_at": time.time(),
                        }

                # Compute Dynamic Dual-Station Police Routing using DB resident_stn + live GPS
                lat = meta.get("gps", {}).get("lat") if meta.get("gps") else None
                lng = meta.get("gps", {}).get("lng") if meta.get("gps") else None

                in_pilot_area, geo_status = evaluate_geofence(lat, lng)

                if geo_status == "outside_kaimur":
                    # Outside Kaimur District: do NOT route to any station; tell citizen to call 112
                    if meta.get("incident_id"):
                        sajag_db.close_incident(meta["incident_id"], actor=citizen_id, reason="outside_kaimur")
                        meta["incident_id"] = None
                    meta["sos_active"] = False
                    meta["is_drill"] = False
                    dual_routing = {
                        "nearest_station_id": None,
                        "nearest_station_name": None,
                        "nearest_station_short": None,
                        "nearest_distance_km": None,
                        "nearest_incharge": None,
                        "resident_station_id": None,
                        "resident_station_name": None,
                        "resident_station_short": None,
                        "routing_method": None,
                        "in_pilot_area": False,
                        "geofence_status": "outside_kaimur",
                        "out_of_area_warning": "pilot covers only Kaimur, call 112 now",
                        "notified_stations": [],
                    }
                    meta["dual_dispatch"] = dual_routing
                    msg["dual_dispatch"] = dual_routing
                    msg["sos_active"] = False
                    msg["is_drill"] = False
                    sajag_db.log_audit(
                        "GEOFENCE_OUTSIDE_KAIMUR",
                        actor=citizen_id,
                        ip=ip,
                        detail=f"target={target_id}, lat={lat}, lng={lng}",
                    )
                    try:
                        await websocket.send_text(json.dumps({
                            "type": "out_of_pilot_area",
                            "message": "pilot covers only Kaimur, call 112 now",
                            "in_pilot_area": False,
                            "geofence_status": "outside_kaimur",
                        }))
                        await websocket.send_text(json.dumps({
                            "type": "dual_dispatch_info",
                            "dual_dispatch": dual_routing,
                        }))
                    except Exception:
                        pass
                else:
                    nearest_stn, dist_km, routing_method = route_station_for_gps(lat, lng, fallback_stn=resident_stn)

                    # Persist active SOS incident & GPS/crash timeline events to SQLite (SQLAlchemy)
                    if meta.get("sos_active"):
                        if not meta.get("incident_id"):
                            inc_row = sajag_db.create_incident(
                                target_id=target_id,
                                citizen_id=citizen_id,
                                citizen_name=db_citizen["name"],
                                citizen_phone="",
                                nearest_station_id=nearest_stn["id"],
                                resident_station_id=resident_stn["id"],
                                is_drill=bool(meta.get("is_drill")),
                                ack_timeout_seconds=get_ack_timeout_seconds(),
                                lat=lat,
                                lng=lng,
                                accuracy=meta.get("gps", {}).get("accuracy") if meta.get("gps") else None,
                                crash_telemetry=meta.get("crash_telemetry"),
                            )
                            meta["incident_id"] = inc_row["incident_id"]
                            meta["ack_deadline_at"] = inc_row["ack_deadline_at"]
                            meta["status"] = inc_row["status"]
                        elif lat is not None and lng is not None:
                            sajag_db.update_incident_routing_and_gps(
                                incident_id=meta["incident_id"],
                                nearest_station_id=nearest_stn["id"],
                                resident_station_id=resident_stn["id"],
                                lat=lat,
                                lng=lng,
                                accuracy=meta.get("gps", {}).get("accuracy") if meta.get("gps") else None,
                                crash_telemetry=meta.get("crash_telemetry"),
                                record_gps_event=(msg_type in ("gps_update", "sos_alert", "sos_trigger")),
                                actor=citizen_id,
                            )
                    msg["incident_id"] = meta.get("incident_id")
                    msg["ack_deadline_at"] = meta.get("ack_deadline_at")
                    msg["status"] = meta.get("status")

                    notified_list = [nearest_stn["name"]]
                    if resident_stn["id"] != nearest_stn["id"]:
                        notified_list.append(resident_stn["name"])

                    n_verified = bool(nearest_stn.get("verified_with_sp", False))
                    r_verified = bool(resident_stn.get("verified_with_sp", False))
                    dual_routing = {
                        "nearest_station_id": nearest_stn["id"],
                        "nearest_station_name": nearest_stn["name"],
                        "nearest_station_short": nearest_stn["short_name"],
                        "nearest_distance_km": dist_km,
                        "nearest_location_verified": n_verified,
                        "nearest_incharge": nearest_stn.get("incharge", ""),
                        "resident_station_id": resident_stn["id"],
                        "resident_station_name": resident_stn["name"],
                        "resident_station_short": resident_stn["short_name"],
                        "resident_location_verified": r_verified,
                        "routing_method": routing_method,
                        "in_pilot_area": in_pilot_area,
                        "geofence_status": geo_status,
                        "out_of_area_warning": (
                            None
                            if geo_status == "inside_kaimur"
                            else "GPS location unavailable; cannot confirm Kaimur pilot boundary."
                        ),
                        "notified_stations": notified_list,
                    }
                    meta["dual_dispatch"] = dual_routing
                    msg["dual_dispatch"] = dual_routing
                    msg["citizen_profile"] = meta["citizen_profile"]
                    msg["is_drill"] = bool(meta.get("is_drill"))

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
                            STREAM_METRICS["ws_bytes_sent"] += len(payload.encode("utf-8"))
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
                meta = target_entry.get("meta") or {}
                if meta.get("sos_active"):
                    # Keep open SOS incidents visible on Police Dashboards until Stop SOS or Officer Close
                    meta["connection_lost"] = True
                    print(f"[!] Citizen socket dropped during active SOS ({target_id}); keeping incident active for auto-sync/beacons.")
                else:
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


def _build_meta_from_incident_row(inc: dict) -> dict:
    nearest_stn = resolve_station(inc.get("nearest_station_id")) or DISTRICT_STATIONS[0]
    resident_stn = resolve_station(inc.get("resident_station_id")) or nearest_stn
    gps = None
    if inc.get("last_lat") is not None and inc.get("last_lng") is not None:
        gps = {"lat": inc["last_lat"], "lng": inc["last_lng"], "accuracy": inc.get("last_accuracy") or 20}
    dist_km = 0.0
    if gps:
        dist_km = round(haversine_km(gps["lat"], gps["lng"], nearest_stn["lat"], nearest_stn["lng"]), 2)
    return {
        "targetId": inc["target_id"],
        "incident_id": inc["incident_id"],
        "citizen_id": inc.get("citizen_id"),
        "sos_active": True,
        "is_drill": bool(inc.get("is_drill")),
        "status": inc.get("status"),
        "ack_deadline_at": inc.get("ack_deadline_at"),
        "acknowledged_at": inc.get("acknowledged_at"),
        "acknowledged_by": inc.get("acknowledged_by"),
        "acknowledged_station_id": inc.get("acknowledged_station_id"),
        "escalated_at": inc.get("escalated_at"),
        "escalated_contacts": inc.get("escalated_contacts") or [],
        "gps": gps,
        "battery": None,
        "camera": "user",
        "crash_telemetry": inc.get("crash_telemetry"),
        "citizen_profile": {
            "citizen_id": inc.get("citizen_id"),
            "name": inc.get("citizen_name") or "Citizen",
            "home_police_station": resident_stn["name"],
        },
        "dual_dispatch": {
            "nearest_station_id": nearest_stn["id"],
            "nearest_station_name": nearest_stn["name"],
            "nearest_station_short": nearest_stn["short_name"],
            "nearest_distance_km": dist_km,
            "nearest_incharge": nearest_stn.get("incharge"),
            "resident_station_id": resident_stn["id"],
            "resident_station_name": resident_stn["name"],
            "resident_station_short": resident_stn["short_name"],
            "in_pilot_area": True,
            "out_of_area_warning": None,
            "notified_stations": [nearest_stn["name"]] if nearest_stn["id"] == resident_stn["id"] else [nearest_stn["name"], resident_stn["name"]],
        },
    }


def restore_open_incidents_from_db() -> int:
    """Restores unclosed incidents from SQLite into active_targets on server restart."""
    open_rows = sajag_db.list_incidents(station_id="STN-DISTRICT-HQ", include_closed=False, limit=200)
    restored = 0
    for inc in open_rows:
        t_id = inc["target_id"]
        if t_id in active_targets:
            continue
        active_targets[t_id] = {
            "ws": None,
            "native_ws": None,
            "meta": _build_meta_from_incident_row(inc),
        }
        restored += 1
    return restored


async def _incident_escalation_and_purge_watcher():
    purge_ticks = 0
    while True:
        await asyncio.sleep(2)
        try:
            await process_overdue_escalations_once()
        except Exception as exc:
            print(f"[!] Escalation watcher error: {exc}")
        purge_ticks += 1
        if purge_ticks >= 1800:  # Every ~1 hour
            purge_ticks = 0
            try:
                sajag_db.purge_expired_evidence()
            except Exception as exc:
                print(f"[!] Evidence purge error: {exc}")


@app.on_event("startup")
async def _start_background_tasks():
    sajag_db.init_db()
    validate_stations_config(DISTRICT_STATIONS)
    sajag_db.sync_stations_to_db(DISTRICT_STATIONS)
    sajag_db.purge_expired_evidence()
    restored = restore_open_incidents_from_db()
    if restored:
        print(f"[+] Restored {restored} persisted open incident(s) from SQLite")
    asyncio.create_task(_controller_revocation_watcher())
    asyncio.create_task(_incident_escalation_and_purge_watcher())


async def _broadcast_stream_viewers(target_id: str) -> None:
    t_entry = active_targets.get(target_id)
    if not t_entry:
        return
    meta = t_entry.get("meta") or {}
    viewers_map = meta.get("active_viewers") or {}
    payload = json.dumps({
        "type": "stream_viewers",
        "targetId": target_id,
        "incident_id": meta.get("incident_id"),
        "viewers": list(viewers_map.values()),
    })
    for ctrl, ctrl_info in list(controller_sockets.items()):
        if is_controller_authorized_for_target(ctrl_info, meta):
            try:
                await ctrl.send_text(payload)
            except Exception:
                controller_sockets.pop(ctrl, None)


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
        "officer_name": auth_data.get("officer_name") or auth_data["officer_id"],
        "station_id": station["id"],
        "station_name": station["name"],
        "exp": auth_data.get("exp"),
        "seen_targets": set(),
        "viewing_targets": set(),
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
            msg_type = msg.get("type")

            if msg_type == "incident_ack":
                inc_id = msg.get("incident_id") or (active_targets.get(target_id, {}).get("meta", {}).get("incident_id") if target_id else None)
                if inc_id:
                    inc = sajag_db.get_incident(inc_id)
                    if inc and _is_officer_authorized_for_incident(controller_info, inc):
                        updated = sajag_db.acknowledge_incident(inc_id, auth_data["officer_id"], station["id"], ip=ip)
                        t_entry = active_targets.get(inc["target_id"])
                        if t_entry and updated:
                            t_entry["meta"]["acknowledged_at"] = updated["acknowledged_at"]
                            t_entry["meta"]["acknowledged_by"] = updated["acknowledged_by"]
                            t_entry["meta"]["acknowledged_station_id"] = updated["acknowledged_station_id"]
                            t_entry["meta"]["status"] = updated["status"]
                        ack_payload = json.dumps({
                            "type": "incident_acknowledged",
                            "incident_id": updated["incident_id"],
                            "targetId": updated["target_id"],
                            "acknowledged_by": updated["acknowledged_by"],
                            "acknowledged_station_id": updated["acknowledged_station_id"],
                            "acknowledged_at": updated["acknowledged_at"],
                        })
                        for ctrl in list(controller_sockets.keys()):
                            try:
                                await ctrl.send_text(ack_payload)
                            except Exception:
                                controller_sockets.pop(ctrl, None)
                continue

            # Forward signaling / dispatch commands ONLY if this Thana is authorized for that target
            if target_id and target_id in active_targets:
                target_entry = active_targets[target_id]
                if not is_controller_authorized_for_target(controller_info, target_entry["meta"]):
                    print(f"[!] Privacy Block: {station['id']} tried accessing unauthorized target {target_id}")
                    continue

                if msg_type == "request_offer":
                    inc_id = target_entry.get("meta", {}).get("incident_id")
                    viewers_map = target_entry.setdefault("meta", {}).setdefault("active_viewers", {})
                    viewers_map[controller_id] = {
                        "controller_id": controller_id,
                        "officer_id": auth_data["officer_id"],
                        "officer_name": controller_info.get("officer_name"),
                        "station_id": station["id"],
                        "station_name": station["short_name"],
                        "opened_at": time.time(),
                    }
                    controller_info["viewing_targets"].add(target_id)
                    await _broadcast_stream_viewers(target_id)
                    if inc_id:
                        sajag_db.record_incident_event(
                            incident_id=inc_id,
                            event_type="stream_open",
                            actor=auth_data["officer_id"],
                            station_id=station["id"],
                            detail={"target_id": target_id, "controller_id": controller_id},
                        )
                    sajag_db.log_audit(
                        "STREAM_OPENED",
                        actor=auth_data["officer_id"],
                        ip=ip,
                        detail=f"incident={inc_id or '-'}, target={target_id}, station={station['id']}",
                    )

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
        for t_id in list(controller_info.get("viewing_targets") or []):
            t_entry = active_targets.get(t_id)
            if t_entry:
                viewers_map = t_entry.get("meta", {}).get("active_viewers")
                if viewers_map and viewers_map.pop(controller_id, None) is not None:
                    try:
                        await _broadcast_stream_viewers(t_id)
                    except Exception:
                        pass
        print(f"[-] Police Thana Terminal Disconnected [{controller_id}]: Officer {auth_data.get('officer_id')}")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)

