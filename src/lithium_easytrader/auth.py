"""Dashboard authentication, scrypt password hashing, signed cookies, CSRF, and rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from collections import defaultdict, deque

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SESSION_TTL_SECONDS = 12 * 3600
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,31}$")
# Valid scrypt hash used for constant-time dummy checks when username is unknown
DUMMY_SCRYPT_HASH = (
    "$scrypt$n=16384,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA==$"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
)


def normalize_username(username: str) -> str:
    """Normalize and validate a dashboard username for safe DB and filesystem use."""
    cleaned = username.strip().lower()
    if ".." in cleaned or not USERNAME_RE.match(cleaned):
        raise ValueError(
            "Username must be 2–32 chars (lowercase letters, digits, _, ., -) "
            "starting with a letter or digit, without '..'"
        )
    return cleaned


def _scrypt_encode(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    hash_b64 = base64.urlsafe_b64encode(digest).decode("ascii")
    return f"$scrypt$n={SCRYPT_N},r={SCRYPT_R},p={SCRYPT_P}${salt_b64}${hash_b64}"


def hash_password(password: str, *, min_length: int = 8) -> str:
    """Hash a plaintext password using memory-hard scrypt in portable string format."""
    if len(password) < min_length:
        raise ValueError(f"Password must be at least {min_length} characters long")
    return _scrypt_encode(password)


def verify_scrypt_hash(password: str, encoded: str) -> bool:
    """Verify a password against a $scrypt$... encoded hash in constant time."""
    try:
        parts = encoded.strip().split("$")
        if len(parts) != 5 or parts[1] != "scrypt":
            return False
        params = dict(item.split("=", 1) for item in parts[2].split(","))
        n = int(params["n"])
        r = int(params["r"])
        p = int(params["p"])
        salt = base64.urlsafe_b64decode(parts[3].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def verify_credentials(
    username: str,
    password: str,
    expected_username: str,
    password_hash: str,
    fallback_password: str = "",
) -> bool:
    """Authenticate dashboard credentials in constant time."""
    user_ok = hmac.compare_digest(username.strip(), expected_username.strip())
    if password_hash.strip():
        pass_ok = verify_scrypt_hash(password, password_hash)
    elif fallback_password:
        pass_ok = hmac.compare_digest(password, fallback_password)
    else:
        pass_ok = False
    return user_ok and pass_ok


def verify_user_password(password: str, password_hash: str | None) -> bool:
    """Verify a plaintext password against a stored hash (constant-time dummy fallback)."""
    if not password_hash or not password_hash.strip():
        verify_scrypt_hash(password, DUMMY_SCRYPT_HASH)
        return False
    return verify_scrypt_hash(password, password_hash)


def create_session_token(username: str, secret: str, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    """Create an HMAC-SHA256 signed session cookie token."""
    exp = int(time.time()) + ttl_seconds
    nonce = secrets.token_urlsafe(16)
    payload = f"{username}|{exp}|{nonce}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    raw = f"{payload}|{sig}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def verify_session_token(token: str | None, secret: str) -> str | None:
    """Validate signed session cookie token and return authenticated username or None."""
    if not token:
        return None
    try:
        raw_bytes = base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw_bytes).decode("ascii") != token:
            return None
        decoded = raw_bytes.decode("utf-8")
        username, exp_str, nonce, sig = decoded.rsplit("|", 3)
        payload = f"{username}|{exp_str}|{nonce}"
        expected_sig = hmac.new(
            secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        if int(exp_str) < int(time.time()):
            return None
        return username
    except Exception:
        return None


def create_csrf_token(session_id: str, secret: str) -> str:
    """Create a deterministic HMAC-SHA256 CSRF token bound to the current session/context."""
    nonce = secrets.token_urlsafe(12)
    msg = f"csrf|{session_id}|{nonce}"
    sig = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{nonce}.{sig}"


def verify_csrf_token(token: str | None, session_id: str, secret: str) -> bool:
    """Verify a CSRF token bound to the caller's session/context."""
    if not token or "." not in token:
        return False
    try:
        nonce, sig = token.split(".", 1)
        msg = f"csrf|{session_id}|{nonce}"
        expected = hmac.new(
            secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


class LoginRateLimiter:
    """Simple sliding-window login failure limiter."""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        dq = self._failures[key]
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        dq = self._prune(key, now)
        return len(dq) >= self.max_attempts

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        dq = self._prune(key, now)
        dq.append(now)

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)
