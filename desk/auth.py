"""Login for the Desk page when it is reached over the internet (behind HTTPS).

The password is never stored: only a salted PBKDF2-SHA256 hash (DESK_LOGIN_HASH).
Sessions are random tokens kept in memory; a restart logs everyone out.
Too many wrong passwords from one address locks that address out for a while.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from typing import Callable

ITERATIONS = 310_000
SESSION_SECONDS = 12 * 3600
MAX_FAILS = 5
FAIL_WINDOW_SECONDS = 600
LOCK_SECONDS = 900
MIN_PASSWORD_LENGTH = 12


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                     bytes.fromhex(salt_hex), int(iterations))
    except (ValueError, TypeError, AttributeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


class Sessions:
    def __init__(self, now: Callable[[], float] = time.time):
        self.now = now
        self._tokens: dict[str, float] = {}

    def create(self) -> str:
        self._prune()
        token = secrets.token_urlsafe(32)
        self._tokens[token] = self.now() + SESSION_SECONDS
        return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        expires = self._tokens.get(token)
        if expires is None:
            return False
        if expires < self.now():
            self._tokens.pop(token, None)
            return False
        return True

    def revoke(self, token: str | None) -> None:
        if token:
            self._tokens.pop(token, None)

    def _prune(self) -> None:
        now = self.now()
        for token, expires in list(self._tokens.items()):
            if expires < now:
                del self._tokens[token]


class LoginGuard:
    """Counts wrong passwords per address."""

    def __init__(self, now: Callable[[], float] = time.time):
        self.now = now
        self._fails: dict[str, deque] = {}
        self._locked_until: dict[str, float] = {}

    def wait_seconds(self, address: str) -> int:
        left = self._locked_until.get(address, 0.0) - self.now()
        return int(left) + 1 if left > 0 else 0

    def failed(self, address: str) -> None:
        now = self.now()
        fails = self._fails.setdefault(address, deque())
        fails.append(now)
        while fails and now - fails[0] > FAIL_WINDOW_SECONDS:
            fails.popleft()
        if len(fails) >= MAX_FAILS:
            self._locked_until[address] = now + LOCK_SECONDS
            fails.clear()

    def succeeded(self, address: str) -> None:
        self._fails.pop(address, None)
        self._locked_until.pop(address, None)
