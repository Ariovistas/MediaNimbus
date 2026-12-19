"""Runtime settings. Everything lives under one data directory (default ./.medianimbus)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    home: Path
    lease_seconds: float = 30.0
    heartbeat_seconds: float = 5.0
    max_attempts: int = 2  # worker-crash retries per plan S04 retry policy
    max_concurrent: int = 2
    budget_cap: Decimal = Decimal("1.00")
    max_jobs: int = 10
    grant_ttl_seconds: int = 900
    upload_ttl_seconds: int = 3600
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    encode_timeout_s: float = 900.0
    probe_timeout_s: float = 30.0
    # MN-C001: "local" allows the loopback dev identity (opaque owner tokens);
    # "cloud" requires signed access tokens from the configured issuer.
    profile: str = "local"
    allow_dev_identity: bool = True
    jwt_issuer: str = "medianimbus-local"
    jwt_audience: str = "medianimbus-api"
    access_token_ttl_seconds: int = 3600
    # MN-C007: scratch reservation ceiling for one attempt (bytes).
    scratch_limit_bytes: int = 4 * 1024**3
    # MN-C008: objective quality checks (SSIM/PSNR, keyframe alignment, A/V start skew).
    quality_checks: bool = True
    min_ssim: float = 0.80
    warn_ssim: float = 0.92
    max_av_skew_ms: float = 100.0
    # MN-C015: which rate card the estimates use.
    rate_card: str = "local-illustrative"
    # MN-C017: retention policy (seconds).
    retain_outputs_s: float = 7 * 86400
    retain_staging_s: float = 86400
    retain_audit_s: float = 30 * 86400
    # Source blob backend: "fs" (default) or "s3" (any S3-compatible endpoint, e.g. MinIO).
    blob_backend: str = "fs"
    s3_bucket: str = "medianimbus-input"
    s3_endpoint: str | None = None
    s3_region: str = "us-east-1"
    # Admission rate limit: uploads per owner per minute (cost denial-of-service guard).
    uploads_per_minute: int = 30

    def check(self) -> None:
        """Refuse unsafe combinations (plan T01C: no dev identity in a cloud profile)."""
        if self.profile not in ("local", "cloud"):
            raise ValueError(f"profile must be local or cloud, not {self.profile!r}")
        if self.profile == "cloud" and self.allow_dev_identity:
            raise ValueError("the local dev identity cannot be enabled in the cloud profile")
        if self.blob_backend not in ("fs", "s3"):
            raise ValueError("blob_backend must be fs or s3")
        if not 0 < self.min_ssim <= self.warn_ssim <= 1:
            raise ValueError("expected 0 < min_ssim <= warn_ssim <= 1")

    @property
    def db_path(self) -> Path:
        return self.home / "state.db"

    @property
    def blobs(self) -> Path:
        return self.home / "blobs"

    @property
    def secret_path(self) -> Path:
        return self.home / "grant-secret.key"

    @property
    def issuer_key_path(self) -> Path:
        return self.home / "issuer-hs256.key"

    @property
    def scratch(self) -> Path:
        return self.home / "scratch"


def load_settings(home: str | os.PathLike | None = None, **overrides) -> Settings:
    root = Path(home or os.environ.get("MEDIANIMBUS_HOME") or ".medianimbus").resolve()
    env = {
        "lease_seconds": ("MEDIANIMBUS_LEASE_SECONDS", float),
        "heartbeat_seconds": ("MEDIANIMBUS_HEARTBEAT_SECONDS", float),
        "max_concurrent": ("MEDIANIMBUS_MAX_CONCURRENT", int),
        "budget_cap": ("MEDIANIMBUS_BUDGET_CAP", Decimal),
        "max_jobs": ("MEDIANIMBUS_MAX_JOBS", int),
        "ffmpeg": ("MEDIANIMBUS_FFMPEG", str),
        "ffprobe": ("MEDIANIMBUS_FFPROBE", str),
        "profile": ("MEDIANIMBUS_PROFILE", str),
        "allow_dev_identity": ("MEDIANIMBUS_ALLOW_DEV_IDENTITY", _bool),
        "jwt_issuer": ("MEDIANIMBUS_JWT_ISSUER", str),
        "jwt_audience": ("MEDIANIMBUS_JWT_AUDIENCE", str),
        "scratch_limit_bytes": ("MEDIANIMBUS_SCRATCH_LIMIT_BYTES", int),
        "quality_checks": ("MEDIANIMBUS_QUALITY_CHECKS", _bool),
        "rate_card": ("MEDIANIMBUS_RATE_CARD", str),
        "blob_backend": ("MEDIANIMBUS_BLOB_BACKEND", str),
        "s3_bucket": ("MEDIANIMBUS_S3_BUCKET", str),
        "s3_endpoint": ("MEDIANIMBUS_S3_ENDPOINT", str),
        "s3_region": ("MEDIANIMBUS_S3_REGION", str),
        "uploads_per_minute": ("MEDIANIMBUS_UPLOADS_PER_MINUTE", int),
    }
    values: dict = {}
    for field_name, (var, cast) in env.items():
        if os.environ.get(var):
            values[field_name] = cast(os.environ[var])
    if values.get("profile") == "cloud" and "allow_dev_identity" not in values:
        values["allow_dev_identity"] = False
    values.update(overrides)
    settings = Settings(home=root, **values)
    settings.check()
    return settings


def _bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")
