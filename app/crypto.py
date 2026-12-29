"""Encryption / hashing helpers. SECRET_KEY comes from .env and never leaves the server."""
import base64
import hashlib
import hmac
import os
import secrets

from cryptography.fernet import Fernet, InvalidToken


def _secret_key() -> bytes:
    key = os.environ.get("SECRET_KEY", "")
    if len(key) < 32:
        raise RuntimeError("SECRET_KEY missing or too short - run: openssl rand -hex 32, and put it in .env")
    return key.encode()


def _fernet() -> Fernet:
    digest = hashlib.sha256(b"mesh-telemetry-fernet:" + _secret_key()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str | None) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return ""


def keyed_hash(value: str) -> str:
    """Deterministic keyed hash for guest codes (lookup without storing the code)."""
    return hmac.new(_secret_key(), b"guest:" + value.encode(), hashlib.sha256).hexdigest()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


# No 0/O/1/I/L to keep codes easy to read out or type on a phone.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def new_guest_code(length: int = 12) -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))
    return "-".join(raw[i:i + 4] for i in range(0, length, 4))


def normalise_code(code: str) -> str:
    c = "".join(ch for ch in code.upper() if ch.isalnum())
    return "-".join(c[i:i + 4] for i in range(0, len(c), 4))
