"""
Role-Based Operator Authentication, Session Cookies, CSRF & Rate Limiting
-------------------------------------------------------------------------
Supports `viewer`, `reviewer`, and `admin` roles with `scrypt` password hashes
and `SESSION_SECRET` read strictly from `.env` (never committed or printed).
Uses Python stdlib `hashlib.scrypt` + `hmac`.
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
from typing import Any, Callable, Dict, Iterable, Optional

from fastapi import HTTPException, Request, Response, status

logger = logging.getLogger("fixdesk_auth")

SESSION_COOKIE_NAME = "fixdesk_session"
DEFAULT_SESSION_TTL_SECONDS = 43200  # 12 hours
DEFAULT_LOGIN_MAX_ATTEMPTS = 5
DEFAULT_LOGIN_WINDOW_SECONDS = 60
DEFAULT_API_RATE_LIMIT_PER_MINUTE = 120

VALID_ROLES = ("viewer", "reviewer", "admin")

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


class LoginRateLimitError(RuntimeError):
    """Raised when too many failed login attempts occur within the rate-limit window."""


class ApiRateLimitError(RuntimeError):
    """Raised when too many mutating API calls occur within the rate-limit window."""


@dataclass
class OperatorSession:
    """Verified signed-in operator extracted from the httpOnly session cookie."""

    username: str
    session_id: str
    csrf_token: str
    expires_at: int
    role: str = "admin"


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


def _load_configured_users() -> Dict[str, Dict[str, str]]:
    """
    Load configured local users cleanly from `.env`:
    - Primary admin (`ADMIN_USERNAME` + `ADMIN_PASSWORD_HASH`) -> role `admin`
    - Optional reviewer (`REVIEWER_USERNAME` + `REVIEWER_PASSWORD_HASH`) -> role `reviewer`
    - Optional viewer (`VIEWER_USERNAME` + `VIEWER_PASSWORD_HASH`) -> role `viewer`
    - Optional `FIXDESK_USERS_JSON` map `{username: {password_hash, role}}`
    """
    users: Dict[str, Dict[str, str]] = {}

    role_env_pairs = (
        ("admin", "ADMIN_USERNAME", "ADMIN_PASSWORD_HASH", "admin"),
        ("reviewer", "REVIEWER_USERNAME", "REVIEWER_PASSWORD_HASH", "reviewer"),
        ("viewer", "VIEWER_USERNAME", "VIEWER_PASSWORD_HASH", "viewer"),
    )
    for default_user, user_var, hash_var, role_name in role_env_pairs:
        uname = (os.environ.get(user_var) or default_user).strip() or default_user
        pw_hash = (os.environ.get(hash_var) or "").strip()
        if pw_hash:
            users[uname] = {"username": uname, "password_hash": pw_hash, "role": role_name}

    raw_extra = (os.environ.get("FIXDESK_USERS_JSON") or "").strip()
    if raw_extra:
        try:
            parsed = json.loads(raw_extra)
            if isinstance(parsed, dict):
                for uname, info in parsed.items():
                    if not isinstance(info, dict):
                        continue
                    pw_hash = str(info.get("password_hash") or "").strip()
                    role = str(info.get("role") or "viewer").strip().lower()
                    if pw_hash and role in VALID_ROLES:
                        clean_u = str(uname).strip()
                        if clean_u:
                            users[clean_u] = {"username": clean_u, "password_hash": pw_hash, "role": role}
        except Exception:
            logger.warning("Ignoring malformed FIXDESK_USERS_JSON environment entry.")

    return users


def get_auth_config() -> Dict[str, Any]:
    """Load current auth configuration cleanly from environment variables."""
    username = (os.environ.get("ADMIN_USERNAME") or "admin").strip() or "admin"
    password_hash = (os.environ.get("ADMIN_PASSWORD_HASH") or "").strip()
    session_secret = (os.environ.get("SESSION_SECRET") or "").strip()
    ttl = int(os.environ.get("SESSION_TTL_SECONDS", str(DEFAULT_SESSION_TTL_SECONDS)) or DEFAULT_SESSION_TTL_SECONDS)
    users = _load_configured_users()
    configured = bool(users and session_secret)
    return {
        "username": username,
        "password_hash": password_hash,
        "users": users,
        "roles_configured": sorted({u["role"] for u in users.values()}),
        "session_secret": session_secret,
        "ttl_seconds": max(300, ttl),
        "configured": configured,
    }


def _sign_payload(payload_b64: str, secret: str) -> str:
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64u_encode(sig)


def create_session_token(
    username: str,
    secret: str,
    ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    role: str = "admin",
) -> tuple[str, OperatorSession]:
    """Mint a signed session cookie value + per-session CSRF token + RBAC role."""
    clean_role = role if role in VALID_ROLES else "viewer"
    now = int(time.time())
    exp = now + ttl_seconds
    session_id = secrets.token_hex(16)
    csrf_token = secrets.token_urlsafe(24)
    payload = {
        "sub": username,
        "role": clean_role,
        "sid": session_id,
        "csrf": csrf_token,
        "iat": now,
        "exp": exp,
    }
    payload_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _sign_payload(payload_b64, secret)
    token = f"{payload_b64}.{sig}"
    return token, OperatorSession(
        username=username,
        session_id=session_id,
        csrf_token=csrf_token,
        expires_at=exp,
        role=clean_role,
    )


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
        role = str(data.get("role") or "admin").strip().lower()
        if role not in VALID_ROLES:
            return None
        if not sub or not sid or not csrf:
            return None
        return OperatorSession(
            username=sub,
            session_id=sid,
            csrf_token=csrf,
            expires_at=exp,
            role=role,
        )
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


class ApiRateLimiter:
    """Thread-safe sliding-window rate limiter protecting mutating API endpoints."""

    def __init__(self, window_seconds: int = 60) -> None:
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: Dict[str, list[float]] = {}

    def _limit(self) -> int:
        try:
            return max(1, int(os.environ.get("API_RATE_LIMIT_PER_MINUTE", str(DEFAULT_API_RATE_LIMIT_PER_MINUTE)).strip()))
        except ValueError:
            return DEFAULT_API_RATE_LIMIT_PER_MINUTE

    def check_and_record(self, key: str) -> None:
        now = time.monotonic()
        limit = self._limit()
        cutoff = now - self.window_seconds
        with self._lock:
            recent = [t for t in self._hits.get(key, []) if t > cutoff]
            if len(recent) >= limit:
                self._hits[key] = recent
                raise ApiRateLimitError(
                    f"API rate limit reached ({limit} mutations/minute). Please slow down."
                )
            recent.append(now)
            self._hits[key] = recent

    def reset(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


login_rate_limiter = LoginRateLimiter()
api_rate_limiter = ApiRateLimiter()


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

    clean_user = username.strip()
    users = cfg["users"]
    matched_entry: Optional[Dict[str, str]] = None
    for known_uname, entry in users.items():
        if hmac.compare_digest(clean_user, known_uname):
            matched_entry = entry
            break

    # Always run scrypt verification to reduce timing differences when username misses
    candidate_hash = matched_entry["password_hash"] if matched_entry else cfg["password_hash"]
    pass_ok = verify_password(password, candidate_hash) if candidate_hash else False

    if not (matched_entry is not None and pass_ok):
        attempts = login_rate_limiter.record_failure(key)
        remaining = max(0, login_rate_limiter.max_attempts - attempts)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid username or password ({remaining} attempt(s) left before cooldown).",
        )

    login_rate_limiter.reset(key)
    token, session = create_session_token(
        username=matched_entry["username"],
        secret=cfg["session_secret"],
        ttl_seconds=cfg["ttl_seconds"],
        role=matched_entry["role"],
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
    """FastAPI dependency requiring valid session cookie, matching X-CSRF-Token header, and API rate limit."""
    session = require_operator(request)
    csrf_header = (request.headers.get("x-csrf-token") or "").strip()
    if not csrf_header or not hmac.compare_digest(csrf_header, session.csrf_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token.",
        )
    try:
        api_rate_limiter.check_and_record(f"{_client_key(request)}:{session.username}")
    except ApiRateLimitError as rle:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(rle),
        )
    return session


def require_role(*allowed_roles: Iterable[str] | str) -> Callable[[Request], OperatorSession]:
    """
    FastAPI dependency factory enforcing authentication + CSRF + rate limit + RBAC role membership.
    Example: `Depends(require_role("reviewer", "admin"))`
    """
    normalized_roles = tuple(
        str(r).strip().lower()
        for item in allowed_roles
        for r in (item if isinstance(item, (list, tuple, set)) else [item])
    )

    def _dependency(request: Request) -> OperatorSession:
        session = require_operator_csrf(request)
        if session.role not in normalized_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Permission denied: role '{session.role}' is not authorized "
                    f"(requires {', '.join(normalized_roles)})."
                ),
            )
        return session

    return _dependency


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
    """CLI helper to configure role credentials (`admin`, `reviewer`, `viewer`) cleanly in `.env`."""
    parser = argparse.ArgumentParser(description="Set FixDesk operator password hash cleanly in .env")
    parser.add_argument("--set-password", action="store_true", help="Prompt and write role password hash + SESSION_SECRET into .env")
    parser.add_argument("--username", default="", help="Username (defaults to role name: admin, reviewer, or viewer)")
    parser.add_argument("--role", default="admin", choices=VALID_ROLES, help="RBAC role (viewer, reviewer, admin)")
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    args = parser.parse_args()

    if not args.set_password:
        parser.print_help()
        return

    role = args.role
    username = (args.username or role).strip() or role
    pwd1 = getpass.getpass(f"Enter FixDesk password for {username} ({role}): ")
    pwd2 = getpass.getpass("Confirm password: ")
    if pwd1 != pwd2:
        raise SystemExit("Passwords do not match.")
    hashed = hash_password(pwd1)
    env_path = Path(args.env_file).resolve()
    existing_secret = ""
    if env_path.exists():
        for ln in env_path.read_text(encoding="utf-8").splitlines():
            if ln.strip().startswith("SESSION_SECRET="):
                existing_secret = ln.split("=", 1)[1].strip()

    prefix = role.upper()
    updates = {
        f"{prefix}_USERNAME": username,
        f"{prefix}_PASSWORD_HASH": hashed,
        "SESSION_SECRET": existing_secret or secrets.token_hex(32),
    }
    _upsert_env_keys(env_path, updates)
    print(f"Updated operator auth configuration in {env_path.name} for user '{username}' (role={role}).")


if __name__ == "__main__":
    main()
