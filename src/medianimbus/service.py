"""Application service: the one place where API, CLI and worker meet the store.

Plan contract (S04 / CONTRACTS) mapped to methods here; the FastAPI layer only
handles HTTP and auth headers.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path

from . import auth, grants, intake, speech
from . import captions as cap
from .blobs import BlobStore
from .config import Settings
from .dispatch import Dispatcher, executions_for, outbox_stats
from .dispatch import reconcile as reconcile_outbox
from .domain import cost
from .domain.errors import (
    Conflict,
    InvalidRequest,
    NotFound,
    PreconditionFailed,
    QuotaExceeded,
    TooLarge,
)
from .domain.recipe import MAX_BYTES, PROFILES
from .domain.states import (
    CANCELLABLE,
    DELETABLE,
    PROCESSING,
    READY_STATES,
    RETRYABLE,
    JobState,
)
from .media import Tools, probe
from .store import Store, new_id
from .summary import summarize
from .telemetry import JsonLog, Metrics, current_trace, new_trace_id

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
NAME_RE = re.compile(r"^[\w .()\-]{1,120}\.(mp4|mov|m4v)$", re.IGNORECASE)


REVIEW_STATES = ("machine_generated", "owner_edited", "reviewed")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _make_sources(settings: Settings, blobs: BlobStore):
    if settings.blob_backend == "s3":
        from .adapters.s3 import S3SourceStore

        return S3SourceStore(settings.s3_bucket, endpoint_url=settings.s3_endpoint, region=settings.s3_region)
    return blobs


class MediaNimbus:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.home.mkdir(parents=True, exist_ok=True)
        self.store = Store(settings.db_path)
        self.blobs = BlobStore(settings.blobs)
        self.sources = _make_sources(settings, self.blobs)
        self.secret = grants.load_secret(settings.secret_path)
        self.issuer_key = auth.load_key(settings.issuer_key_path)
        self.tools = Tools(settings.ffmpeg, settings.ffprobe, settings.probe_timeout_s, settings.encode_timeout_s)
        self.card = cost.load_rate_card(settings.rate_card)
        self.rate_card_problem: str | None = None
        try:
            cost.check_rate_card(self.card, region=self.card.get("region"))
        except Conflict as e:
            if settings.profile == "cloud":
                raise
            self.rate_card_problem = str(e)  # local profile: show it, keep working
        self.store.ensure_budget(settings.budget_cap, settings.max_jobs, cost.rate_card_hash(self.card))
        self.dispatcher = Dispatcher(self.store)
        self.metrics = Metrics()
        self.log = JsonLog(enabled=False)

    # -- audit and ledger (MN-C016, MN-C015) ---------------------------------------------
    def audit(self, actor: str, action: str, target: str, result: str, reason: str | None = None, c=None) -> None:
        row = (time.time(), current_trace() or None, actor, action, target, result, reason)
        sql = "INSERT INTO audit(at, trace_id, actor, action, target, result, reason) VALUES(?,?,?,?,?,?,?)"
        if c is not None:
            c.execute(sql, row)
        else:
            with self.store.tx() as c2:
                c2.execute(sql, row)

    def _ledger(self, c, job_id: str | None, kind: str, amount: Decimal, note: str = "") -> None:
        c.execute(
            "INSERT INTO ledger(env, job_id, kind, amount, rate_card_hash, at, note) VALUES(?,?,?,?,?,?,?)",
            ("local", job_id, kind, str(amount), cost.rate_card_hash(self.card), time.time(), note),
        )

    def ledger(self, owner_id: str, job_id: str) -> list[dict]:
        self.store.get_job(job_id, owner_id)
        return [
            {"kind": r["kind"], "amount": r["amount"], "at": r["at"], "note": r["note"], "rate_card_hash": r["rate_card_hash"]}
            for r in self.store.query("SELECT * FROM ledger WHERE job_id=? ORDER BY id", (job_id,))
        ]

    def audit_log(self, owner_id: str, limit: int = 100) -> list[dict]:
        rows = self.store.query(
            "SELECT * FROM audit WHERE actor=? OR target IN (SELECT id FROM jobs WHERE owner_id=?) "
            "OR target IN (SELECT job_id FROM tombstones WHERE owner_id=?) ORDER BY id DESC LIMIT ?",
            (f"owner:{owner_id}", owner_id, owner_id, max(1, min(int(limit), 500))),
        )
        return [{k: r[k] for k in ("at", "trace_id", "actor", "action", "target", "result", "reason")} for r in rows]

    # -- identity (MN-C001, loopback local identity) ----------------------------------
    def create_owner(self, name: str, token: str | None = None) -> tuple[str, str]:
        token = token or "mn_" + secrets.token_urlsafe(24)
        owner_id = "own_" + hashlib.sha256(name.encode()).hexdigest()[:12]
        existing = self.store.one("SELECT * FROM owners WHERE id=?", (owner_id,))
        if existing is not None:
            raise Conflict(f"owner {name!r} already exists")
        self.store.add_owner(owner_id, name, token_hash(token))
        return owner_id, token

    def rotate_token(self, owner_id: str) -> str:
        """Issue a new token for an owner; the old one stops working at once."""
        token = "mn_" + secrets.token_urlsafe(24)
        with self.store.tx() as c:
            c.execute("UPDATE owners SET token_hash=? WHERE id=?", (token_hash(token), owner_id))
        return token

    def authenticate(self, token: str | None) -> str:
        return self.principal(token).owner_id

    def principal(self, token: str | None, scope: str | None = None) -> auth.Principal:
        """Resolve a bearer token to an owner. Every refusal is audited with a reason, never the token."""
        try:
            p = self._principal(token)
        except auth.Denied as e:
            self.metrics.inc("auth_denied_total", reason=e.reason)
            self.audit("anonymous", "authenticate", "-", "denied", e.reason)
            raise
        if scope:
            try:
                p.require(scope)
            except auth.Forbidden:
                self.metrics.inc("auth_denied_total", reason="missing_scope")
                self.audit(f"owner:{p.owner_id}", "authorize", scope, "denied", "missing_scope")
                raise
        return p

    def _principal(self, token: str | None) -> auth.Principal:
        if not token:
            raise auth.Denied("missing_token")
        if auth.looks_like_jwt(token):
            claims = auth.verify_jwt(token, self.issuer_key, issuer=self.settings.jwt_issuer,
                                     audience=self.settings.jwt_audience)
            owner_id = self._owner_for_identity(claims["iss"], claims["sub"])
            return auth.Principal(owner_id, auth.scopes_of(claims), "jwt", claims["sub"])
        if not self.settings.allow_dev_identity:
            raise auth.Denied("dev_identity_disabled")
        row = self.store.owner_by_token_hash(token_hash(token))
        if row is None:
            raise auth.Denied("unknown_token")
        if row["disabled"]:
            raise auth.Denied("owner_disabled")
        return auth.Principal(row["id"], auth.ALL_SCOPES, "dev", row["name"])

    def _owner_for_identity(self, issuer: str, subject: str) -> str:
        """Map a verified (issuer, subject) to an internal owner, creating it on first sign-in."""
        with self.store.tx() as c:
            row = c.execute("SELECT owner_id FROM identities WHERE issuer=? AND subject=?", (issuer, subject)).fetchone()
            if row is None:
                owner_id = "own_" + hashlib.sha256(f"{issuer}|{subject}".encode()).hexdigest()[:12]
                if c.execute("SELECT 1 FROM owners WHERE id=?", (owner_id,)).fetchone() is None:
                    c.execute("INSERT INTO owners(id, name, token_hash, created_at) VALUES(?,?,?,?)",
                              (owner_id, subject[:80], "jwt-only:" + secrets.token_hex(16), time.time()))
                c.execute("INSERT INTO identities(issuer, subject, owner_id, created_at) VALUES(?,?,?,?)",
                          (issuer, subject, owner_id, time.time()))
                self.audit(f"owner:{owner_id}", "identity.link", owner_id, "ok", "first sign-in", c=c)
            else:
                owner_id = row["owner_id"]
            o = c.execute("SELECT disabled FROM owners WHERE id=?", (owner_id,)).fetchone()
        if o is None or o["disabled"]:
            raise auth.Denied("owner_disabled")
        return owner_id

    def issue_token(self, owner_id: str, *, scopes: set[str] | frozenset[str] = auth.ALL_SCOPES,
                    ttl: int | None = None) -> str:
        """Local issuer standing in for Cognito: a short-lived HS256 access token bound to the owner."""
        bad = set(scopes) - auth.ALL_SCOPES
        if bad:
            raise InvalidRequest(f"unknown scope(s): {sorted(bad)}")
        row = self.store.one("SELECT name FROM owners WHERE id=?", (owner_id,))
        if row is None:
            raise NotFound("owner not found")
        subject = f"local:{owner_id}"
        with self.store.tx() as c:
            c.execute("INSERT OR IGNORE INTO identities(issuer, subject, owner_id, created_at) VALUES(?,?,?,?)",
                      (self.settings.jwt_issuer, subject, owner_id, time.time()))
        return auth.issue_access_token(self.issuer_key, issuer=self.settings.jwt_issuer,
                                       audience=self.settings.jwt_audience, subject=subject, scopes=frozenset(scopes),
                                       ttl=ttl or self.settings.access_token_ttl_seconds)

    def set_owner_disabled(self, owner_id: str, disabled: bool) -> None:
        with self.store.tx() as c:
            c.execute("UPDATE owners SET disabled=? WHERE id=?", (1 if disabled else 0, owner_id))
            self.audit("admin", "owner.disable" if disabled else "owner.enable", owner_id, "ok", c=c)

    # -- uploads (MN-C002) ------------------------------------------------------------
    def create_upload(
        self, owner_id: str, *, filename: str, size: int, sha256: str, profile: str = "standard",
        options: dict | None = None, idempotency_key: str | None = None,
    ) -> dict:
        filename = Path(filename).name
        if not NAME_RE.match(filename):
            raise InvalidRequest("filename must be a plain .mp4, .mov or .m4v name")
        if not isinstance(size, int) or size <= 0:
            raise InvalidRequest("size must be a positive integer")
        if size > MAX_BYTES:
            raise TooLarge(f"{size} bytes exceeds the {MAX_BYTES}-byte limit")
        sha256 = sha256.lower()
        if not SHA_RE.match(sha256):
            raise InvalidRequest("sha256 must be 64 hex characters")
        if profile not in PROFILES:
            raise InvalidRequest(f"profile must be one of {sorted(PROFILES)}")
        options = options or {}
        script = options.get("script")
        if script is not None and (not isinstance(script, str) or len(script) > speech.MAX_SCRIPT_CHARS):
            raise InvalidRequest(f"script must be text up to {speech.MAX_SCRIPT_CHARS} characters")
        rights = bool(options.get("rights_acknowledged", False))
        if self.settings.profile == "cloud" and not rights:
            raise InvalidRequest("confirm you have the rights to process this video", code="rights_not_acknowledged")
        opts = {"speech": bool(options.get("speech", True)), "rights_acknowledged": rights}
        if script:
            opts["script"] = script.strip()
        digest = hashlib.sha256(json.dumps([filename, size, sha256, profile, opts]).encode()).hexdigest()
        now = time.time()
        with self.store.tx() as c:
            recent = c.execute("SELECT COUNT(*) FROM uploads WHERE owner_id=? AND created_at>?", (owner_id, now - 60)).fetchone()[0]
            if idempotency_key:
                prev = c.execute(
                    "SELECT * FROM uploads WHERE owner_id=? AND idempotency_key=?", (owner_id, idempotency_key)
                ).fetchone()
                if prev is not None:
                    if prev["request_digest"] != digest:
                        raise Conflict("idempotency key was used with a different request", code="idempotency_mismatch")
                    return self._upload_view(prev)
            if recent >= self.settings.uploads_per_minute:
                self.metrics.inc("admission_refused_total", reason="rate_limited")
                raise QuotaExceeded(f"more than {self.settings.uploads_per_minute} uploads in a minute; try again shortly",
                                    code="rate_limited")
            uid = new_id("up")
            c.execute(
                "INSERT INTO uploads(id, owner_id, filename, expected_size, expected_sha256, profile, options_json, state, "
                "idempotency_key, request_digest, expires_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, owner_id, filename, size, sha256, profile, json.dumps(opts), "PENDING", idempotency_key, digest,
                 now + self.settings.upload_ttl_seconds, now),
            )
            row = c.execute("SELECT * FROM uploads WHERE id=?", (uid,)).fetchone()
        return self._upload_view(row)

    def _upload_view(self, row) -> dict:
        return {
            "upload_id": row["id"],
            "state": row["state"],
            "upload_url": f"/v1/uploads/{row['id']}/content",
            "method": "PUT",
            "expires_at": row["expires_at"],
            "expected_size": row["expected_size"],
            "expected_sha256": row["expected_sha256"],
        }

    def _get_upload(self, owner_id: str, upload_id: str):
        row = self.store.one("SELECT * FROM uploads WHERE id=?", (upload_id,))
        if row is None or row["owner_id"] != owner_id:
            raise NotFound("upload not found")
        return row

    def put_content(self, owner_id: str, upload_id: str, chunks: Iterable[bytes]) -> dict:
        """Local stand-in for a presigned S3 PUT: stores a new immutable version and checks it."""
        up = self._get_upload(owner_id, upload_id)
        if up["state"] != "PENDING":
            raise Conflict("upload is already committed", code="upload_committed")
        if up["expires_at"] < time.time():
            raise Conflict("upload session expired", code="upload_expired")
        prefix = f"input/{owner_id}/{upload_id}"
        obj = self.sources.put_source(prefix, chunks, max_bytes=up["expected_size"])
        if obj.size != up["expected_size"] or obj.sha256 != up["expected_sha256"]:
            self.sources.delete_prefix(f"{prefix}/{obj.version_id}")
            self.metrics.inc("upload_rejected_total", reason="checksum_mismatch")
            raise InvalidRequest(
                f"content does not match the declared size/sha256 (got {obj.size} bytes, sha256 {obj.sha256[:12]}…)",
                code="checksum_mismatch",
            )
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO upload_versions(upload_id, version_id, sha256, size, blob_key, created_at, provider_version, "
                "backend) VALUES(?,?,?,?,?,?,?,?)",
                (upload_id, obj.version_id, obj.sha256, obj.size, obj.key, time.time(), obj.provider_version, obj.backend),
            )
        return {"upload_id": upload_id, "version_id": obj.version_id, "sha256": obj.sha256, "size": obj.size}

    def source_path(self, key: str, provider_version: str | None, sha256: str) -> Path:
        """A local path holding the exact committed bytes (in place for fs, downloaded for S3)."""
        return self.sources.materialize(key, provider_version, self.settings.scratch, sha256)

    def commit(self, owner_id: str, upload_id: str, version_id: str) -> dict:
        """Create the job and its outbox intent atomically. Repeating the same commit returns the same job."""
        up = self._get_upload(owner_id, upload_id)
        ver = self.store.one(
            "SELECT * FROM upload_versions WHERE upload_id=? AND version_id=?", (upload_id, version_id)
        )
        if ver is None:
            raise NotFound("upload version not found")
        existing = self.store.one("SELECT id FROM jobs WHERE upload_id=? AND source_version=?", (upload_id, version_id))
        if existing is not None:
            return self.job_view(owner_id, existing["id"]) | {"duplicate": True}
        if up["state"] != "PENDING":
            raise Conflict("upload was committed with a different version", code="upload_committed")
        # Estimate before admission. Locally we can read the duration; the cloud API would use a
        # client-declared duration and correct the reservation after the probe step.
        try:
            src = self.source_path(ver["blob_key"], ver["provider_version"], ver["sha256"])
            duration = probe(src, self.tools)["duration_s"]
        except Exception:
            duration = 60.0  # unreadable now; the worker will reject it properly at PROBING
        renditions = list(PROFILES[up["profile"]])
        est = cost.estimate_job(duration, renditions, speech=False, card=self.card)
        now = time.time()
        refused: str | None = None
        with self.store.tx() as c:
            again = c.execute("SELECT id FROM jobs WHERE upload_id=? AND source_version=?", (upload_id, version_id)).fetchone()
            if again is not None:
                job_id = again["id"]
                refused = "duplicate"
            else:
                b = c.execute("SELECT * FROM budget WHERE env='local'").fetchone()
                if b["disabled"]:
                    raise QuotaExceeded("new work is paused for this environment (kill switch)", code="admission_disabled")
                ok, why = cost.admit(Decimal(b["cap"]), Decimal(b["reserved"]), b["admitted_jobs"], b["max_jobs"], est.total)
                if not ok:
                    refused = why
            if refused is None:
                c.execute(
                    "UPDATE budget SET reserved=?, admitted_jobs=admitted_jobs+1 WHERE env='local'",
                    (str(Decimal(b["reserved"]) + est.total),),
                )
                job_id = new_id("job")
                trace = current_trace() or new_trace_id()
                c.execute(
                    "INSERT INTO jobs(id, owner_id, upload_id, source_version, source_sha256, source_key, source_size, "
                    "filename, profile, options_json, state, revision, attempt, max_attempts, estimate_json, reserved, "
                    "created_at, updated_at, trace_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job_id, owner_id, upload_id, version_id, ver["sha256"], ver["blob_key"], ver["size"], up["filename"],
                     up["profile"], up["options_json"], JobState.QUEUED.value, 2, 1, self.settings.max_attempts,
                     json.dumps(est.to_dict() | {"duration_s": duration, "renditions": renditions}), str(est.total), now, now,
                     trace),
                )
                self._ledger(c, job_id, "reserve", est.total, f"admission, attempt 1, {self.card['name']}")
                self.audit(f"owner:{owner_id}", "job.commit", job_id, "ok", c=c)
                self.store.append_event(c, job_id, 1, "api", None, "COMMITTED",
                                        {"source_sha256": ver["sha256"], "version_id": version_id})
                self.store.append_event(c, job_id, 2, "api", "COMMITTED", "QUEUED", {"estimate_usd": str(est.total)})
                self.store.enqueue(c, job_id, 1)
                c.execute("UPDATE uploads SET state='COMMITTED' WHERE id=?", (upload_id,))
        if refused not in (None, "duplicate"):
            # Recorded after the transaction ends, so the refusal itself is never rolled back.
            self.metrics.inc("admission_refused_total", reason="budget")
            self.audit(f"owner:{owner_id}", "job.admit", upload_id, "refused", refused)
            raise QuotaExceeded(refused, code="budget_refused")
        return self.job_view(owner_id, job_id)

    def submit_file(self, owner_id: str, path: Path, *, profile: str = "standard", speech: bool = True,
                    script: str | None = None) -> dict:
        """Convenience for the CLI and demo: the same three API steps, in-process."""
        data_sha = hashlib.sha256()
        size = 0
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                data_sha.update(chunk)
                size += len(chunk)
        up = self.create_upload(owner_id, filename=path.name, size=size, sha256=data_sha.hexdigest(),
                                profile=profile, options={"speech": speech, "script": script, "rights_acknowledged": True})

        def chunks():
            with open(path, "rb") as f:
                yield from iter(lambda: f.read(1 << 20), b"")

        ver = self.put_content(owner_id, up["upload_id"], chunks())
        return self.commit(owner_id, up["upload_id"], ver["version_id"])

    # -- reading ----------------------------------------------------------------------
    def job_view(self, owner_id: str, job_id: str) -> dict:
        j = self.store.get_job(job_id, owner_id)
        pub = self.store.one("SELECT * FROM published WHERE job_id=?", (job_id,))
        recipe = json.loads(j["recipe_json"]) if j["recipe_json"] else None
        probe_d = json.loads(j["probe_json"]) if j["probe_json"] else None
        opts = json.loads(j["options_json"] or "{}")
        capt = self.store.one("SELECT revision, source, review_status FROM captions WHERE job_id=?", (job_id,))
        return {
            "job_id": j["id"],
            "filename": j["filename"],
            "state": j["state"],
            "revision": j["revision"],
            "attempt": j["attempt"],
            "profile": j["profile"],
            "source": {"sha256": j["source_sha256"], "version_id": j["source_version"], "size": j["source_size"]},
            "probe": probe_d,
            "renditions": [f"{r['name']} {r['width']}x{r['height']}" for r in recipe["renditions"]] if recipe else None,
            "recipe_hash": j["recipe_hash"],
            "notes": recipe["notes"] if recipe else [],
            "warnings": json.loads(j["warnings_json"]),
            "error": {"code": j["error_code"], "detail": j["error_detail"]} if j["error_code"] else None,
            "published": {"manifest_hash": pub["manifest_hash"], "attempt": pub["attempt"], "at": pub["published_at"]} if pub else None,
            "attempts": self.store.attempts(job_id),
            "options": {"speech": opts.get("speech", True), "script": bool(opts.get("script")),
                        "rights_acknowledged": opts.get("rights_acknowledged", False)},
            "captions": {"revision": capt["revision"], "source": capt["source"], "review_status": capt["review_status"]}
            if capt else None,
            "trace_id": j["trace_id"],
            "created_at": j["created_at"],
            "updated_at": j["updated_at"],
        }

    def list_jobs(self, owner_id: str, *, status: str | None = None, limit: int = 50, cursor: str | None = None) -> dict:
        limit = max(1, min(int(limit), 100))
        args: list = [owner_id]
        sql = "SELECT id, created_at FROM jobs WHERE owner_id=? AND state!='DELETED'"
        if status:
            sql += " AND state=?"
            args.append(status)
        if cursor:
            try:
                ts, cid = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            except Exception as e:
                raise InvalidRequest("bad cursor") from e
            sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            args += [ts, ts, cid]
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        args.append(limit + 1)
        rows = self.store.query(sql, tuple(args))
        nxt = None
        if len(rows) > limit:
            last = rows[limit - 1]
            nxt = base64.urlsafe_b64encode(json.dumps([last["created_at"], last["id"]]).encode()).decode()
            rows = rows[:limit]
        return {"jobs": [self.job_view(owner_id, r["id"]) for r in rows], "next_cursor": nxt}

    def events(self, owner_id: str, job_id: str) -> list[dict]:
        self.store.get_job(job_id, owner_id)
        return self.store.events(job_id)

    def cost_view(self, owner_id: str, job_id: str) -> dict:
        j = self.store.get_job(job_id, owner_id)
        b = self.store.budget()
        return {
            "currency": self.card["currency"],
            "rate_card": self.rate_card_view(),
            "estimated": json.loads(j["estimate_json"]) if j["estimate_json"] else None,
            "reserved": j["reserved"],
            "measured": j["measured"],
            "actual": None,
            "actual_note": "billing data is not connected in the local profile; 'measured' is wall time x the rate card",
            "ledger": self.ledger(owner_id, job_id),
            "budget": {k: str(v) for k, v in b.items()},
        }

    def rate_card_view(self) -> dict:
        return {"name": self.card["name"], "region": self.card.get("region"), "as_of": self.card["as_of"],
                "valid_until": self.card.get("valid_until"), "hash": cost.rate_card_hash(self.card),
                "note": self.card["note"], "problem": self.rate_card_problem}

    def settings_view(self) -> dict:
        s = self.settings
        return {
            "profile": s.profile,
            "identity": {"dev_identity": s.allow_dev_identity, "issuer": s.jwt_issuer, "audience": s.jwt_audience},
            "rate_card": self.rate_card_view(),
            "rate_cards_available": cost.available_rate_cards(),
            "budget": {k: str(v) for k, v in self.store.budget().items()},
            "admission_enabled": not self.store.one("SELECT disabled FROM budget WHERE env='local'")["disabled"],
            "limits": {"max_bytes": MAX_BYTES, "uploads_per_minute": s.uploads_per_minute,
                       "max_concurrent": s.max_concurrent, "max_attempts": s.max_attempts,
                       "scratch_limit_bytes": s.scratch_limit_bytes},
            "quality": {"enabled": s.quality_checks, "min_ssim": s.min_ssim, "warn_ssim": s.warn_ssim,
                        "max_av_skew_ms": s.max_av_skew_ms},
            "retention_seconds": {"outputs": s.retain_outputs_s, "staging": s.retain_staging_s, "audit": s.retain_audit_s},
            "speech": {"whisper_installed": speech.whisper_available(), "script_alignment": True},
            "storage": {"source_backend": s.blob_backend, "bucket": s.s3_bucket if s.blob_backend == "s3" else None},
        }

    def set_admission(self, enabled: bool, actor: str = "admin") -> dict:
        """Kill switch (MN-C015): stop admitting new work without touching running jobs."""
        with self.store.tx() as c:
            c.execute("UPDATE budget SET disabled=? WHERE env='local'", (0 if enabled else 1,))
            self.audit(actor, "admission.enable" if enabled else "admission.disable", "local", "ok", c=c)
        return {"admission_enabled": enabled}

    # -- controls (MN-C014) -----------------------------------------------------------
    def cancel(self, owner_id: str, job_id: str, expected_revision: int | None = None) -> dict:
        j = self.store.get_job(job_id, owner_id)
        if j["state"] == JobState.CANCEL_REQUESTED.value:
            return self.job_view(owner_id, job_id)
        if JobState(j["state"]) not in CANCELLABLE:
            raise Conflict(f"a {j['state']} job cannot be cancelled", code="not_cancellable")
        with self.store.tx() as c:
            self.store.transition(c, job_id, JobState.CANCEL_REQUESTED, actor=f"owner:{owner_id}",
                                  expected_revision=expected_revision)
            running = c.execute(
                "SELECT 1 FROM attempts WHERE job_id=? AND n=? AND state='RUNNING'", (job_id, j["attempt"])
            ).fetchone()
            if running is None:
                # Nothing is executing: the stop is already known, so finish the cancel now.
                self.store.transition(c, job_id, JobState.CANCELED, actor="api", detail={"reason": "cancelled before start"})
                c.execute("UPDATE outbox SET status='SKIPPED' WHERE job_id=? AND status IN ('PENDING','DISPATCHED')",
                          (job_id,))
                c.execute("UPDATE executions SET status='ABORTED', closed_at=? WHERE job_id=? AND status IN "
                          "('STARTED','RUNNING')", (time.time(), job_id))
                self.settle(c, job_id, Decimal(0))
            self.audit(f"owner:{owner_id}", "job.cancel", job_id, "ok", c=c)
        return self.job_view(owner_id, job_id)

    def retry(self, owner_id: str, job_id: str, expected_revision: int | None = None) -> dict:
        j = self.store.get_job(job_id, owner_id)
        if JobState(j["state"]) not in RETRYABLE:
            raise Conflict(f"a {j['state']} job cannot be retried", code="not_retryable")
        est = json.loads(j["estimate_json"] or "{}")
        amount = Decimal(est.get("total", "0"))
        with self.store.tx() as c:
            b = c.execute("SELECT * FROM budget WHERE env='local'").fetchone()
            if Decimal(b["reserved"]) + amount > Decimal(b["cap"]):
                raise QuotaExceeded("budget cap would be exceeded by a retry", code="budget_refused")
            if b["disabled"]:
                raise QuotaExceeded("new work is paused for this environment (kill switch)", code="admission_disabled")
            c.execute("UPDATE budget SET reserved=? WHERE env='local'", (str(Decimal(b["reserved"]) + amount),))
            n = j["attempt"] + 1
            self._ledger(c, job_id, "reserve", amount, f"owner retry, attempt {n}")
            self.audit(f"owner:{owner_id}", "job.retry", job_id, "ok", c=c)
            self.store.transition(c, job_id, JobState.QUEUED, actor=f"owner:{owner_id}", expected_revision=expected_revision,
                                  detail={"attempt": n, "reason": "owner retry"}, attempt=n, max_attempts=n + 1,
                                  error_code=None, error_detail=None, reserved=str(amount), warnings_json="[]")
            self.store.enqueue(c, job_id, n)
        return self.job_view(owner_id, job_id)

    def settle(self, c, job_id: str, measured: Decimal) -> None:
        """Release a job's reservation and record what it actually used (inside a transaction)."""
        j = c.execute("SELECT reserved, measured FROM jobs WHERE id=?", (job_id,)).fetchone()
        b = c.execute("SELECT * FROM budget WHERE env='local'").fetchone()
        reserved = Decimal(j["reserved"])
        c.execute(
            "UPDATE budget SET reserved=?, measured=? WHERE env='local'",
            (str(max(Decimal(0), Decimal(b["reserved"]) - reserved)), str(Decimal(b["measured"]) + measured)),
        )
        c.execute("UPDATE jobs SET reserved='0', measured=? WHERE id=?", (str(Decimal(j["measured"]) + measured), job_id))
        if reserved:
            self._ledger(c, job_id, "release", -reserved, "reservation released")
        self._ledger(c, job_id, "measure", measured, "wall time x rate card")

    # -- deletion (MN-C017) -----------------------------------------------------------
    def _prefixes(self, owner_id: str, j) -> list[str]:
        return [f"input/{owner_id}/{j['upload_id']}", f"published/{job_id_of(j)}", f"staging/{job_id_of(j)}"]

    def delete_inventory(self, owner_id: str, job_id: str) -> dict:
        """What a delete would remove and what it keeps, before anything is touched."""
        j = self.store.get_job(job_id, owner_id)
        objects = []
        for p in self._prefixes(owner_id, j):
            store = self.sources if p.startswith("input/") else self.blobs
            items = store.list_prefix(p)
            objects.append({"prefix": p, "objects": len(items), "bytes": sum(x.get("bytes", 0) for x in items),
                            "store": getattr(store, "backend", "fs")})
        counts = {t: self.store.one(f"SELECT COUNT(*) AS n FROM {t} WHERE job_id=?", (job_id,))["n"]
                  for t in ("captions", "caption_revisions", "artifacts", "events", "attempts", "ledger")}
        state = JobState(j["state"])
        blocked = None
        if state in PROCESSING or state in (JobState.QUEUED, JobState.CANCEL_REQUESTED):
            blocked = "cancel the job before deleting it"
        return {
            "job_id": job_id,
            "state": j["state"],
            "can_delete_now": blocked is None and (state in DELETABLE or state == JobState.DELETE_PENDING),
            "blocked_reason": blocked,
            "removes": {"objects": objects, "published_pointer": True, "playback_grants": "stop working at once",
                        "captions": counts["captions"] + counts["caption_revisions"], "artifacts": counts["artifacts"]},
            "keeps": {"tombstone": "job id, owner, time and deletion receipt",
                      "events": counts["events"], "attempts": counts["attempts"],
                      "ledger_entries": counts["ledger"],
                      "audit": f"kept until audit retention ({int(self.settings.retain_audit_s // 86400)} days)",
                      "why": "state history and cost records hold no media or caption text"},
        }

    def delete(self, owner_id: str, job_id: str, actor: str | None = None) -> dict:
        tomb = self.store.one("SELECT * FROM tombstones WHERE job_id=?", (job_id,))
        if tomb is not None:
            if tomb["owner_id"] != owner_id:
                raise NotFound("job not found")
            return {"job_id": job_id, "state": "DELETED", "receipt": json.loads(tomb["receipts_json"])}
        j = self.store.get_job(job_id, owner_id)
        state = JobState(j["state"])
        if state in PROCESSING or state in (JobState.QUEUED, JobState.CANCEL_REQUESTED):
            raise Conflict("cancel the job before deleting it", code="job_active")
        if state != JobState.DELETE_PENDING:
            if state not in DELETABLE:
                raise Conflict(f"a {state.value} job cannot be deleted")
            with self.store.tx() as c:
                # Fence access first: the pointer goes in the same transaction as the state change.
                c.execute("DELETE FROM published WHERE job_id=?", (job_id,))
                self.store.transition(c, job_id, JobState.DELETE_PENDING, actor=f"owner:{owner_id}")
        prefixes = self._prefixes(owner_id, j)

        def store_for(p: str):
            return self.sources if p.startswith("input/") else self.blobs

        receipts = {p: {"files_removed": store_for(p).delete_prefix(p)} for p in prefixes}
        leftovers = [p for p in prefixes if store_for(p).list_prefix(p)]
        if leftovers:
            raise Conflict(f"cleanup incomplete: {leftovers}", code="cleanup_incomplete")
        receipt = {"deleted_at": time.time(), "prefixes": receipts, "verified_empty": True}
        with self.store.tx() as c:
            c.execute("DELETE FROM captions WHERE job_id=?", (job_id,))
            c.execute("DELETE FROM caption_revisions WHERE job_id=?", (job_id,))
            c.execute("DELETE FROM artifacts WHERE job_id=?", (job_id,))
            self.store.transition(c, job_id, JobState.DELETED, actor="cleanup", detail={"verified_empty": True})
            c.execute(
                "INSERT INTO tombstones(job_id, owner_id, deleted_at, receipts_json) VALUES(?,?,?,?)",
                (job_id, owner_id, receipt["deleted_at"], json.dumps(receipt)),
            )
            self.audit(actor or f"owner:{owner_id}", "job.delete", job_id, "ok", "verified empty", c=c)
        return {"job_id": job_id, "state": "DELETED", "receipt": receipt}

    # -- playback (MN-C013) -----------------------------------------------------------
    def playback(self, owner_id: str, job_id: str) -> dict:
        j = self.store.get_job(job_id, owner_id)
        pub = self.store.one("SELECT * FROM published WHERE job_id=?", (job_id,))
        if JobState(j["state"]) not in READY_STATES or pub is None:
            raise Conflict(f"job is {j['state']}, not ready for playback", code="not_ready")
        token, exp = grants.issue(self.secret, job_id=job_id, owner_id=owner_id, manifest_hash=pub["manifest_hash"],
                                  ttl=self.settings.grant_ttl_seconds)
        self.audit(f"owner:{owner_id}", "playback.grant", job_id, "ok")
        self.metrics.inc("playback_grants_total")
        base = f"/play/{token}"
        return {
            "manifest_url": f"{base}/master.m3u8",
            "poster_url": f"{base}/poster.jpg",
            "captions_url": f"/v1/jobs/{job_id}/captions.vtt?grant={token}",
            "expires_at": exp,
        }

    def resolve_play(self, token: str, rel: str) -> Path:
        g = grants.verify(self.secret, token)
        pub = self.store.one("SELECT * FROM published WHERE job_id=?", (g["j"],))
        job = self.store.one("SELECT state, owner_id FROM jobs WHERE id=?", (g["j"],))
        if (
            pub is None or job is None or pub["manifest_hash"] != g["m"] or job["owner_id"] != g["o"]
            or JobState(job["state"]) not in READY_STATES
        ):
            raise NotFound("not found")
        art = self.store.one("SELECT * FROM artifacts WHERE job_id=? AND manifest_hash=?", (g["j"], g["m"]))
        files = json.loads(art["files_json"])
        if rel not in files:  # only files listed in the validated bundle manifest are served
            raise NotFound("not found")
        return self.blobs.path(f"{art['bundle_key']}/{rel}")

    # -- captions and summary (MN-C010, MN-C011) ---------------------------------------
    def _duration(self, j) -> float:
        if j["probe_json"]:
            return float(json.loads(j["probe_json"])["duration_s"])
        return float(json.loads(j["estimate_json"] or "{}").get("duration_s", 0))

    def transcript(self, owner_id: str, job_id: str) -> dict:
        self.store.get_job(job_id, owner_id)
        row = self.store.one("SELECT * FROM captions WHERE job_id=?", (job_id,))
        if row is None:
            return {"job_id": job_id, "revision": 0, "source": None, "review_status": None, "cues": []}
        cues = json.loads(row["cues_json"])
        return {"job_id": job_id, "revision": row["revision"], "source": row["source"], "review_status": row["review_status"],
                "content_hash": cap.content_hash([cap.Cue(**c) for c in cues]), "cues": cues}

    def caption_revisions(self, owner_id: str, job_id: str) -> list[dict]:
        self.store.get_job(job_id, owner_id)
        return [
            {"revision": r["revision"], "source": r["source"], "actor": r["actor"], "review_status": r["review_status"],
             "content_hash": r["content_hash"], "cues": len(json.loads(r["cues_json"])), "created_at": r["created_at"]}
            for r in self.store.query("SELECT * FROM caption_revisions WHERE job_id=? ORDER BY revision", (job_id,))
        ]

    def review_captions(self, owner_id: str, job_id: str, *, if_match: int | None) -> dict:
        """The owner confirms the current caption revision; history is kept, nothing is rewritten."""
        self.store.get_job(job_id, owner_id)
        if if_match is None:
            raise InvalidRequest("If-Match revision is required", code="if_match_required")
        with self.store.tx() as c:
            row = c.execute("SELECT revision FROM captions WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise Conflict("this job has no captions yet", code="no_captions")
            if row["revision"] != if_match:
                raise PreconditionFailed(f"captions are at revision {row['revision']}, not {if_match}", code="stale_revision")
            c.execute("UPDATE captions SET review_status='reviewed' WHERE job_id=?", (job_id,))
            c.execute("UPDATE caption_revisions SET review_status='reviewed' WHERE job_id=? AND revision=?",
                      (job_id, if_match))
            self.audit(f"owner:{owner_id}", "captions.review", job_id, "ok", f"revision {if_match}", c=c)
        return self.transcript(owner_id, job_id)

    def captions_vtt(self, owner_id: str, job_id: str) -> str:
        t = self.transcript(owner_id, job_id)
        return cap.to_vtt([cap.Cue(**c) for c in t["cues"]])

    def put_captions(self, owner_id: str, job_id: str, *, if_match: int | None, cues: list[dict] | None = None,
                     vtt: str | None = None, source: str = "owner") -> dict:
        j = self.store.get_job(job_id, owner_id)
        if JobState(j["state"]) not in READY_STATES:
            raise Conflict("captions can be edited once the job is ready", code="not_ready")
        if if_match is None:
            raise InvalidRequest("If-Match revision is required", code="if_match_required")
        raw = cap.parse_vtt(vtt) if vtt is not None else (cues or [])
        normalized, notes = cap.normalize(raw, self._duration(j))
        out = self._write_captions(job_id, normalized, source, if_match, actor=f"owner:{owner_id}",
                                   review_status="owner_edited")
        self.audit(f"owner:{owner_id}", "captions.edit", job_id, "ok", f"revision {out['revision']}")
        return out | {"notes": notes}

    def _write_captions(self, job_id: str, cues: list[cap.Cue], source: str, if_match: int | None, *,
                        actor: str = "worker", review_status: str = "machine_generated") -> dict:
        """Write a new caption revision. Every revision is kept (immutable history)."""
        if review_status not in REVIEW_STATES:
            raise InvalidRequest(f"review_status must be one of {REVIEW_STATES}")
        payload = json.dumps([x.to_dict() for x in cues])
        chash = cap.content_hash(cues)
        now = time.time()
        with self.store.tx() as c:
            row = c.execute("SELECT revision FROM captions WHERE job_id=?", (job_id,)).fetchone()
            current = row["revision"] if row else 0
            if if_match is not None and if_match != current:
                raise PreconditionFailed(f"captions are at revision {current}, not {if_match}", code="stale_revision")
            rev = current + 1
            c.execute(
                "INSERT INTO captions(job_id, revision, cues_json, source, updated_at, review_status) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(job_id) DO UPDATE SET revision=excluded.revision, cues_json=excluded.cues_json, "
                "source=excluded.source, updated_at=excluded.updated_at, review_status=excluded.review_status",
                (job_id, rev, payload, source, now, review_status),
            )
            c.execute(
                "INSERT INTO caption_revisions(job_id, revision, cues_json, content_hash, source, actor, review_status, "
                "created_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, rev, payload, chash, source, actor, review_status, now),
            )
        return {"job_id": job_id, "revision": rev, "review_status": review_status, "content_hash": chash,
                "cues": [x.to_dict() for x in cues]}

    def summary(self, owner_id: str, job_id: str, engine: str = "extractive") -> dict:
        if engine not in ("extractive", "ollama", "openai"):
            raise InvalidRequest("engine must be extractive, ollama or openai")
        t = self.transcript(owner_id, job_id)
        result = summarize([cap.Cue(**c) for c in t["cues"]], engine)
        note = None
        if t["review_status"] == "machine_generated":
            note = "built from machine-generated captions that nobody has reviewed yet"
        return result | {"captions_revision": t["revision"], "captions_review_status": t["review_status"],
                         "review_note": note, "grounding": "each claim cites caption cue ids"}

    # -- recovery (MN-C014) -----------------------------------------------------------
    def recover(self) -> list[dict]:
        """Sweep expired leases: requeue (bounded) or fail, and remove unreferenced bundles."""
        actions = []
        for att in self.store.expired_attempts():
            with self.store.tx() as c:
                a = c.execute("SELECT * FROM attempts WHERE job_id=? AND n=?", (att["job_id"], att["n"])).fetchone()
                if a["state"] != "RUNNING" or a["lease_expires"] >= time.time():
                    continue
                self.store.finish_attempt(c, a["job_id"], a["n"], "LOST", {"reason": "lease expired"})
                j = c.execute("SELECT * FROM jobs WHERE id=?", (a["job_id"],)).fetchone()
                if j["attempt"] != a["n"]:
                    continue
                state = JobState(j["state"])
                if state == JobState.CANCEL_REQUESTED:
                    self.store.transition(c, j["id"], JobState.CANCELED, actor="recovery",
                                          detail={"lost_attempt": a["n"], "reason": "worker stopped during cancel"})
                    self.settle(c, j["id"], Decimal(0))
                    actions.append({"job_id": j["id"], "action": "canceled"})
                elif state in PROCESSING:
                    if a["n"] < j["max_attempts"]:
                        n = a["n"] + 1
                        self.store.transition(c, j["id"], JobState.QUEUED, actor="recovery",
                                              detail={"lost_attempt": a["n"], "new_attempt": n, "lost_in": state.value},
                                              attempt=n)
                        self.store.enqueue(c, j["id"], n)
                        actions.append({"job_id": j["id"], "action": "requeued", "attempt": n, "lost_in": state.value})
                    else:
                        self.store.transition(c, j["id"], JobState.FAILED, actor="recovery",
                                              detail={"lost_attempt": a["n"]}, error_code="worker_lost",
                                              error_detail=f"worker stopped {a['n']} time(s); attempt limit reached")
                        self.settle(c, j["id"], Decimal(0))
                        actions.append({"job_id": j["id"], "action": "failed"})
            self.blobs.delete_prefix(f"staging/{att['job_id']}/a{att['n']}")
        actions += self.sweep_orphans()
        return actions

    def dispatch(self, fault: str | None = None) -> list[dict]:
        return self.dispatcher.dispatch_due(fault=fault)

    def reconcile(self, stale_after_s: float = 60.0) -> list[dict]:
        return reconcile_outbox(self.store, dispatcher=self.dispatcher, stale_after_s=stale_after_s)

    def ingest_events(self, records: list) -> list[dict]:
        """S3 ObjectCreated notifications (or replays) -> dedupe, quarantine, match committed uploads."""
        out = intake.ingest(self.store, records, input_bucket=self.settings.s3_bucket)
        for r in out:
            self.metrics.inc("intake_events_total", outcome=r["outcome"])
        return out

    def gauges(self) -> dict:
        states = {r["state"]: r["n"] for r in self.store.query("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")}
        b = self.store.budget()
        ob = outbox_stats(self.store)
        return {
            "jobs": {f"state={k}": v for k, v in states.items()},
            "outbox": {f"status={k}": v["count"] for k, v in ob.items()},
            "outbox_oldest_age_seconds": {f"status={k}": v["oldest_age_s"] or 0 for k, v in ob.items()},
            "budget_reserved_usd": float(b["reserved"]),
            "budget_measured_usd": float(b["measured"]),
            "budget_cap_usd": float(b["cap"]),
            "quarantined_events": self.store.one("SELECT COUNT(*) AS n FROM quarantine")["n"],
        }

    def evidence(self, owner_id: str, job_id: str) -> dict:
        """Everything needed to explain one job afterwards (no media, no caption text)."""
        view = self.job_view(owner_id, job_id)
        art = self.store.one("SELECT * FROM artifacts WHERE job_id=? ORDER BY created_at DESC", (job_id,))
        manifest = None
        if art is not None:
            p = self.blobs.path(f"{art['bundle_key']}/bundle.json")
            if p.exists():
                manifest = json.loads(p.read_text())
        return {
            "job": view,
            "events": self.events(owner_id, job_id),
            "executions": executions_for(self.store, job_id),
            "ledger": self.ledger(owner_id, job_id),
            "caption_revisions": self.caption_revisions(owner_id, job_id),
            "audit": [a for a in self.audit_log(owner_id, 500) if a["target"] == job_id],
            "bundle_manifest": manifest,
            "rate_card": self.rate_card_view(),
            "exported_at": time.time(),
        }

    def sweep_orphans(self) -> list[dict]:
        root = self.blobs.path("published") if self.blobs.exists("published") else None
        out = []
        if root is None:
            return out
        for job_dir in root.iterdir():
            j = self.store.one("SELECT state FROM jobs WHERE id=?", (job_dir.name,))
            if j is not None and j["state"] == JobState.PUBLISHING.value:
                continue  # a live publisher may be between rename and commit
            pub = self.store.one("SELECT manifest_hash FROM published WHERE job_id=?", (job_dir.name,))
            keep = pub["manifest_hash"].split(":")[-1] if pub else None
            for b in job_dir.iterdir():
                if b.name != keep:
                    self.blobs.delete_prefix(f"published/{job_dir.name}/{b.name}")
                    out.append({"job_id": job_dir.name, "action": "removed_orphan_bundle", "bundle": b.name})
        return out


def job_id_of(j) -> str:
    return j["id"]
