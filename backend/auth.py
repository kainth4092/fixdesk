"""
Single-User Operator Authentication, Session Cookies, CSRF & Login Rate Limiting
---------------------------------------------------------------------------------
Reads ADMIN_USERNAME, ADMIN_PASSWORD_HASH, and SESSION_SECRET strictly from `.env`.
Never prints secrets or hashes. Uses Python stdlib `hashlib.scrypt` + `hmac`.
"""

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response, status

logger = logging.getLogger("fixdesk_auth")

SESSION_COOKIE_NAME = "fixdesk_session"
DEFAULT_SESSION_TTL_SECONDS = 43200  # 12 hours
DEFAULT_LOGIN_MAX_ATTEMPTS = 5
DEFAULT_LOGIN_WINDOW_SECONDS = 60

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


class LoginRateLimitError(RuntimeError):
    """Raised when too many failed login attempts occur within the rate-limit window."""


@dataclass
class OperatorSession:
    """Verified signed-in operator extracted from the httpOnly cookie."""

    username: str
    session_id: str
    csrf_token: str
    expires_at: int


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def hash_password(password: str) -> str:
    """Hash a password with per-user random salt using scrypt."""
    if not password or len(password) < 4:
        raise ValueError("Password must be at least 4 characters.")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt:{_b64u_encode(salt)}:{_b64u_encode(dk)}"


def verify_password(password: str, encoded_hash: str) -> bool:
    """Constant-time password check against `scrypt:salt:dk` (or legacy `scrypt$salt$dk`) hash."""
    if not password or not encoded_hash:
        return False
    raw = encoded_hash.strip()
    sep = ":" if raw.startswith("scrypt:") else "$"
    parts = raw.split(sep)
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = _b64u_decode(parts[1])
        expected_dk = _b64u_decode(parts[2])
        actual_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=_SCRYPT_N,
            r=_SCRYPT_R,
            p=_SCRYPT_P,
            dklen=len(expected_dk),
        )
        return hmac.compare_digest(actual_dk, expected_dk)
    except Exception:
        return False


def get_auth_config() -> Dict[str, Any]:
    """Load current auth configuration cleanly from environment variables."""
    username = (os.environ.get("ADMIN_USERNAME") or "admin").strip() or "admin"
    password_hash = (os.environ.get("ADMIN_PASSWORD_HASH") or "").strip()
    session_secret = (os.environ.get("SESSION_SECRET") or "").strip()
    ttl = int(os.environ.get("SESSION_TTL_SECONDS", str(DEFAULT_SESSION_TTL_SECONDS)) or DEFAULT_SESSION_TTL_SECONDS)
    configured = bool(password_hash and session_secret)
    return {
        "username": username,
        "password_hash": password_hash,
        "session_secret": session_secret,
        "ttl_seconds": max(300, ttl),
        "configured": configured,
    }


def _sign_payload(payload_b64: str, secret: str) -> str:
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64u_encode(sig)


def create_session_token(username: str, secret: str, ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS) -> tuple[str, OperatorSession]:
    """Mint a signed session cookie value + per-session CSRF token."""
    now = int(time.time())
    exp = now + ttl_seconds
    session_id = secrets.token_hex(16)
    csrf_token = secrets.token_urlsafe(24)
    payload = {
        "sub": username,
        "sid": session_id,
        "csrf": csrf_token,
        "iat": now,
        "exp": exp,
    }
    payload_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _sign_payload(payload_b64, secret)
    token = f"{payload_b64}.{sig}"
    return token, OperatorSession(username=username, session_id=session_id, csrf_token=csrf_token, expires_at=exp)


def verify_session_token(token: str, secret: str) -> Optional[OperatorSession]:
    """Verify HMAC signature and expiry of a session cookie without side effects."""
    if not token or not secret or "." not in token:
        return None
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = _sign_payload(payload_b64, secret)
        if not hmac.compare_digest(sig, expected_sig):
            return None
        data = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
        exp = int(data.get("exp") or 0)
        if exp <= int(time.time()):
            return None
        sub = str(data.get("sub") or "").strip()
        sid = str(data.get("sid") or "").strip()
        csrf = str(data.get("csrf") or "").strip()
        if not sub or not sid or not csrf:
            return None
        return OperatorSession(username=sub, session_id=sid, csrf_token=csrf, expires_at=exp)
    except Exception:
        return None


