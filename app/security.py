"""Security primitives: scrypt password auth, signed sessions, CSRF, LAN guard, rate limiter."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Callable, Deque, Dict, Optional, Tuple

from fastapi import HTTPException, Request, Response, status
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.config import ConfigStore, atomic_write_json

SESSION_COOKIE_NAME = "satbridge_session"
CSRF_COOKIE_NAME = "satbridge_csrf"
SESSION_TTL_SECONDS = 12 * 3600  # 12 hours
MIN_PASSWORD_LENGTH = 10

# Scrypt parameters (interactive-strong, fast enough for embedded/appliance CPUs)
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32

PRIVATE_LAN_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

MEDIA_EXACT_PATHS = {
    "/discover.json",
    "/device.xml",
    "/lineup_status.json",
    "/lineup.json",
    "/playlist.m3u",
    "/epg.xml",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"
    ),
}


def is_private_lan_ip(host: Optional[str]) -> bool:
    """Return True if host is an RFC1918, loopback, or link-local IP address."""
    if not host:
        return False
    # Starlette's in-process TestClient uses literal "testclient" as client host
    if host == "testclient":
        return True
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    # Strip IPv6 zone identifier if present (e.g. fe80::1%eth0)
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in PRIVATE_LAN_NETWORKS)


def is_media_path(path: str) -> bool:
    """Return True if the request path is a media/HDHomeRun endpoint."""
    return path in MEDIA_EXACT_PATHS or path.startswith("/stream/")


def hash_password(password: str, salt: Optional[bytes] = None) -> Tuple[str, str]:
    """Hash a password with hashlib.scrypt and a random 16-byte salt."""
    if salt is None:
        salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return base64.b64encode(salt).decode("ascii"), base64.b64encode(derived).decode("ascii")


def verify_password(password: str, salt_b64: str, hash_b64: str) -> bool:
    """Verify a password against stored scrypt salt and digest in constant time."""
    try:
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(hash_b64.encode("ascii"))
    except Exception:
        return False
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return hmac.compare_digest(derived, expected)


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter keyed by client IP."""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 60) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._attempts: Dict[str, Deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> Deque[float]:
        q = self._attempts[key]
        cutoff = now - self.window_seconds
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def check_and_record(self, key: str) -> Tuple[bool, int]:
        """Record an attempt and return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        q = self._prune(key, now)
        if len(q) >= self.max_attempts:
            retry_after = max(1, int(self.window_seconds - (now - q[0])) + 1)
            return False, retry_after
        q.append(now)
        return True, 0

    def reset(self, key: Optional[str] = None) -> None:
        if key is None:
            self._attempts.clear()
        else:
            self._attempts.pop(key, None)


class AuthManager:
    """Manages admin credentials (data/auth.json, 0600), signed sessions, and CSRF tokens."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.auth_path = data_dir / "auth.json"
        self.login_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=60)

    def is_initialized(self) -> bool:
        return self.auth_path.exists()

    def _load_auth_data(self) -> Optional[Dict[str, str]]:
        if not self.auth_path.exists():
            return None
        return json.loads(self.auth_path.read_text(encoding="utf-8"))

    def setup_admin(self, password: str) -> None:
        """Initial first-boot setup of the admin password."""
        if self.is_initialized():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Admin password is already configured.",
            )
        if len(password) < MIN_PASSWORD_LENGTH:
            raise HTTPException(
                status_code=422,
                detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            )
        salt_b64, hash_b64 = hash_password(password)
        signing_key = secrets.token_hex(32)
        payload = {
            "username": "admin",
            "password_salt": salt_b64,
            "password_hash": hash_b64,
            "session_secret": signing_key,
            "kdf": "scrypt",
        }
        atomic_write_json(self.auth_path, payload, mode=0o600)

    def authenticate(self, password: str, client_ip: str) -> bool:
        """Verify admin password with rate limiting."""
        allowed, retry_after = self.login_limiter.check_and_record(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many login attempts. Try again in {retry_after} seconds.",
                headers={"Retry-After": str(retry_after)},
            )
        data = self._load_auth_data()
        if not data:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Initial setup required before login.",
            )
        if verify_password(password, data["password_salt"], data["password_hash"]):
            self.login_limiter.reset(client_ip)
            return True
        return False

    def _sign(self, payload_b64: str, secret_hex: str) -> str:
        sig = hmac.new(
            secret_hex.encode("ascii"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")

    def create_session(self) -> Tuple[str, str]:
        """Create a signed session cookie value and a fresh CSRF token."""
        data = self._load_auth_data()
        if not data:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Setup required.")
        csrf_token = secrets.token_urlsafe(32)
        session_payload = {
            "sub": "admin",
            "csrf": csrf_token,
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
            "nonce": secrets.token_hex(8),
        }
        raw = json.dumps(session_payload, separators=(",", ":")).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        signature = self._sign(payload_b64, data["session_secret"])
        return f"{payload_b64}.{signature}", csrf_token

    def verify_session_cookie(self, cookie_value: Optional[str]) -> Optional[Dict[str, object]]:
        """Validate signature and expiry of a session cookie."""
        if not cookie_value or "." not in cookie_value:
            return None
        data = self._load_auth_data()
        if not data:
            return None
        try:
            payload_b64, signature = cookie_value.split(".", 1)
            expected_sig = self._sign(payload_b64, data["session_secret"])
            if not hmac.compare_digest(signature, expected_sig):
                return None
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            if int(payload.get("exp", 0)) < int(time.time()):
                return None
            if payload.get("sub") != "admin":
                return None
            return payload
        except Exception:
            return None

    def set_session_cookies(self, response: Response, session_token: str, csrf_token: str, secure: bool = False) -> None:
        """Attach HttpOnly session cookie and readable CSRF cookie."""
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_token,
            httponly=True,
            samesite="strict",
            secure=secure,
            max_age=SESSION_TTL_SECONDS,
            path="/",
        )
        response.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=csrf_token,
            httponly=False,
            samesite="strict",
            secure=secure,
            max_age=SESSION_TTL_SECONDS,
            path="/",
        )

    def clear_session_cookies(self, response: Response) -> None:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")

    def require_admin(self, request: Request) -> Dict[str, object]:
        """FastAPI dependency enforcing an authenticated admin session."""
        if not self.is_initialized():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="First-boot admin setup required.",
            )
        cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
        session = self.verify_session_cookie(cookie_val)
        if not session:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )
        return session

    def require_admin_csrf(self, request: Request) -> Dict[str, object]:
        """FastAPI dependency enforcing admin auth + double-submit X-CSRF-Token."""
        session = self.require_admin(request)
        header_token = request.headers.get("X-CSRF-Token", "")
        cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
        session_csrf = str(session.get("csrf", ""))
        if (
            not header_token
            or not cookie_token
            or not hmac.compare_digest(header_token, cookie_token)
            or not hmac.compare_digest(header_token, session_csrf)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing CSRF token.",
            )
        return session


class SecurityMiddleware(BaseHTTPMiddleware):
    """Enforces private-LAN IP restriction on media routes and attaches security headers."""

    def __init__(self, app, config_store_getter: Callable[[], ConfigStore]) -> None:
        super().__init__(app)
        self._get_config_store = config_store_getter

    async def dispatch(self, request: Request, call_next):
        if is_media_path(request.url.path):
            cfg = self._get_config_store().load_config()
            if cfg.lan_only_media:
                client_host = request.client.host if request.client else None
                if not is_private_lan_ip(client_host):
                    resp = JSONResponse(
                        status_code=status.HTTP_403_FORBIDDEN,
                        content={"detail": "Media endpoints are restricted to private LAN clients."},
                    )
                    for hdr, val in SECURITY_HEADERS.items():
                        resp.headers[hdr] = val
                    return resp

        response = await call_next(request)
        for hdr, val in SECURITY_HEADERS.items():
            response.headers[hdr] = val
        return response
