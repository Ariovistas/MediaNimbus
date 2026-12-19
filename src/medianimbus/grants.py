"""Signed, expiring playback grants (local stand-in for CloudFront signed cookies).

A grant names one job, one published manifest hash and one owner. The server
re-checks that the job is still READY and the pointer still names that manifest
on every request, so deleting or reprocessing a job revokes old grants at once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from .domain.errors import NotFound


def load_secret(path: Path) -> bytes:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))
    return path.read_bytes()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue(secret: bytes, *, job_id: str, owner_id: str, manifest_hash: str, ttl: int) -> tuple[str, float]:
    exp = time.time() + ttl
    body = _b64(json.dumps({"j": job_id, "o": owner_id, "m": manifest_hash, "e": int(exp)}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}", exp


def verify(secret: bytes, token: str) -> dict:
    """Return the grant payload or raise NotFound (never reveal why)."""
    try:
        body, sig = token.split(".", 1)
        good = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            raise ValueError("bad signature")
        data = json.loads(_unb64(body))
        if data["e"] < time.time():
            raise ValueError("expired")
        return data
    except Exception as e:
        raise NotFound("playback grant is not valid") from e
