import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

import jwt
import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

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

_PASSWORD_HASHER = PasswordHasher()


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
    return os.environ.get("SAJAG_DB_PATH") or os.path.join(BASE_DIR, "sajag.db")


def get_db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    with get_db_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS enrollment_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                officer_id TEXT NOT NULL,
                station_id TEXT NOT NULL,
                code_hash TEXT NOT NULL UNIQUE,
                expires_at REAL NOT NULL,
                used_at REAL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS officers (
                officer_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                station_id TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                totp_secret TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                approved_at REAL,
                revoked_at REAL
            );

            CREATE TABLE IF NOT EXISTS citizens (
                citizen_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT,
                email TEXT,
                resident_station_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                verified_channel TEXT NOT NULL,
                verified_dest TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                actor TEXT,
                ip TEXT,
                detail TEXT,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rate_limits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bucket_key TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rate_limits_bucket_time
                ON rate_limits(bucket_key, created_at);

            CREATE TABLE IF NOT EXISTS otp_codes (
                channel TEXT NOT NULL,
                destination TEXT NOT NULL,
                code_hash TEXT NOT NULL,
                expires_at REAL NOT NULL,
                sent_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (channel, destination)
            );
            """
        )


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


def log_audit(event_type: str, actor: str = "", ip: str = "", detail: str = "") -> None:
    ts = time.time()
    ts_str = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts))
    print(f"[AUDIT] {ts_str} | event={event_type} | actor={actor or '-'} | ip={ip or '-'} | {detail}")
    try:
        with get_db_conn() as conn:
            conn.execute(
                "INSERT INTO audit_logs (event_type, actor, ip, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (event_type, actor, ip, detail, ts),
            )
    except Exception as exc:
        print(f"[!] Audit DB write failed: {exc}")


def check_and_record_rate_limit(
    bucket_key: str,
    max_attempts: int,
    window_seconds: int,
    record_hit: bool = True,
) -> Tuple[bool, int]:
    """Returns (allowed, retry_after_seconds)."""
    now = time.time()
    cutoff = now - window_seconds
    with get_db_conn() as conn:
        conn.execute("DELETE FROM rate_limits WHERE bucket_key = ? AND created_at < ?", (bucket_key, cutoff))
        rows = conn.execute(
            "SELECT created_at FROM rate_limits WHERE bucket_key = ? ORDER BY created_at ASC",
            (bucket_key,),
        ).fetchall()
        if len(rows) >= max_attempts:
            oldest = float(rows[0]["created_at"])
            retry_after = max(1, int(oldest + window_seconds - now) + 1)
            return False, retry_after
        if record_hit:
            conn.execute(
                "INSERT INTO rate_limits (bucket_key, created_at) VALUES (?, ?)",
                (bucket_key, now),
            )
    return True, 0


def count_rate_limit_hits(bucket_key: str, window_seconds: int) -> int:
    cutoff = time.time() - window_seconds
    with get_db_conn() as conn:
        conn.execute("DELETE FROM rate_limits WHERE bucket_key = ? AND created_at < ?", (bucket_key, cutoff))
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM rate_limits WHERE bucket_key = ?",
            (bucket_key,),
        ).fetchone()
        return int(row["cnt"]) if row else 0


def clear_rate_limit(bucket_key: str) -> None:
    with get_db_conn() as conn:
        conn.execute("DELETE FROM rate_limits WHERE bucket_key = ?", (bucket_key,))


def create_enrollment_code(officer_id: str, station_id: str, hours: int = 48) -> Tuple[str, float]:
    init_db()
    clean_officer = officer_id.strip().upper()
    raw = secrets.token_hex(6).upper()
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}"
    now = time.time()
    expires_at = now + hours * 3600
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO enrollment_codes (officer_id, station_id, code_hash, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (clean_officer, station_id, hash_enrollment_code(code), expires_at, now),
        )
    log_audit("ENROLL_CODE_CREATED", actor=clean_officer, detail=f"station={station_id}, ttl_h={hours}")
    return code, expires_at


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
    with get_db_conn() as conn:
        row = conn.execute(
            """
            SELECT id, expires_at, used_at FROM enrollment_codes
            WHERE officer_id = ? AND station_id = ? AND code_hash = ?
            """,
            (clean_officer, station_id, code_h),
        ).fetchone()
        if not row:
            return False, "Invalid enrollment code for this Officer ID and Police Station."
        if row["used_at"] is not None:
            return False, "This enrollment code has already been used."
        if now > float(row["expires_at"]):
            return False, "This enrollment code has expired (48h limit)."

        existing = conn.execute(
            "SELECT officer_id, status FROM officers WHERE officer_id = ?",
            (clean_officer,),
        ).fetchone()
        if existing and existing["status"] == "approved":
            return False, "Officer account is already active. Please sign in."

        cur = conn.execute(
            "UPDATE enrollment_codes SET used_at = ? WHERE id = ? AND used_at IS NULL",
            (now, row["id"]),
        )
        if cur.rowcount != 1:
            return False, "This enrollment code has already been used."

        pw_hash = hash_password(password)
        if existing:
            conn.execute(
                """
                UPDATE officers
                SET name = ?, station_id = ?, password_hash = ?, status = 'pending',
                    approved_at = NULL, revoked_at = NULL, created_at = ?
                WHERE officer_id = ?
                """,
                (clean_name, station_id, pw_hash, now, clean_officer),
            )
        else:
            conn.execute(
                """
                INSERT INTO officers (officer_id, name, station_id, password_hash, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (clean_officer, clean_name, station_id, pw_hash, now),
            )
    log_audit("OFFICER_REGISTERED", actor=clean_officer, detail=f"station={station_id}, status=pending")
    return True, "Officer registered and marked pending approval by station in-charge."


def get_officer(officer_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    clean_officer = (officer_id or "").strip().upper()
    with get_db_conn() as conn:
        row = conn.execute("SELECT * FROM officers WHERE officer_id = ?", (clean_officer,)).fetchone()
        return dict(row) if row else None


def approve_officer(officer_id: str) -> Tuple[bool, str]:
    init_db()
    clean_officer = officer_id.strip().upper()
    now = time.time()
    with get_db_conn() as conn:
        cur = conn.execute(
            "UPDATE officers SET status = 'approved', approved_at = ?, revoked_at = NULL WHERE officer_id = ?",
            (now, clean_officer),
        )
        if cur.rowcount == 0:
            return False, f"Officer {clean_officer} not found."
    log_audit("OFFICER_APPROVED", actor=clean_officer)
    return True, f"Officer {clean_officer} approved."


def revoke_officer(officer_id: str) -> Tuple[bool, str]:
    init_db()
    clean_officer = officer_id.strip().upper()
    now = time.time()
    with get_db_conn() as conn:
        cur = conn.execute(
            "UPDATE officers SET status = 'revoked', revoked_at = ? WHERE officer_id = ?",
            (now, clean_officer),
        )
        if cur.rowcount == 0:
            return False, f"Officer {clean_officer} not found."
    log_audit("OFFICER_REVOKED", actor=clean_officer)
    return True, f"Officer {clean_officer} revoked."


def set_officer_totp(officer_id: str, enable: bool = True) -> Tuple[bool, Optional[str], Optional[str]]:
    init_db()
    clean_officer = officer_id.strip().upper()
    secret = pyotp.random_base32() if enable else None
    with get_db_conn() as conn:
        row = conn.execute("SELECT name FROM officers WHERE officer_id = ?", (clean_officer,)).fetchone()
        if not row:
            return False, None, None
        conn.execute("UPDATE officers SET totp_secret = ? WHERE officer_id = ?", (secret, clean_officer))
    uri = pyotp.totp.TOTP(secret).provisioning_uri(name=clean_officer, issuer_name="Sajag Police CAD") if secret else None
    log_audit("OFFICER_TOTP_UPDATED", actor=clean_officer, detail=f"enabled={enable}")
    return True, secret, uri


def list_officers(status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    init_db()
    with get_db_conn() as conn:
        if status_filter:
            rows = conn.execute(
                "SELECT officer_id, name, station_id, status, totp_secret IS NOT NULL AS has_totp, created_at, approved_at, revoked_at FROM officers WHERE status = ? ORDER BY created_at DESC",
                (status_filter,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT officer_id, name, station_id, status, totp_secret IS NOT NULL AS has_totp, created_at, approved_at, revoked_at FROM officers ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]


def list_active_enrollment_codes() -> List[Dict[str, Any]]:
    init_db()
    now = time.time()
    with get_db_conn() as conn:
        rows = conn.execute(
            "SELECT id, officer_id, station_id, expires_at, created_at FROM enrollment_codes WHERE used_at IS NULL AND expires_at > ? ORDER BY created_at DESC",
            (now,),
        ).fetchall()
        return [dict(r) for r in rows]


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