class LoginRateLimiter:
    """Thread-safe sliding-window rate limiter protecting POST /auth/login."""

    def __init__(
        self,
        max_attempts: int = DEFAULT_LOGIN_MAX_ATTEMPTS,
        window_seconds: int = DEFAULT_LOGIN_WINDOW_SECONDS,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._failures: Dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def check_allowed(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            recent = self._prune(key, now)
            if len(recent) >= self.max_attempts:
                raise LoginRateLimitError(
                    f"Too many failed login attempts. Try again in {self.window_seconds}s."
                )

    def record_failure(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            recent = self._prune(key, now)
            recent.append(now)
            self._failures[key] = recent
            return len(recent)

    def reset(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._failures.clear()
            else:
                self._failures.pop(key, None)


login_rate_limiter = LoginRateLimiter()


def _client_key(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    host = forwarded or (request.client.host if request.client else "unknown")
    return host or "unknown"


def _should_set_secure_cookie(request: Request) -> bool:
    if os.environ.get("SESSION_COOKIE_SECURE", "").strip() == "1":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").strip().lower()
    return proto == "https" or request.url.scheme == "https"


def authenticate_and_issue_cookie(
    request: Request,
    response: Response,
    *,
    username: str,
    password: str,
) -> OperatorSession:
    """Validate login credentials with rate limiting and attach signed httpOnly cookie."""
    key = _client_key(request)
    login_rate_limiter.check_allowed(key)

    cfg = get_auth_config()
    if not cfg["configured"]:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Operator login is not configured. Set ADMIN_PASSWORD_HASH and SESSION_SECRET in .env.",
        )

    user_ok = hmac.compare_digest(username.strip(), cfg["username"])
    pass_ok = verify_password(password, cfg["password_hash"])
    if not (user_ok and pass_ok):
        attempts = login_rate_limiter.record_failure(key)
        remaining = max(0, login_rate_limiter.max_attempts - attempts)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid username or password ({remaining} attempt(s) left before cooldown).",
        )

    login_rate_limiter.reset(key)
    token, session = create_session_token(
        username=cfg["username"],
        secret=cfg["session_secret"],
        ttl_seconds=cfg["ttl_seconds"],
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=cfg["ttl_seconds"],
        httponly=True,
        samesite="lax",
        secure=_should_set_secure_cookie(request),
        path="/",
    )
    return session


def clear_session_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_should_set_secure_cookie(request),
    )


def get_optional_operator(request: Request) -> Optional[OperatorSession]:
    """Return active OperatorSession from cookie, or None if unauthenticated."""
    cfg = get_auth_config()
    if not cfg["session_secret"]:
        return None
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME, "")
    return verify_session_token(cookie_val, cfg["session_secret"])


def require_operator(request: Request) -> OperatorSession:
    """FastAPI dependency requiring a valid signed-in operator session."""
    session = get_optional_operator(request)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Operator login required for this action.",
        )
    return session


def require_operator_csrf(request: Request) -> OperatorSession:
    """FastAPI dependency requiring BOTH valid session cookie AND matching X-CSRF-Token header."""
    session = require_operator(request)
    csrf_header = (request.headers.get("x-csrf-token") or "").strip()
    if not csrf_header or not hmac.compare_digest(csrf_header, session.csrf_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token.",
        )
    return session


def _upsert_env_keys(env_path: Path, updates: Dict[str, str]) -> None:
    """Safely add or replace keys in `.env` without printing values."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    seen = set()
    out_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in updates:
                out_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        out_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            out_lines.append(f"{k}={v}")
    env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def main() -> None:
    """CLI helper to configure ADMIN_PASSWORD_HASH and SESSION_SECRET cleanly in `.env`."""
    parser = argparse.ArgumentParser(description="Set FixDesk operator password hash cleanly in .env")
    parser.add_argument("--set-password", action="store_true", help="Prompt and write ADMIN_PASSWORD_HASH + SESSION_SECRET into .env")
    parser.add_argument("--username", default="admin", help="Operator username (default: admin)")
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    args = parser.parse_args()

    if not args.set_password:
        parser.print_help()
        return

    pwd1 = getpass.getpass("Enter FixDesk operator password: ")
    pwd2 = getpass.getpass("Confirm FixDesk operator password: ")
    if pwd1 != pwd2:
        raise SystemExit("Passwords do not match.")
    hashed = hash_password(pwd1)
    env_path = Path(args.env_file).resolve()
    existing_secret = ""
    if env_path.exists():
        for ln in env_path.read_text(encoding="utf-8").splitlines():
            if ln.strip().startswith("SESSION_SECRET="):
                existing_secret = ln.split("=", 1)[1].strip()
    updates = {
        "ADMIN_USERNAME": args.username.strip() or "admin",
        "ADMIN_PASSWORD_HASH": hashed,
        "SESSION_SECRET": existing_secret or secrets.token_hex(32),
    }
    _upsert_env_keys(env_path, updates)
    print(f"Updated operator auth configuration in {env_path.name} for user '{updates['ADMIN_USERNAME']}'.")


if __name__ == "__main__":
    main()
