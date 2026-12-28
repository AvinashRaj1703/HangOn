import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import jwt
import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import (
    Boolean,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    event,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

KNOWN_WEAK_SECRETS = {
    "",
    "sp-district-pilot-2026",
    "changeme",
    "change-me",
    "secret",
    "default",
    "dev-secret",
    "test-secret",
    "replace-with-32-byte-random-secret",
}

BSA_2023_NOTICE = (
    "Evidence support only; SHA-256 hashes provided for integrity verification. "
    "Legal admissibility requires a certificate under Bharatiya Sakshya Adhiniyam (BSA), 2023 Section 63."
)

_PASSWORD_HASHER = PasswordHasher()
_AUDIT_LOCK = threading.RLock()
_ENGINE_CACHE: Dict[str, Tuple[Engine, sessionmaker]] = {}
_INITIALIZED_PATHS = set()

Base = declarative_base()


class Station(Base):
    __tablename__ = "stations"

    id = Column(String(64), primary_key=True)
    name = Column(String(255), nullable=False)
    short_name = Column(String(128), nullable=False)
    lat = Column(Float, nullable=False)
    lng = Column(Float, nullable=False)
    phone = Column(String(64), nullable=True)
    duty_mobile = Column(String(64), nullable=True)
    pcr_unit = Column(String(128), nullable=True)
    incharge = Column(String(128), nullable=True)
    jurisdiction = Column(Text, nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    updated_at = Column(Float, nullable=False)


class EnrollmentCode(Base):
    __tablename__ = "enrollment_codes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    officer_id = Column(String(64), nullable=False)
    station_id = Column(String(64), nullable=False)
    code_hash = Column(String(64), nullable=False, unique=True)
    expires_at = Column(Float, nullable=False)
    used_at = Column(Float, nullable=True)
    created_at = Column(Float, nullable=False)


class Officer(Base):
    __tablename__ = "officers"

    officer_id = Column(String(64), primary_key=True)
    name = Column(String(255), nullable=False)
    station_id = Column(String(64), nullable=False)
    password_hash = Column(Text, nullable=False)
    totp_secret = Column(String(64), nullable=True)
    status = Column(String(32), nullable=False, default="pending")
    created_at = Column(Float, nullable=False)
    approved_at = Column(Float, nullable=True)
    revoked_at = Column(Float, nullable=True)


class Citizen(Base):
    __tablename__ = "citizens"

    citizen_id = Column(String(64), primary_key=True)
    name = Column(String(255), nullable=False)
    phone = Column(String(64), nullable=True)
    email = Column(String(255), nullable=True)
    resident_station_id = Column(String(64), nullable=False)
    device_id = Column(String(128), nullable=False)
    verified_channel = Column(String(32), nullable=False)
    verified_dest = Column(String(255), nullable=False)
    created_at = Column(Float, nullable=False)
    updated_at = Column(Float, nullable=False)


class Incident(Base):
    __tablename__ = "incidents"

    incident_id = Column(String(64), primary_key=True)
    target_id = Column(String(64), nullable=False, index=True)
    citizen_id = Column(String(64), ForeignKey("citizens.citizen_id"), nullable=True, index=True)
    citizen_name = Column(String(255), nullable=True)
    citizen_phone = Column(String(64), nullable=True)
    nearest_station_id = Column(String(64), nullable=True)
    resident_station_id = Column(String(64), nullable=True)
    status = Column(String(32), nullable=False, default="active", index=True)
    is_drill = Column(Boolean, nullable=False, default=False)
    started_at = Column(Float, nullable=False)
    ended_at = Column(Float, nullable=True)
    ack_deadline_at = Column(Float, nullable=False)
    acknowledged_at = Column(Float, nullable=True)
    acknowledged_by = Column(String(64), nullable=True)
    acknowledged_station_id = Column(String(64), nullable=True)
    escalated_at = Column(Float, nullable=True)
    escalated_contacts_json = Column(Text, nullable=True)
    last_lat = Column(Float, nullable=True)
    last_lng = Column(Float, nullable=True)
    last_accuracy = Column(Float, nullable=True)
    crash_json = Column(Text, nullable=True)
    updated_at = Column(Float, nullable=False)


class IncidentEvent(Base):
    __tablename__ = "incident_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    incident_id = Column(String(64), ForeignKey("incidents.incident_id"), nullable=False, index=True)
    event_type = Column(String(64), nullable=False)
    actor = Column(String(128), nullable=True)
    station_id = Column(String(64), nullable=True)
    lat = Column(Float, nullable=True)
    lng = Column(Float, nullable=True)
    detail_json = Column(Text, nullable=True)
    created_at = Column(Float, nullable=False, index=True)


class EvidenceFile(Base):
    __tablename__ = "evidence_files"

    id = Column(Integer, primary_key=True, autoincrement=True)
    incident_id = Column(String(64), ForeignKey("incidents.incident_id"), nullable=False, index=True)
    file_path = Column(Text, nullable=False)
    media_type = Column(String(128), nullable=False)
    sha256 = Column(String(64), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    created_at = Column(Float, nullable=False)
    expires_at = Column(Float, nullable=False, index=True)
    deleted_at = Column(Float, nullable=True)


class AuditLogEntry(Base):
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_type = Column(String(64), nullable=False, index=True)
    actor = Column(String(128), nullable=True)
    ip = Column(String(64), nullable=True)
    detail = Column(Text, nullable=True)
    created_at = Column(Float, nullable=False, index=True)
    prev_hash = Column(String(64), nullable=False)
    entry_hash = Column(String(64), nullable=False)


class RateLimitEntry(Base):
    __tablename__ = "rate_limits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    bucket_key = Column(String(255), nullable=False)
    created_at = Column(Float, nullable=False)

    __table_args__ = (
        Index("idx_rate_limits_bucket_time", "bucket_key", "created_at"),
    )


class OtpCodeEntry(Base):
    __tablename__ = "otp_codes"

    channel = Column(String(32), primary_key=True)
    destination = Column(String(255), primary_key=True)
    code_hash = Column(String(64), nullable=False)
    expires_at = Column(Float, nullable=False)
    sent_at = Column(Float, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)


def load_local_env() -> None:
    env_path = os.path.join(BASE_DIR, ".env")
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception as exc:
        print(f"[!] Could not load .env: {exc}")


def get_server_secret(require_strong: bool = True) -> str:
    load_local_env()
    secret = (os.environ.get("SERVER_SECRET") or "").strip()
    if require_strong:
        if not secret:
            raise RuntimeError(
                "SERVER_SECRET environment variable is missing. Refusing to start without a strong secret."
            )
        if secret.lower() in KNOWN_WEAK_SECRETS or len(secret) < 32:
            raise RuntimeError(
                "SERVER_SECRET is weak or matches a default value. Provide a random secret of at least 32 characters."
            )
    return secret


def get_db_path() -> str:
    return os.path.abspath(os.environ.get("SAJAG_DB_PATH") or os.path.join(BASE_DIR, "sajag.db"))


def _get_engine_and_factory() -> Tuple[Engine, sessionmaker]:
    db_path = get_db_path()
    cached = _ENGINE_CACHE.get(db_path)
    if cached is not None:
        return cached

    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _connection_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA foreign_keys=ON;")
        cur.close()

    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    _ENGINE_CACHE[db_path] = (engine, factory)
    return engine, factory


def get_session() -> Session:
    init_db()
    _, factory = _get_engine_and_factory()
    return factory()


def get_db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    db_path = get_db_path()
    if db_path in _INITIALIZED_PATHS and os.path.exists(db_path):
        return

    engine, _ = _get_engine_and_factory()
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
                BEFORE UPDATE ON audit_log
                BEGIN
                    SELECT RAISE(ABORT, 'audit_log is append-only');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
                BEFORE DELETE ON audit_log
                BEGIN
                    SELECT RAISE(ABORT, 'audit_log is append-only');
                END;
                """
            )
        )
    _INITIALIZED_PATHS.add(db_path)


def sync_stations_to_db(stations: List[Dict[str, Any]]) -> None:
    init_db()
    now = time.time()
    with get_session() as sess:
        for stn in stations:
            stn_id = str(stn["id"]).strip()
            existing = sess.get(Station, stn_id)
            duty_mobile = str(stn.get("duty_mobile") or stn.get("mobile") or "").strip()
            is_active = bool(stn.get("active", True))
            if existing:
                existing.name = stn["name"]
                existing.short_name = stn["short_name"]
                existing.lat = float(stn["lat"])
                existing.lng = float(stn["lng"])
                existing.phone = str(stn.get("phone") or "").strip()
                existing.duty_mobile = duty_mobile
                existing.pcr_unit = stn.get("pcr_unit") or ""
                existing.incharge = stn.get("incharge") or ""
                existing.jurisdiction = stn.get("jurisdiction") or ""
                existing.active = is_active
                existing.updated_at = now
            else:
                sess.add(
                    Station(
                        id=stn_id,
                        name=stn["name"],
                        short_name=stn["short_name"],
                        lat=float(stn["lat"]),
                        lng=float(stn["lng"]),
                        phone=str(stn.get("phone") or "").strip(),
                        duty_mobile=duty_mobile,
                        pcr_unit=stn.get("pcr_unit") or "",
                        incharge=stn.get("incharge") or "",
                        jurisdiction=stn.get("jurisdiction") or "",
                        active=is_active,
                        updated_at=now,
                    )
                )
        sess.commit()


def hash_password(password: str) -> str:
    return _PASSWORD_HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Exception:
        return False


def hash_enrollment_code(code: str) -> str:
    normalized = code.strip().upper().replace(" ", "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_audit_entry_hash(
    prev_hash: str,
    event_type: str,
    actor: str,
    ip: str,
    detail: str,
    created_at: float,
) -> str:
    canonical = f"{prev_hash}|{created_at:.6f}|{event_type}|{actor}|{ip}|{detail}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def log_audit(event_type: str, actor: str = "", ip: str = "", detail: str = "") -> Optional[str]:
    ts = round(time.time(), 6)
    clean_actor = actor or ""
    clean_ip = ip or ""
    clean_detail = detail or ""
    ts_str = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts))
    print(f"[AUDIT] {ts_str} | event={event_type} | actor={clean_actor or '-'} | ip={clean_ip or '-'} | {clean_detail}")
    try:
        init_db()
        with _AUDIT_LOCK:
            with get_session() as sess:
                last_row = sess.query(AuditLogEntry).order_by(AuditLogEntry.id.desc()).first()
                prev_hash = last_row.entry_hash if last_row else ("0" * 64)
                entry_hash = compute_audit_entry_hash(
                    prev_hash, event_type, clean_actor, clean_ip, clean_detail, ts
                )
                sess.add(
                    AuditLogEntry(
                        event_type=event_type,
                        actor=clean_actor,
                        ip=clean_ip,
                        detail=clean_detail,
                        created_at=ts,
                        prev_hash=prev_hash,
                        entry_hash=entry_hash,
                    )
                )
                sess.commit()
                return entry_hash
    except Exception as exc:
        print(f"[!] Audit DB write failed: {exc}")
        return None


def verify_audit_chain() -> Tuple[bool, int, Optional[int]]:
    init_db()
    with get_session() as sess:
        rows = sess.query(AuditLogEntry).order_by(AuditLogEntry.id.asc()).all()
        expected_prev = "0" * 64
        for row in rows:
            if row.prev_hash != expected_prev:
                return False, len(rows), row.id
            expected_hash = compute_audit_entry_hash(
                row.prev_hash,
                row.event_type,
                row.actor or "",
                row.ip or "",
                row.detail or "",
                float(row.created_at),
            )
            if row.entry_hash != expected_hash:
                return False, len(rows), row.id
            expected_prev = row.entry_hash
        return True, len(rows), None


def check_and_record_rate_limit(
    bucket_key: str,
    max_attempts: int,
    window_seconds: int,
    record_hit: bool = True,
) -> Tuple[bool, int]:
    """Returns (allowed, retry_after_seconds)."""
    now = time.time()
    cutoff = now - window_seconds
    init_db()
    with get_session() as sess:
        sess.query(RateLimitEntry).filter(
            RateLimitEntry.bucket_key == bucket_key,
            RateLimitEntry.created_at < cutoff,
        ).delete(synchronize_session=False)

        rows = (
            sess.query(RateLimitEntry.created_at)
            .filter(RateLimitEntry.bucket_key == bucket_key)
            .order_by(RateLimitEntry.created_at.asc())
            .all()
        )
        if len(rows) >= max_attempts:
            oldest = float(rows[0][0])
            retry_after = max(1, int(oldest + window_seconds - now) + 1)
            sess.commit()
            return False, retry_after
        if record_hit:
            sess.add(RateLimitEntry(bucket_key=bucket_key, created_at=now))
        sess.commit()
    return True, 0


def count_rate_limit_hits(bucket_key: str, window_seconds: int) -> int:
    cutoff = time.time() - window_seconds
    init_db()
    with get_session() as sess:
        sess.query(RateLimitEntry).filter(
            RateLimitEntry.bucket_key == bucket_key,
            RateLimitEntry.created_at < cutoff,
        ).delete(synchronize_session=False)
        cnt = sess.query(RateLimitEntry).filter(RateLimitEntry.bucket_key == bucket_key).count()
        sess.commit()
        return int(cnt)


def clear_rate_limit(bucket_key: str) -> None:
    init_db()
    with get_session() as sess:
        sess.query(RateLimitEntry).filter(RateLimitEntry.bucket_key == bucket_key).delete(
            synchronize_session=False
        )
        sess.commit()


def create_enrollment_code(officer_id: str, station_id: str, hours: int = 48) -> Tuple[str, float]:
    init_db()
    clean_officer = officer_id.strip().upper()
    raw = secrets.token_hex(6).upper()
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}"
    now = time.time()
    expires_at = now + hours * 3600
    with get_session() as sess:
        sess.add(
            EnrollmentCode(
                officer_id=clean_officer,
                station_id=station_id,
                code_hash=hash_enrollment_code(code),
                expires_at=expires_at,
                created_at=now,
            )
        )
        sess.commit()
    log_audit("ENROLL_CODE_CREATED", actor=clean_officer, detail=f"station={station_id}, ttl_h={hours}")
    return code, expires_at


def _upsert_pending_officer(sess: Session, clean_officer: str, clean_name: str, station_id: str, password: str, now: float) -> None:
    pw_hash = hash_password(password)
    existing = sess.get(Officer, clean_officer)
    if existing:
        existing.name = clean_name
        existing.station_id = station_id
        existing.password_hash = pw_hash
        existing.status = "pending"
        existing.approved_at = None
        existing.revoked_at = None
        existing.created_at = now
    else:
        sess.add(
            Officer(
                officer_id=clean_officer,
                name=clean_name,
                station_id=station_id,
                password_hash=pw_hash,
                status="pending",
                created_at=now,
            )
        )


def register_officer_open(
    officer_id: str,
    name: str,
    station_id: str,
    password: str,
) -> Tuple[bool, str]:
    """Pilot officer self-registration without pre-generated enrollment codes; stays pending until nodal approval."""
    init_db()
    clean_officer = officer_id.strip().upper()
    clean_name = name.strip()
    if len(clean_officer) < 3 or len(clean_name) < 2:
        return False, "Valid Officer Name and PNO / Badge ID are required."
    if len(password) < 8:
        return False, "Password must be at least 8 characters long."

    now = time.time()
    with get_session() as sess:
        existing = sess.get(Officer, clean_officer)
        if existing and existing.status == "approved":
            return False, "Officer account is already active. Please sign in."
        _upsert_pending_officer(sess, clean_officer, clean_name, station_id, password, now)
        sess.commit()
    clear_rate_limit(f"police_login_id:{clean_officer}")
    log_audit("OFFICER_REGISTERED", actor=clean_officer, detail=f"station={station_id}, mode=open_pilot, status=pending")
    return True, "Registration submitted (pending Nodal Officer / SP approval)."


def register_officer_with_code(
    officer_id: str,
    name: str,
    station_id: str,
    enrollment_code: str,
    password: str,
) -> Tuple[bool, str]:
    init_db()
    clean_officer = officer_id.strip().upper()
    clean_name = name.strip()
    if len(clean_officer) < 3 or len(clean_name) < 2:
        return False, "Valid Officer Name and PNO / Badge ID are required."
    if len(password) < 8:
        return False, "Password must be at least 8 characters long."

    code_h = hash_enrollment_code(enrollment_code)
    now = time.time()
    with get_session() as sess:
        row = (
            sess.query(EnrollmentCode)
            .filter(
                EnrollmentCode.officer_id == clean_officer,
                EnrollmentCode.station_id == station_id,
                EnrollmentCode.code_hash == code_h,
            )
            .first()
        )
        if not row:
            return False, "Invalid enrollment code for this Officer ID and Police Station."
        if row.used_at is not None:
            return False, "This enrollment code has already been used."
        if now > float(row.expires_at):
            return False, "This enrollment code has expired (48h limit)."

        existing = sess.get(Officer, clean_officer)
        if existing and existing.status == "approved":
            return False, "Officer account is already active. Please sign in."

        updated_rows = (
            sess.query(EnrollmentCode)
            .filter(EnrollmentCode.id == row.id, EnrollmentCode.used_at.is_(None))
            .update({"used_at": now}, synchronize_session=False)
        )
        if updated_rows != 1:
            sess.rollback()
            return False, "This enrollment code has already been used."

        _upsert_pending_officer(sess, clean_officer, clean_name, station_id, password, now)
        sess.commit()
    clear_rate_limit(f"police_login_id:{clean_officer}")
    log_audit("OFFICER_REGISTERED", actor=clean_officer, detail=f"station={station_id}, status=pending")
    return True, "Officer registered and marked pending approval by station in-charge."


def _officer_to_dict(row: Officer) -> Dict[str, Any]:
    return {
        "officer_id": row.officer_id,
        "name": row.name,
        "station_id": row.station_id,
        "password_hash": row.password_hash,
        "totp_secret": row.totp_secret,
        "status": row.status,
        "created_at": row.created_at,
        "approved_at": row.approved_at,
        "revoked_at": row.revoked_at,
    }


def get_officer(officer_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    clean_officer = (officer_id or "").strip().upper()
    with get_session() as sess:
        row = sess.get(Officer, clean_officer)
        return _officer_to_dict(row) if row else None


def approve_officer(officer_id: str) -> Tuple[bool, str]:
    init_db()
    clean_officer = officer_id.strip().upper()
    now = time.time()
    with get_session() as sess:
        row = sess.get(Officer, clean_officer)
        if not row:
            return False, f"Officer {clean_officer} not found."
        row.status = "approved"
        row.approved_at = now
        row.revoked_at = None
        sess.commit()
    clear_rate_limit(f"police_login_id:{clean_officer}")
    log_audit("OFFICER_APPROVED", actor=clean_officer)
    return True, f"Officer {clean_officer} approved."


def revoke_officer(officer_id: str) -> Tuple[bool, str]:
    init_db()
    clean_officer = officer_id.strip().upper()
    now = time.time()
    with get_session() as sess:
        row = sess.get(Officer, clean_officer)
        if not row:
            return False, f"Officer {clean_officer} not found."
        row.status = "revoked"
        row.revoked_at = now
        sess.commit()
    log_audit("OFFICER_REVOKED", actor=clean_officer)
    return True, f"Officer {clean_officer} revoked."


def set_officer_totp(officer_id: str, enable: bool = True) -> Tuple[bool, Optional[str], Optional[str]]:
    init_db()
    clean_officer = officer_id.strip().upper()
    secret = pyotp.random_base32() if enable else None
    with get_session() as sess:
        row = sess.get(Officer, clean_officer)
        if not row:
            return False, None, None
        row.totp_secret = secret
        sess.commit()
    uri = pyotp.totp.TOTP(secret).provisioning_uri(name=clean_officer, issuer_name="Sajag Police CAD") if secret else None
    log_audit("OFFICER_TOTP_UPDATED", actor=clean_officer, detail=f"enabled={enable}")
    return True, secret, uri


def list_officers(status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    init_db()
    with get_session() as sess:
        q = sess.query(Officer)
        if status_filter:
            q = q.filter(Officer.status == status_filter)
        rows = q.order_by(Officer.created_at.desc()).all()
        return [
            {
                "officer_id": r.officer_id,
                "name": r.name,
                "station_id": r.station_id,
                "status": r.status,
                "has_totp": bool(r.totp_secret),
                "created_at": r.created_at,
                "approved_at": r.approved_at,
                "revoked_at": r.revoked_at,
            }
            for r in rows
        ]


def list_active_enrollment_codes() -> List[Dict[str, Any]]:
    init_db()
    now = time.time()
    with get_session() as sess:
        rows = (
            sess.query(EnrollmentCode)
            .filter(EnrollmentCode.used_at.is_(None), EnrollmentCode.expires_at > now)
            .order_by(EnrollmentCode.created_at.desc())
            .all()
        )
        return [
            {
                "id": r.id,
                "officer_id": r.officer_id,
                "station_id": r.station_id,
                "expires_at": r.expires_at,
                "created_at": r.created_at,
            }
            for r in rows
        ]


def issue_police_jwt(officer_id: str, station_id: str, secret: str, ttl_seconds: int = 8 * 3600) -> str:
    now = int(time.time())
    payload = {
        "sub": officer_id,
        "role": "police",
        "station_id": station_id,
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(12),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def verify_police_jwt(token: str, secret: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["sub", "role", "station_id", "exp"]})
    except Exception:
        return None

    if claims.get("role") != "police":
        return None
    officer_id = str(claims.get("sub") or "").strip().upper()
    if not officer_id:
        return None
    officer = get_officer(officer_id)
    if not officer or officer.get("status") != "approved":
        return None
    return {
        "officer_id": officer["officer_id"],
        "officer_name": officer["name"],
        "station_id": officer["station_id"],
        "exp": claims.get("exp"),
    }


def verify_totp_code(secret: str, code: str) -> bool:
    clean = (code or "").strip().replace(" ", "")
    if not clean:
        return False
    return pyotp.TOTP(secret).verify(clean, valid_window=1)


# --- Task 2: Citizen Persistence, OTP DB Store, and Device-Bound JWT ---

def store_otp_record(
    channel: str,
    destination: str,
    code_hash: str,
    expires_at: float,
    sent_at: float,
) -> None:
    init_db()
    with get_session() as sess:
        existing = sess.get(OtpCodeEntry, (channel, destination))
        if existing:
            existing.code_hash = code_hash
            existing.expires_at = expires_at
            existing.sent_at = sent_at
            existing.attempts = 0
        else:
            sess.add(
                OtpCodeEntry(
                    channel=channel,
                    destination=destination,
                    code_hash=code_hash,
                    expires_at=expires_at,
                    sent_at=sent_at,
                    attempts=0,
                )
            )
        sess.commit()


def get_otp_record(channel: str, destination: str) -> Optional[Dict[str, Any]]:
    init_db()
    with get_session() as sess:
        row = sess.get(OtpCodeEntry, (channel, destination))
        if not row:
            return None
        return {
            "channel": row.channel,
            "destination": row.destination,
            "code_hash": row.code_hash,
            "expires_at": row.expires_at,
            "sent_at": row.sent_at,
            "attempts": row.attempts,
        }


def increment_otp_attempts(channel: str, destination: str) -> None:
    init_db()
    with get_session() as sess:
        row = sess.get(OtpCodeEntry, (channel, destination))
        if row:
            row.attempts = int(row.attempts or 0) + 1
            sess.commit()


def delete_otp_record(channel: str, destination: str) -> None:
    init_db()
    with get_session() as sess:
        row = sess.get(OtpCodeEntry, (channel, destination))
        if row:
            sess.delete(row)
            sess.commit()


def _citizen_to_dict(row: Citizen) -> Dict[str, Any]:
    return {
        "citizen_id": row.citizen_id,
        "name": row.name,
        "phone": row.phone,
        "email": row.email,
        "resident_station_id": row.resident_station_id,
        "device_id": row.device_id,
        "verified_channel": row.verified_channel,
        "verified_dest": row.verified_dest,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def upsert_citizen_profile(
    name: str,
    phone: str,
    email: str,
    resident_station_id: str,
    device_id: str,
    verified_channel: str,
    verified_dest: str,
) -> Dict[str, Any]:
    init_db()
    now = time.time()
    clean_name = (name or "Citizen").strip()
    clean_phone = (phone or "").strip()
    clean_email = (email or "").strip().lower()
    clean_device = (device_id or "").strip() or f"DEV-{secrets.token_hex(8).upper()}"

    with get_session() as sess:
        existing = (
            sess.query(Citizen)
            .filter(Citizen.verified_channel == verified_channel, Citizen.verified_dest == verified_dest)
            .first()
        )
        if existing:
            existing.name = clean_name
            existing.phone = clean_phone
            existing.email = clean_email
            existing.resident_station_id = resident_station_id
            existing.device_id = clean_device
            existing.updated_at = now
            row = existing
        else:
            row = Citizen(
                citizen_id=f"CIT-{secrets.token_hex(6).upper()}",
                name=clean_name,
                phone=clean_phone,
                email=clean_email,
                resident_station_id=resident_station_id,
                device_id=clean_device,
                verified_channel=verified_channel,
                verified_dest=verified_dest,
                created_at=now,
                updated_at=now,
            )
            sess.add(row)
        sess.commit()
        sess.refresh(row)
        return _citizen_to_dict(row)


def get_citizen(citizen_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    clean_id = (citizen_id or "").strip().upper()
    with get_session() as sess:
        row = sess.get(Citizen, clean_id)
        return _citizen_to_dict(row) if row else None


def update_citizen_profile_in_db(
    citizen_id: str,
    resident_station_id: Optional[str] = None,
    name: Optional[str] = None,
    phone: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    init_db()
    clean_id = (citizen_id or "").strip().upper()
    now = time.time()
    with get_session() as sess:
        row = sess.get(Citizen, clean_id)
        if not row:
            return None
        if resident_station_id:
            row.resident_station_id = resident_station_id
        if name and name.strip():
            row.name = name.strip()
        if phone is not None:
            row.phone = phone.strip()
        row.updated_at = now
        sess.commit()
        sess.refresh(row)
        return _citizen_to_dict(row)


def delete_citizen_account(citizen_id: str, ip: str = "") -> bool:
    """Deletes a citizen's personal profile from SQLite and anonymizes incident PII (Play Store deletion requirement)."""
    init_db()
    clean_id = (citizen_id or "").strip().upper()
    if not clean_id:
        return False
    with get_session() as sess:
        row = sess.get(Citizen, clean_id)
        if not row:
            return False
        sess.query(Incident).filter(Incident.citizen_id == clean_id).update(
            {"citizen_id": None, "citizen_name": "[DELETED]", "citizen_phone": ""},
            synchronize_session=False,
        )
        sess.delete(row)
        sess.commit()
    log_audit("CITIZEN_ACCOUNT_DELETED", actor=clean_id, ip=ip, detail="self-service data deletion")
    return True


def issue_citizen_jwt(
    citizen_id: str,
    device_id: str,
    secret: str,
    ttl_seconds: int = 90 * 86400,
) -> str:
    now = int(time.time())
    payload = {
        "sub": citizen_id,
        "role": "citizen",
        "device_id": device_id,
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(12),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def verify_citizen_jwt(
    token: str,
    secret: str,
    expected_device_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            options={"require": ["sub", "role", "device_id", "exp"]},
        )
    except Exception:
        return None

    if claims.get("role") != "citizen":
        return None

    token_device = str(claims.get("device_id") or "").strip()
    if expected_device_id and token_device != expected_device_id.strip():
        return None

    citizen = get_citizen(str(claims.get("sub") or ""))
    if not citizen:
        return None
    if citizen.get("device_id") and citizen["device_id"] != token_device:
        return None
    return citizen


# --- Task 3: Incidents, Timeline Events, Escalation, Evidence Retention & Export ---

def _incident_to_dict(row: Incident) -> Dict[str, Any]:
    return {
        "incident_id": row.incident_id,
        "target_id": row.target_id,
        "citizen_id": row.citizen_id,
        "citizen_name": row.citizen_name,
        "citizen_phone": row.citizen_phone,
        "nearest_station_id": row.nearest_station_id,
        "resident_station_id": row.resident_station_id,
        "status": row.status,
        "is_drill": bool(row.is_drill),
        "started_at": row.started_at,
        "ended_at": row.ended_at,
        "ack_deadline_at": row.ack_deadline_at,
        "acknowledged_at": row.acknowledged_at,
        "acknowledged_by": row.acknowledged_by,
        "acknowledged_station_id": row.acknowledged_station_id,
        "escalated_at": row.escalated_at,
        "escalated_contacts": json.loads(row.escalated_contacts_json) if row.escalated_contacts_json else [],
        "last_lat": row.last_lat,
        "last_lng": row.last_lng,
        "last_accuracy": row.last_accuracy,
        "crash_telemetry": json.loads(row.crash_json) if row.crash_json else None,
        "updated_at": row.updated_at,
    }


def create_incident(
    target_id: str,
    citizen_id: str,
    citizen_name: str,
    citizen_phone: str,
    nearest_station_id: Optional[str],
    resident_station_id: Optional[str],
    is_drill: bool = False,
    ack_timeout_seconds: float = 30.0,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    accuracy: Optional[float] = None,
    crash_telemetry: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    init_db()
    now = time.time()
    date_part = time.strftime("%Y%m%d", time.gmtime(now))
    incident_id = f"INC-{date_part}-{secrets.token_hex(3).upper()}"
    with get_session() as sess:
        row = Incident(
            incident_id=incident_id,
            target_id=target_id,
            citizen_id=citizen_id,
            citizen_name=citizen_name,
            citizen_phone=citizen_phone,
            nearest_station_id=nearest_station_id,
            resident_station_id=resident_station_id,
            status="active",
            is_drill=bool(is_drill),
            started_at=now,
            ack_deadline_at=now + float(ack_timeout_seconds),
            last_lat=lat,
            last_lng=lng,
            last_accuracy=accuracy,
            crash_json=json.dumps(crash_telemetry) if crash_telemetry else None,
            updated_at=now,
        )
        sess.add(row)
        sess.add(
            IncidentEvent(
                incident_id=incident_id,
                event_type="state_change",
                actor=citizen_id,
                station_id=nearest_station_id,
                lat=lat,
                lng=lng,
                detail_json=json.dumps(
                    {
                        "state": "active",
                        "is_drill": bool(is_drill),
                        "nearest_station_id": nearest_station_id,
                        "resident_station_id": resident_station_id,
                    }
                ),
                created_at=now,
            )
        )
        sess.commit()
        sess.refresh(row)
        return _incident_to_dict(row)


def update_incident_routing_and_gps(
    incident_id: str,
    nearest_station_id: Optional[str] = None,
    resident_station_id: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    accuracy: Optional[float] = None,
    crash_telemetry: Optional[Dict[str, Any]] = None,
    record_gps_event: bool = True,
    actor: str = "",
) -> Optional[Dict[str, Any]]:
    init_db()
    now = time.time()
    with get_session() as sess:
        row = sess.get(Incident, incident_id)
        if not row:
            return None
        if nearest_station_id:
            row.nearest_station_id = nearest_station_id
        if resident_station_id:
            row.resident_station_id = resident_station_id
        if lat is not None and lng is not None:
            row.last_lat = float(lat)
            row.last_lng = float(lng)
        if accuracy is not None:
            row.last_accuracy = float(accuracy)
        if crash_telemetry:
            row.crash_json = json.dumps(crash_telemetry)
        row.updated_at = now
        if record_gps_event and lat is not None and lng is not None:
            sess.add(
                IncidentEvent(
                    incident_id=incident_id,
                    event_type="gps",
                    actor=actor or row.citizen_id,
                    station_id=row.nearest_station_id,
                    lat=float(lat),
                    lng=float(lng),
                    detail_json=json.dumps({"accuracy": accuracy, "crash": crash_telemetry}),
                    created_at=now,
                )
            )
        sess.commit()
        sess.refresh(row)
        return _incident_to_dict(row)


def record_incident_event(
    incident_id: str,
    event_type: str,
    actor: str = "",
    station_id: str = "",
    detail: Optional[Dict[str, Any]] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
) -> None:
    init_db()
    now = time.time()
    with get_session() as sess:
        inc = sess.get(Incident, incident_id)
        if not inc:
            return
        sess.add(
            IncidentEvent(
                incident_id=incident_id,
                event_type=event_type,
                actor=actor,
                station_id=station_id,
                lat=lat,
                lng=lng,
                detail_json=json.dumps(detail or {}),
                created_at=now,
            )
        )
        sess.commit()


def acknowledge_incident(
    incident_id: str,
    officer_id: str,
    station_id: str,
    ip: str = "",
) -> Optional[Dict[str, Any]]:
    init_db()
    now = time.time()
    with get_session() as sess:
        row = sess.get(Incident, incident_id)
        if not row:
            return None
        row.acknowledged_at = row.acknowledged_at or now
        row.acknowledged_by = officer_id
        row.acknowledged_station_id = station_id
        if row.status != "closed":
            row.status = "acknowledged"
        row.updated_at = now
        sess.add(
            IncidentEvent(
                incident_id=incident_id,
                event_type="acknowledgement",
                actor=officer_id,
                station_id=station_id,
                detail_json=json.dumps({"acknowledged_at": row.acknowledged_at, "officer_id": officer_id, "station_id": station_id}),
                created_at=now,
            )
        )
        sess.commit()
        sess.refresh(row)
        result = _incident_to_dict(row)
    log_audit(
        "INCIDENT_ACKNOWLEDGED",
        actor=officer_id,
        ip=ip,
        detail=f"incident={incident_id}, station={station_id}",
    )
    return result


def list_overdue_unacknowledged_incidents(now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
    init_db()
    ts = now_ts if now_ts is not None else time.time()
    with get_session() as sess:
        rows = (
            sess.query(Incident)
            .filter(
                Incident.status == "active",
                Incident.acknowledged_at.is_(None),
                Incident.escalated_at.is_(None),
                Incident.ack_deadline_at <= ts,
            )
            .all()
        )
        return [_incident_to_dict(r) for r in rows]


def mark_incident_escalated(
    incident_id: str,
    contacts_alerted: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    init_db()
    now = time.time()
    with get_session() as sess:
        row = sess.get(Incident, incident_id)
        if not row:
            return None
        row.escalated_at = now
        row.escalated_contacts_json = json.dumps(contacts_alerted)
        if row.status == "active":
            row.status = "escalated"
        row.updated_at = now
        sess.add(
            IncidentEvent(
                incident_id=incident_id,
                event_type="escalation",
                actor="SYSTEM",
                station_id=row.resident_station_id,
                detail_json=json.dumps({"reason": "ack_timeout", "contacts_alerted": contacts_alerted}),
                created_at=now,
            )
        )
        sess.commit()
        sess.refresh(row)
        result = _incident_to_dict(row)
    log_audit(
        "INCIDENT_ESCALATED",
        actor="SYSTEM",
        detail=f"incident={incident_id}, nearest={result['nearest_station_id']}, resident={result['resident_station_id']}, contacts={len(contacts_alerted)}",
    )
    return result


def close_incident(incident_id: str, actor: str = "", reason: str = "sos_stop") -> Optional[Dict[str, Any]]:
    init_db()
    now = time.time()
    with get_session() as sess:
        row = sess.get(Incident, incident_id)
        if not row:
            return None
        row.status = "closed"
        row.ended_at = now
        row.updated_at = now
        sess.add(
            IncidentEvent(
                incident_id=incident_id,
                event_type="state_change",
                actor=actor or row.citizen_id,
                station_id=row.nearest_station_id,
                detail_json=json.dumps({"state": "closed", "reason": reason}),
                created_at=now,
            )
        )
        sess.commit()
        sess.refresh(row)
        return _incident_to_dict(row)


def get_incident(incident_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    with get_session() as sess:
        row = sess.get(Incident, incident_id)
        return _incident_to_dict(row) if row else None


def list_incidents(
    station_id: Optional[str] = None,
    include_closed: bool = True,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    init_db()
    with get_session() as sess:
        q = sess.query(Incident)
        if not include_closed:
            q = q.filter(Incident.status.in_(["active", "acknowledged", "escalated"]))
        if station_id and station_id != "STN-DISTRICT-HQ":
            q = q.filter(
                (Incident.nearest_station_id == station_id) | (Incident.resident_station_id == station_id)
            )
        rows = q.order_by(Incident.started_at.desc()).limit(limit).all()
        return [_incident_to_dict(r) for r in rows]


def store_evidence_file(
    incident_id: str,
    file_path: str,
    media_type: str,
    sha256_hex: str,
    size_bytes: int,
    retention_days: int = 30,
) -> Dict[str, Any]:
    init_db()
    now = time.time()
    expires_at = now + float(retention_days) * 86400.0
    with get_session() as sess:
        ev = EvidenceFile(
            incident_id=incident_id,
            file_path=file_path,
            media_type=media_type,
            sha256=sha256_hex,
            size_bytes=int(size_bytes),
            created_at=now,
            expires_at=expires_at,
        )
        sess.add(ev)
        sess.add(
            IncidentEvent(
                incident_id=incident_id,
                event_type="evidence",
                actor="SYSTEM",
                detail_json=json.dumps(
                    {
                        "evidence_sha256": sha256_hex,
                        "media_type": media_type,
                        "size_bytes": int(size_bytes),
                        "expires_at": expires_at,
                    }
                ),
                created_at=now,
            )
        )
        sess.commit()
        sess.refresh(ev)
        return {
            "id": ev.id,
            "incident_id": ev.incident_id,
            "file_path": ev.file_path,
            "media_type": ev.media_type,
            "sha256": ev.sha256,
            "size_bytes": ev.size_bytes,
            "created_at": ev.created_at,
            "expires_at": ev.expires_at,
            "deleted_at": ev.deleted_at,
        }


def purge_expired_evidence(now_ts: Optional[float] = None) -> int:
    init_db()
    ts = now_ts if now_ts is not None else time.time()
    purged = 0
    with get_session() as sess:
        rows = (
            sess.query(EvidenceFile)
            .filter(EvidenceFile.deleted_at.is_(None), EvidenceFile.expires_at <= ts)
            .all()
        )
        for row in rows:
            try:
                if row.file_path and os.path.exists(row.file_path):
                    os.remove(row.file_path)
            except Exception as exc:
                print(f"[!] Could not remove expired evidence {row.file_path}: {exc}")
            row.deleted_at = ts
            purged += 1
        sess.commit()
    if purged > 0:
        log_audit("EVIDENCE_PURGED", actor="SYSTEM", detail=f"purged_count={purged}")
    return purged


def build_incident_export_bundle(incident_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    with get_session() as sess:
        inc = sess.get(Incident, incident_id)
        if not inc:
            return None
        events = (
            sess.query(IncidentEvent)
            .filter(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.created_at.asc(), IncidentEvent.id.asc())
            .all()
        )
        ev_files = (
            sess.query(EvidenceFile)
            .filter(EvidenceFile.incident_id == incident_id)
            .order_by(EvidenceFile.created_at.asc())
            .all()
        )
        audit_rows = (
            sess.query(AuditLogEntry)
            .filter(AuditLogEntry.detail.contains(incident_id))
            .order_by(AuditLogEntry.id.asc())
            .all()
        )
        last_audit = sess.query(AuditLogEntry).order_by(AuditLogEntry.id.desc()).first()

    core_payload = {
        "label": "SYSTEM GENERATED",
        "notice": BSA_2023_NOTICE,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "incident": _incident_to_dict(inc),
        "timeline": [
            {
                "id": ev.id,
                "event_type": ev.event_type,
                "actor": ev.actor,
                "station_id": ev.station_id,
                "lat": ev.lat,
                "lng": ev.lng,
                "detail": json.loads(ev.detail_json) if ev.detail_json else {},
                "created_at": ev.created_at,
                "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ev.created_at)),
            }
            for ev in events
        ],
        "evidence_files": [
            {
                "id": ef.id,
                "media_type": ef.media_type,
                "sha256": ef.sha256,
                "size_bytes": ef.size_bytes,
                "created_at": ef.created_at,
                "expires_at": ef.expires_at,
                "deleted_at": ef.deleted_at,
            }
            for ef in ev_files
        ],
        "audit_entries": [
            {
                "id": a.id,
                "event_type": a.event_type,
                "actor": a.actor,
                "ip": a.ip,
                "detail": a.detail,
                "created_at": a.created_at,
                "prev_hash": a.prev_hash,
                "entry_hash": a.entry_hash,
            }
            for a in audit_rows
        ],
        "audit_chain_head_sha256": last_audit.entry_hash if last_audit else ("0" * 64),
    }
    canonical = json.dumps(core_payload, sort_keys=True, ensure_ascii=False)
    core_payload["export_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return core_payload


def render_incident_export_pdf(bundle: Dict[str, Any]) -> bytes:
    """Renders a standards-compliant, multi-line PDF-1.4 document with timeline & integrity hashes."""
    inc = bundle["incident"]
    lines: List[str] = [
        "SYSTEM GENERATED - SAJAG DISTRICT POLICE INCIDENT REPORT",
        "================================================================",
        f"Label       : {bundle['label']}",
        f"Generated   : {bundle['generated_at']}",
        f"Incident ID : {inc['incident_id']}   Target ID: {inc['target_id']}",
        f"Status      : {str(inc['status']).upper()}   Drill Mode: {inc['is_drill']}",
        f"Citizen     : {inc.get('citizen_name') or '-'} ({inc.get('citizen_phone') or '-'}) [{inc.get('citizen_id') or '-'}]",
        f"Stations    : Nearest={inc.get('nearest_station_id') or '-'} | Resident={inc.get('resident_station_id') or '-'}",
        f"Ack Status  : By={inc.get('acknowledged_by') or 'UNACKNOWLEDGED'} Station={inc.get('acknowledged_station_id') or '-'}",
        f"Escalated   : {'YES' if inc.get('escalated_at') else 'NO'}",
        f"Last GPS    : {inc.get('last_lat')}, {inc.get('last_lng')} (acc={inc.get('last_accuracy')})",
        "",
        "LEGAL / EVIDENTIARY NOTICE:",
        bundle["notice"],
        "",
        "CHRONOLOGICAL TIMELINE:",
    ]
    for ev in bundle.get("timeline", []):
        det = json.dumps(ev.get("detail") or {}, ensure_ascii=True)
        if len(det) > 76:
            det = det[:73] + "..."
        loc = f" @({ev['lat']:.5f},{ev['lng']:.5f})" if ev.get("lat") is not None and ev.get("lng") is not None else ""
        lines.append(
            f"- {ev['created_at_utc']} [{ev['event_type']}] actor={ev.get('actor') or '-'} stn={ev.get('station_id') or '-'}{loc}"
        )
        if det and det != "{}":
            lines.append(f"  detail: {det}")

    lines.append("")
    lines.append("RECORDED EVIDENCE FILES (SHA-256 INTEGRITY):")
    ev_files = bundle.get("evidence_files") or []
    if not ev_files:
        lines.append("- None (recording disabled or no media stored)")
    else:
        for ef in ev_files:
            lines.append(f"- File #{ef['id']} ({ef['media_type']}, {ef['size_bytes']} B) SHA256={ef['sha256']}")

    lines.append("")
    lines.append("INTEGRITY CHECKSUMS:")
    lines.append(f"Audit Chain Head SHA-256 : {bundle.get('audit_chain_head_sha256')}")
    lines.append(f"Export Payload SHA-256   : {bundle.get('export_sha256')}")

    def _pdf_escape(s: str) -> str:
        ascii_s = s.encode("ascii", "replace").decode("ascii")
        return ascii_s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    # Paginate 48 lines per page on A4 (595 x 842 pt)
    per_page = 48
    pages_lines = [lines[i : i + per_page] for i in range(0, len(lines), per_page)] or [["SYSTEM GENERATED"]]

    objects: List[str] = []
    # Object 1: Catalog, Object 2: Pages, Object 3: Font (Helvetica / Courier -> Courier for aligned report)
    num_pages = len(pages_lines)
    page_obj_ids = []
    content_obj_ids = []
    next_id = 4
    for _ in range(num_pages):
        page_obj_ids.append(next_id)
        content_obj_ids.append(next_id + 1)
        next_id += 2

    objects.append("1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>\nendobj\n")
    objects.append("3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>\nendobj\n")

    for pid, cid, p_lines in zip(page_obj_ids, content_obj_ids, pages_lines):
        stream_cmds = ["BT", "/F1 9 Tf", "40 800 Td", "14 TL"]
        for line in p_lines:
            stream_cmds.append(f"({_pdf_escape(line)}) Tj T*")
        stream_cmds.append("ET")
        stream_body = "\n".join(stream_cmds)
        objects.append(
            f"{pid} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {cid} 0 R >>\nendobj\n"
        )
        objects.append(
            f"{cid} 0 obj\n<< /Length {len(stream_body.encode('latin-1'))} >>\nstream\n{stream_body}\nendstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj.encode("latin-1"))

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("latin-1"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(out)
