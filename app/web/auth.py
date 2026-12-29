"""Sessions, login checks and rate limiting."""
import os
import secrets
from dataclasses import dataclass

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError

from app import crypto, db

COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "true").lower() != "false"
COOKIE_NAME = "__Host-mt" if COOKIE_SECURE else "mt"
PENDING_COOKIE = COOKIE_NAME + "-step2"    # password accepted, waiting for the authenticator code
PENDING_LIFETIME = 5 * 60

SHORT_LIFETIME = 12 * 3600                 # not "remembered": browser-session cookie, 12 h max
ADMIN_REMEMBER = int(os.environ.get("ADMIN_REMEMBER_DAYS", "90")) * 86400
GUEST_REMEMBER = int(os.environ.get("GUEST_REMEMBER_DAYS", "365")) * 86400

MAX_FAILS = 5            # per IP ...
FAIL_WINDOW = 15 * 60    # ... in 15 minutes -> locked out until the window clears

ph = PasswordHasher()


@dataclass
class Session:
    token_hash: str
    kind: str            # admin | guest
    code_id: int | None
    csrf: str
    remember: bool

    @property
    def is_admin(self) -> bool:
        return self.kind == "admin"


# ------------------------------------------------------------------ rate limiting
def too_many_failures(conn, ip: str) -> bool:
    n = conn.execute("SELECT COUNT(*) FROM login_failures WHERE ip=? AND ts>?",
                     (ip, db.now() - FAIL_WINDOW)).fetchone()[0]
    return n >= MAX_FAILS


def record_failure(conn, ip: str, kind: str):
    conn.execute("INSERT INTO login_failures(ip,ts,kind) VALUES(?,?,?)", (ip, db.now(), kind))
    conn.execute("DELETE FROM login_failures WHERE ts<?", (db.now() - 7 * 86400,))


# ------------------------------------------------------------------ admin credentials
def admin_configured(conn) -> bool:
    return conn.execute("SELECT 1 FROM admin WHERE id=1").fetchone() is not None


# Checked when the username is wrong, so both cases take the same time.
_DUMMY_HASH = ph.hash(secrets.token_urlsafe(16))


def check_password(conn, username: str, password: str) -> bool:
    """Step 1 of the admin sign-in."""
    row = conn.execute("SELECT username, pw_hash FROM admin WHERE id=1").fetchone()
    if row is None:
        return False
    name_ok = secrets.compare_digest(username.strip().lower().encode(), row["username"].lower().encode())
    try:
        ph.verify(row["pw_hash"] if name_ok else _DUMMY_HASH, password)
    except (VerificationError, InvalidHashError):
        return False
    if not name_ok:
        return False
    if ph.check_needs_rehash(row["pw_hash"]):
        conn.execute("UPDATE admin SET pw_hash=? WHERE id=1", (ph.hash(password),))
    return True


def check_totp(conn, code: str) -> bool:
    """Step 2 of the admin sign-in: the authenticator code. Each code works once."""
    row = conn.execute("SELECT totp_enc FROM admin WHERE id=1").fetchone()
    secret = crypto.decrypt(row["totp_enc"]) if row else ""
    if not secret:                       # not set up, or SECRET_KEY has changed
        return False
    code = "".join(ch for ch in code if ch in "0123456789")
    if len(code) != 6 or not pyotp.TOTP(secret).verify(code, valid_window=1):
        return False
    conn.execute("DELETE FROM settings WHERE key LIKE 'totp_used:%' AND CAST(value AS INTEGER)<?",
                 (db.now() - 120,))
    cur = conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                       (f"totp_used:{code}", str(db.now())))
    return cur.rowcount == 1


# ------------------------------------------------------------------ between password and code
def start_pending(conn, remember: bool) -> str:
    token = crypto.new_token()
    conn.execute("DELETE FROM pending_logins WHERE expires<?", (db.now(),))
    conn.execute("INSERT INTO pending_logins(token_hash,expires,remember) VALUES(?,?,?)",
                 (crypto.token_hash(token), db.now() + PENDING_LIFETIME, int(remember)))
    return token


def load_pending(conn, token: str | None):
    if not token or len(token) > 100:
        return None
    return conn.execute("SELECT * FROM pending_logins WHERE token_hash=? AND expires>=? AND fails<?",
                        (crypto.token_hash(token), db.now(), MAX_FAILS)).fetchone()


def fail_pending(conn, pending):
    conn.execute("UPDATE pending_logins SET fails=fails+1 WHERE token_hash=?", (pending["token_hash"],))


def finish_pending(conn, pending) -> bool:
    """Use up the pending sign-in. False if it was already used."""
    return conn.execute("DELETE FROM pending_logins WHERE token_hash=?",
                        (pending["token_hash"],)).rowcount == 1


def check_guest_code(conn, code: str) -> int | None:
    norm = crypto.normalise_code(code)
    if len(norm.replace("-", "")) < 8:
        return None
    row = conn.execute("SELECT id FROM guest_codes WHERE code_hash=? AND revoked=0",
                       (crypto.keyed_hash(norm),)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE guest_codes SET last_used=? WHERE id=?", (db.now(), row["id"]))
    return row["id"]


# ------------------------------------------------------------------ sessions
def create_session(conn, kind: str, remember: bool, ip: str, ua: str, code_id: int | None = None):
    token = crypto.new_token()
    if remember:
        lifetime = ADMIN_REMEMBER if kind == "admin" else GUEST_REMEMBER
    else:
        lifetime = SHORT_LIFETIME
    ts = db.now()
    conn.execute(
        "INSERT INTO sessions(token_hash,kind,code_id,csrf,created,expires,lifetime,remember,last_seen,ip,ua) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (crypto.token_hash(token), kind, code_id, secrets.token_urlsafe(24), ts, ts + lifetime,
         lifetime, int(remember), ts, ip, (ua or "")[:200]))
    return token, lifetime


def load_session(conn, token: str | None) -> Session | None:
    if not token or len(token) > 100:
        return None
    th = crypto.token_hash(token)
    row = conn.execute("SELECT * FROM sessions WHERE token_hash=?", (th,)).fetchone()
    ts = db.now()
    if row is None or row["expires"] < ts:
        return None
    if row["kind"] == "guest":
        g = conn.execute("SELECT revoked FROM guest_codes WHERE id=?", (row["code_id"],)).fetchone()
        if g is None or g["revoked"]:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (th,))
            return None
    # Sliding expiry for remembered sessions (write at most every 10 min).
    if row["remember"] and ts - (row["last_seen"] or 0) > 600:
        conn.execute("UPDATE sessions SET last_seen=?, expires=? WHERE token_hash=?",
                     (ts, ts + row["lifetime"], th))
    return Session(th, row["kind"], row["code_id"], row["csrf"], bool(row["remember"]))


def delete_session(conn, token_hash: str):
    conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))


def purge_expired(conn):
    conn.execute("DELETE FROM sessions WHERE expires<?", (db.now(),))
