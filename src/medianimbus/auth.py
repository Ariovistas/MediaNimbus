"""Workspace identity and authorization (MN-C001).

Two kinds of bearer credential are understood:

* **Signed access tokens** (JWT, HS256) from a configured issuer. Every claim that
  matters is checked: signature, ``iss``, ``aud``, ``exp``/``nbf`` (with a small
  clock skew), ``token_use == "access"`` and the scopes the route needs. The
  owner is resolved from ``(iss, sub)`` through the ``identities`` table, never
  from anything the client claims about itself.
* **Local dev identity**: an opaque per-owner token for the loopback-only local
  profile. It is refused outright when the settings profile is ``cloud``.

The cloud design swaps the HS256 key for the Cognito user pool's JWKS (RS256);
the claim checks and the identity mapping stay the same.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from .domain.errors import MediaNimbusError, Unauthenticated

READ = "media.read"
WRITE = "media.write"
ALL_SCOPES = frozenset({READ, WRITE})
CLOCK_SKEW_S = 30


class Forbidden(MediaNimbusError):
    status = 403
    code = "forbidden"


@dataclass(frozen=True)
class Principal:
    owner_id: str
    scopes: frozenset[str]
    kind: str  # "dev" or "jwt"
    subject: str

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise Forbidden(f"token lacks the {scope} scope", code="missing_scope")


class Denied(Unauthenticated):
    """Authentication failure with a reason that is safe to audit (never the token)."""

    def __init__(self, reason: str):
        super().__init__("invalid or expired access token", code="unauthenticated")
        self.reason = reason


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def load_key(path: Path) -> bytes:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))
    return path.read_bytes()


def encode_jwt(claims: dict, key: bytes) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    signing = f"{_b64(json.dumps(header, separators=(',', ':')).encode())}.{_b64(json.dumps(claims, separators=(',', ':')).encode())}"
    sig = hmac.new(key, signing.encode(), hashlib.sha256).digest()
    return f"{signing}.{_b64(sig)}"


def issue_access_token(
    key: bytes, *, issuer: str, audience: str, subject: str, scopes: frozenset[str] | set[str] = ALL_SCOPES,
    ttl: int = 3600, now: float | None = None,
) -> str:
    now = int(now if now is not None else time.time())
    return encode_jwt(
        {
            "iss": issuer,
            "aud": audience,
            "sub": subject,
            "iat": now,
            "nbf": now,
            "exp": now + int(ttl),
            "scope": " ".join(sorted(scopes)),
            "token_use": "access",
            "jti": secrets.token_hex(8),
        },
        key,
    )


def looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2 and token.startswith("ey")


def verify_jwt(token: str, key: bytes, *, issuer: str, audience: str, now: float | None = None) -> dict:
    """Return verified claims or raise :class:`Denied` with an auditable reason."""
    now = now if now is not None else time.time()
    try:
        h64, c64, s64 = token.split(".")
        header = json.loads(_unb64(h64))
        claims = json.loads(_unb64(c64))
        sig = _unb64(s64)
    except Exception as e:
        raise Denied("malformed_token") from e
    if header.get("alg") != "HS256":  # never accept "none" or an algorithm switch
        raise Denied("unsupported_algorithm")
    good = hmac.new(key, f"{h64}.{c64}".encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(sig, good):
        raise Denied("bad_signature")
    if claims.get("iss") != issuer:
        raise Denied("wrong_issuer")
    aud = claims.get("aud")
    if audience not in (aud if isinstance(aud, list) else [aud]):
        raise Denied("wrong_audience")
    if claims.get("token_use") != "access":
        raise Denied("not_an_access_token")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise Denied("missing_subject")
    try:
        exp, nbf = float(claims["exp"]), float(claims.get("nbf", 0))
    except (KeyError, TypeError, ValueError) as e:
        raise Denied("missing_expiry") from e
    if exp + CLOCK_SKEW_S < now:
        raise Denied("expired")
    if nbf - CLOCK_SKEW_S > now:
        raise Denied("not_yet_valid")
    return claims


def scopes_of(claims: dict) -> frozenset[str]:
    return frozenset(s for s in str(claims.get("scope", "")).split() if s in ALL_SCOPES)
