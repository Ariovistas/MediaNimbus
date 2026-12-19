"""S3-compatible source store (MN-C002 cloud adapter).

Works against AWS S3, MinIO or any S3-compatible endpoint. The bucket must have
versioning enabled: every committed source is bound to ``(key, VersionId, SHA-256)``
and the worker reads that exact version, so overwriting the key afterwards can
never change what gets processed (plan T02C). The SHA-256 is computed locally
(S3 ETags are not SHA-256) and stored as object metadata for later checks.

Requires ``pip install "medianimbus[aws]"`` (boto3). Tests run it against moto,
the local profile can run it against MinIO (``docker compose --profile s3 up``).
"""

from __future__ import annotations

import hashlib
import os
import secrets
import tempfile
from collections.abc import Iterable
from pathlib import Path

from ..blobs import StoredObject, sha256_file
from ..domain.errors import InvalidRequest, TooLarge, UnsupportedMedia


class S3SourceStore:
    backend = "s3"

    def __init__(self, bucket: str, *, client=None, endpoint_url: str | None = None, region: str = "us-east-1",
                 require_versioning: bool = True):
        if client is None:
            import boto3  # optional dependency

            client = boto3.client("s3", endpoint_url=endpoint_url, region_name=region)
        self.s3 = client
        self.bucket = bucket
        if require_versioning:
            status = self.s3.get_bucket_versioning(Bucket=bucket).get("Status")
            if status != "Enabled":
                raise InvalidRequest(f"bucket {bucket} must have versioning enabled (status: {status or 'never enabled'})",
                                     code="bucket_not_versioned")

    @staticmethod
    def _check_key(key: str) -> None:
        if not key or key.startswith("/") or any(p in ("", ".", "..") for p in key.split("/")):
            raise InvalidRequest(f"invalid object key {key!r}")

    def put_source(self, prefix: str, chunks: Iterable[bytes], *, max_bytes: int) -> StoredObject:
        version_id = "v_" + secrets.token_hex(8)
        key = f"{prefix}/{version_id}/source"  # server-generated key, never the original filename
        self._check_key(key)
        h = hashlib.sha256()
        size = 0
        with tempfile.NamedTemporaryFile(prefix="mn-up-", delete=False) as tmp:
            try:
                for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        raise TooLarge(f"upload is larger than the declared {max_bytes} bytes")
                    h.update(chunk)
                    tmp.write(chunk)
                tmp.flush()
                tmp.close()
                digest = h.hexdigest()
                with open(tmp.name, "rb") as f:
                    resp = self.s3.put_object(Bucket=self.bucket, Key=key, Body=f, ContentLength=size,
                                              ContentType="application/octet-stream",
                                              Metadata={"sha256": digest, "version-id": version_id})
            finally:
                os.unlink(tmp.name)
        provider_version = resp.get("VersionId")
        if not provider_version or provider_version == "null":
            raise InvalidRequest("the bucket returned no VersionId; enable versioning", code="bucket_not_versioned")
        return StoredObject(version_id, digest, size, key, provider_version, "s3")

    def materialize(self, key: str, provider_version: str | None, scratch: Path, sha256: str) -> Path:
        """Download the exact committed version into scratch and verify its bytes."""
        self._check_key(key)
        if not provider_version:
            raise UnsupportedMedia("committed source has no provider version", code="source_changed")
        scratch.mkdir(parents=True, exist_ok=True)
        out = scratch / f"source-{hashlib.sha256(f'{key}{provider_version}'.encode()).hexdigest()[:16]}"
        if not out.exists() or sha256_file(out) != sha256:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key, VersionId=provider_version)
            part = out.with_suffix(".part")
            with open(part, "wb") as f:
                f.writelines(iter(lambda: obj["Body"].read(1 << 20), b""))
            os.replace(part, out)
        if sha256_file(out) != sha256:
            out.unlink(missing_ok=True)
            raise UnsupportedMedia("downloaded bytes do not match the committed sha256", code="source_changed")
        return out

    def list_prefix(self, prefix: str) -> list[dict]:
        out = []
        for page in self.s3.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=prefix + "/"):
            for v in page.get("Versions", []):
                out.append({"key": v["Key"], "version": v["VersionId"], "bytes": v["Size"]})
            for m in page.get("DeleteMarkers", []):
                out.append({"key": m["Key"], "version": m["VersionId"], "bytes": 0, "delete_marker": True})
        return out

    def delete_prefix(self, prefix: str) -> int:
        """Delete every version and delete marker under the prefix (not just the latest)."""
        self._check_key(prefix)
        items = self.list_prefix(prefix)
        for i in range(0, len(items), 1000):
            batch = [{"Key": x["key"], "VersionId": x["version"]} for x in items[i:i + 1000]]
            self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True})
        return sum(1 for x in items if not x.get("delete_marker"))

    def exists(self, prefix: str) -> bool:
        return bool(self.list_prefix(prefix))
