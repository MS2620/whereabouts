"""Per-device token provisioning and constant-time verification."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

TOKEN_BYTES = 32  # 256 bits


def generate_token() -> str:
    """Return a fresh 256-bit URL-safe token (shown to the user exactly once)."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_match(token: str, stored_hash: str | None) -> bool:
    """Constant-time comparison of a presented token against a stored hash."""
    if not stored_hash:
        return False
    return hmac.compare_digest(hash_token(token), stored_hash)


def extract_token(header_value: str | None) -> str | None:
    """Return the device token from an Authorization header, or None.

    OwnTracks on Android can only sign in with a username and password (HTTP Basic), so the
    token is accepted as that password too. The username is ignored: the token identifies the
    device. It never contains a colon, which is why everything up to the last one is the name.
    """
    parts = (header_value or "").split(None, 1)
    if len(parts) != 2:
        return None
    scheme, token = parts[0].lower(), parts[1].strip()
    if scheme == "basic":
        try:
            token = base64.b64decode(token, validate=True).decode("utf-8")
        except ValueError:
            return None
        token = token.rpartition(":")[2].strip()
    elif scheme != "bearer":
        return None
    return token or None
