import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path
from typing import Optional

from fastapi import Request

AUTH_COOKIE_NAME = "comfy_oneclick_auth"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days
_SECRET_FILE = Path("/tmp/.comfy_oneclick_auth_secret") if os.name == "posix" else Path.home() / ".comfy_oneclick_auth_secret"


def get_configured_password() -> str:
    """Return configured password from COMFYUI_PASSWORD env var.

    Defaults to 'password' when unset; set COMFYUI_PASSWORD='' explicitly to disable auth.
    """
    if "COMFYUI_PASSWORD" not in os.environ:
        return "password"
    return os.environ.get("COMFYUI_PASSWORD", "")


def is_auth_enabled() -> bool:
    return bool(get_configured_password())


def _get_signing_secret() -> bytes:
    env_secret = (os.getenv("AUTH_SECRET") or "").strip()
    if env_secret:
        base = env_secret
    else:
        try:
            if _SECRET_FILE.is_file():
                base = _SECRET_FILE.read_text(encoding="utf-8").strip()
            else:
                base = secrets.token_hex(32)
                _SECRET_FILE.write_text(base, encoding="utf-8")
                if os.name == "posix":
                    os.chmod(_SECRET_FILE, 0o600)
        except Exception:
            base = "comfy-oneclick-fallback-secret"
    # Bind signing key to the current password so changing COMFYUI_PASSWORD invalidates old sessions
    pw_hash = hashlib.sha256(get_configured_password().encode("utf-8")).hexdigest()
    return hashlib.sha256(f"{base}:{pw_hash}".encode("utf-8")).digest()


def verify_password(candidate: str) -> bool:
    expected = get_configured_password()
    if not expected:
        return True
    return hmac.compare_digest(
        (candidate or "").encode("utf-8"),
        expected.encode("utf-8"),
    )


def create_session_token(ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    expires = int(time.time()) + ttl_seconds
    nonce = secrets.token_hex(8)
    payload = f"{expires}.{nonce}"
    sig = hmac.new(_get_signing_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: Optional[str]) -> bool:
    if not is_auth_enabled():
        return True
    if not token or token.count(".") != 2:
        return False
    expires_str, nonce, provided_sig = token.split(".", 2)
    if not expires_str.isdigit():
        return False
    if int(expires_str) < int(time.time()):
        return False
    payload = f"{expires_str}.{nonce}"
    expected_sig = hmac.new(_get_signing_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_sig.encode("utf-8"), expected_sig.encode("utf-8"))


def sanitize_next_url(next_url: Optional[str]) -> str:
    """Only allow safe relative redirect paths starting with a single '/'."""
    val = (next_url or "").strip()
    if not val or not val.startswith("/") or val.startswith("//"):
        return "/"
    if val.startswith(("/login", "/auth/login", "/_auth/login")):
        return "/"
    return val


def is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def is_direct_loopback(request: Request) -> bool:
    """True only for direct local loopback calls (like start.sh), never proxied browser requests."""
    if request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip"):
        return False
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost")


def is_request_authenticated(request: Request) -> bool:
    if not is_auth_enabled():
        return True
    token = request.cookies.get(AUTH_COOKIE_NAME)
    if verify_session_token(token):
        return True
    # Also support Authorization: Bearer <password> for automated CLI/API clients
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
        if verify_password(candidate):
            return True
    return False
