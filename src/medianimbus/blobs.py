"""Filesystem blob store (local stand-in for the private, versioned S3 buckets).

Keys are relative POSIX paths. Input objects are written once under a fresh
version id and made read-only, mirroring S3 object versions: nothing ever
overwrites a committed source.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .domain.errors import InvalidRequest, TooLarge


@dataclass(frozen=True)
class StoredObject:
    """An immutable source version: our version id, its bytes' identity and the provider's version."""

    version_id: str
    sha256: str
    size: int
    key: str
    provider_version: str | None
    backend: str


class SourceStore(Protocol):
    """Where committed source uploads live (filesystem, or any S3-compatible bucket)."""

    backend: str

    def put_source(self, prefix: str, chunks: Iterable[bytes], *, max_bytes: int) -> StoredObject: ...

    def materialize(self, key: str, provider_version: str | None, scratch: Path, sha256: str) -> Path: ...

    def delete_prefix(self, prefix: str) -> int: ...

    def list_prefix(self, prefix: str) -> list[dict]: ...


class BlobStore:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        if not key or key.startswith("/") or "\\" in key or any(p in ("", ".", "..") for p in key.split("/")):
            raise InvalidRequest(f"invalid blob key {key!r}")
        p = (self.root / key).resolve()
        if self.root not in p.parents:
            raise InvalidRequest("blob key escapes the store")
        return p

    def exists(self, key: str) -> bool:
        return self.path(key).exists()

    def put_version(
        self, prefix: str, chunks: Iterable[bytes], *, max_bytes: int, filename: str = "source"
    ) -> tuple[str, str, int, str]:
        """Write a new immutable version under ``prefix``. Returns (version_id, sha256, size, key)."""
        version_id = "v_" + secrets.token_hex(8)
        key = f"{prefix}/{version_id}/{filename}"
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=False)
        tmp = target.with_suffix(".part")
        h = hashlib.sha256()
        size = 0
        try:
            with open(tmp, "wb") as f:
                for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        raise TooLarge(f"upload is larger than the declared {max_bytes} bytes")
                    h.update(chunk)
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
            target.chmod(stat.S_IRUSR | stat.S_IRGRP)
        except BaseException:
            tmp.unlink(missing_ok=True)
            shutil.rmtree(target.parent, ignore_errors=True)
            raise
        return version_id, h.hexdigest(), size, key

    # -- SourceStore protocol (filesystem backend) ------------------------------------
    backend = "fs"

    def put_source(self, prefix: str, chunks: Iterable[bytes], *, max_bytes: int) -> StoredObject:
        version_id, digest, size, key = self.put_version(prefix, chunks, max_bytes=max_bytes)
        return StoredObject(version_id, digest, size, key, None, "fs")

    def materialize(self, key: str, provider_version: str | None, scratch: Path, sha256: str) -> Path:
        """Filesystem versions are already immutable files: read them in place."""
        return self.path(key)

    def list_prefix(self, prefix: str) -> list[dict]:
        try:
            p = self.path(prefix)
        except InvalidRequest:
            return []
        if not p.exists():
            return []
        files = [p] if p.is_file() else sorted(x for x in p.rglob("*") if x.is_file())
        return [{"key": x.relative_to(self.root).as_posix(), "bytes": x.stat().st_size} for x in files]

    def delete_prefix(self, prefix: str) -> int:
        """Remove everything under ``prefix``. Returns the number of files removed."""
        p = self.path(prefix)
        if not p.exists():
            return 0
        count = sum(1 for x in p.rglob("*") if x.is_file()) if p.is_dir() else 1
        for x in [p, *p.rglob("*")] if p.is_dir() else [p]:
            try:
                x.chmod(0o700 if x.is_dir() else 0o600)
            except OSError:
                pass
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
        return count


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
