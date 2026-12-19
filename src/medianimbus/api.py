"""Local HTTP API (FastAPI). Same contract as the planned API Gateway + Lambda (plan S04 / CONTRACTS).

Every route resolves the caller to a ``Principal`` first: an owner plus the scopes
its token carries (``media.read`` / ``media.write``). Write routes need
``media.write``. Errors are Problem JSON with a ``trace_id`` that also appears in
the ``X-Trace-Id`` response header and in the audit log.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, grants
from .auth import READ, WRITE, Forbidden
from .config import Settings
from .domain.errors import MediaNimbusError, NotFound, TooLarge
from .domain.recipe import MAX_BYTES
from .service import MediaNimbus
from .telemetry import new_trace_id, redact, trace_var

STATIC = Path(__file__).parent / "static"
MEDIA_TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".jpg": "image/jpeg", ".json": "application/json"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; worker-src 'self' blob:; frame-ancestors 'none'"
    ),
}


class UploadIn(BaseModel):
    filename: str
    size: int = Field(gt=0)
    sha256: str
    profile: str = "standard"
    options: dict = Field(default_factory=dict)


class CommitIn(BaseModel):
    version_id: str


class RevisionIn(BaseModel):
    expected_revision: int | None = None


class CaptionsIn(BaseModel):
    cues: list[dict] | None = None
    vtt: str | None = None


class AdmissionIn(BaseModel):
    enabled: bool


def _route_name(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", "unmatched")


def create_app(settings: Settings, svc: MediaNimbus | None = None) -> FastAPI:
    svc = svc or MediaNimbus(settings)
    app = FastAPI(title="MediaNimbus", version=__version__,
                  description="Local media processing API: upload, durable jobs, validated private HLS, captions and "
                              "grounded summaries. Same contract as the planned AWS deployment.")
    app.state.svc = svc

    @app.middleware("http")
    async def trace_and_measure(request: Request, call_next):
        trace = new_trace_id()
        token = trace_var.set(trace)
        t0 = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            trace_var.reset(token)
        route = _route_name(request)
        svc.metrics.observe(route, time.perf_counter() - t0)
        svc.metrics.inc("http_requests_total", route=route, status=str(response.status_code))
        response.headers["X-Trace-Id"] = trace
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    @app.exception_handler(MediaNimbusError)
    async def problem(request: Request, exc: MediaNimbusError):
        return JSONResponse(
            status_code=exc.status,
            media_type="application/problem+json",
            content={"code": exc.code, "title": redact(str(exc)), "status": exc.status,
                     "trace_id": trace_var.get() or new_trace_id(), "retryable": exc.retryable},
        )

    def bearer(authorization: str | None) -> str | None:
        return authorization.split(" ", 1)[1].strip() if authorization and authorization.lower().startswith("bearer ") else None

    def reader(authorization: str | None) -> str:
        return svc.principal(bearer(authorization), READ).owner_id

    def writer(authorization: str | None) -> str:
        return svc.principal(bearer(authorization), WRITE).owner_id

    @app.get("/healthz")
    def health():
        return {"ok": True, "version": __version__, "profile": settings.profile}

    @app.get("/readyz")
    def ready():
        svc.store.one("SELECT 1 AS ok")
        return {"ok": True, "ffmpeg": svc.tools.ffmpeg, "schema_version": svc.store.schema_version()}

    @app.get("/metrics")
    def metrics(authorization: str | None = Header(None)):
        reader(authorization)  # counts only, but still not public
        return PlainTextResponse(svc.metrics.render(svc.gauges()), media_type="text/plain; version=0.0.4")

    @app.get("/v1/me")
    def me(authorization: str | None = Header(None)):
        p = svc.principal(bearer(authorization), READ)
        name = svc.store.one("SELECT name FROM owners WHERE id=?", (p.owner_id,))
        return {"owner_id": p.owner_id, "name": name["name"] if name else None, "scopes": sorted(p.scopes), "kind": p.kind}

    @app.post("/v1/uploads", status_code=201)
    def create_upload(body: UploadIn, authorization: str | None = Header(None), idempotency_key: str | None = Header(None)):
        return svc.create_upload(writer(authorization), filename=body.filename, size=body.size, sha256=body.sha256,
                                 profile=body.profile, options=body.options, idempotency_key=idempotency_key)

    @app.put("/v1/uploads/{upload_id}/content")
    async def put_content(upload_id: str, request: Request, authorization: str | None = Header(None)):
        oid = writer(authorization)
        # Spool the body (bounded), then hand it to the source store as an immutable version.
        with tempfile.SpooledTemporaryFile(max_size=8 << 20) as tmp:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise TooLarge("upload exceeds the size limit")
                tmp.write(chunk)
            tmp.seek(0)
            return svc.put_content(oid, upload_id, iter(lambda: tmp.read(1 << 20), b""))

    @app.post("/v1/uploads/{upload_id}/commit", status_code=202)
    def commit(upload_id: str, body: CommitIn, authorization: str | None = Header(None)):
        return svc.commit(writer(authorization), upload_id, body.version_id)

    @app.get("/v1/jobs")
    def list_jobs(status: str | None = None, limit: int = 50, cursor: str | None = None,
                  authorization: str | None = Header(None)):
        return svc.list_jobs(reader(authorization), status=status, limit=limit, cursor=cursor)

    @app.get("/v1/jobs/{job_id}")
    def get_job(job_id: str, authorization: str | None = Header(None)):
        return svc.job_view(reader(authorization), job_id)

    @app.get("/v1/jobs/{job_id}/events")
    def events(job_id: str, authorization: str | None = Header(None)):
        return {"events": svc.events(reader(authorization), job_id)}

    @app.get("/v1/jobs/{job_id}/evidence")
    def evidence(job_id: str, authorization: str | None = Header(None)):
        return svc.evidence(reader(authorization), job_id)

    @app.post("/v1/jobs/{job_id}/cancel", status_code=202)
    def cancel(job_id: str, body: RevisionIn | None = None, authorization: str | None = Header(None)):
        return svc.cancel(writer(authorization), job_id, body.expected_revision if body else None)

    @app.post("/v1/jobs/{job_id}/retry", status_code=202)
    def retry(job_id: str, body: RevisionIn | None = None, authorization: str | None = Header(None)):
        return svc.retry(writer(authorization), job_id, body.expected_revision if body else None)

    @app.get("/v1/jobs/{job_id}/delete-inventory")
    def delete_inventory(job_id: str, authorization: str | None = Header(None)):
        return svc.delete_inventory(reader(authorization), job_id)

    @app.delete("/v1/jobs/{job_id}", status_code=202)
    def delete(job_id: str, authorization: str | None = Header(None)):
        return svc.delete(writer(authorization), job_id)

    @app.post("/v1/jobs/{job_id}/playback")
    def playback(job_id: str, response: Response, authorization: str | None = Header(None)):
        response.headers["Cache-Control"] = "no-store"
        return svc.playback(reader(authorization), job_id)

    @app.get("/v1/jobs/{job_id}/transcript")
    def transcript(job_id: str, authorization: str | None = Header(None)):
        return svc.transcript(reader(authorization), job_id)

    @app.get("/v1/jobs/{job_id}/captions.vtt")
    def captions_vtt(job_id: str, authorization: str | None = Header(None), grant: str | None = None):
        if grant:  # <track> elements cannot send headers, so the player passes its playback grant
            data = grants.verify(svc.secret, grant)
            if data["j"] != job_id:
                raise NotFound("not found")
            oid = data["o"]
        else:
            oid = reader(authorization)
        return PlainTextResponse(svc.captions_vtt(oid, job_id), media_type="text/vtt",
                                 headers={"Cache-Control": "private, no-store"})

    def _if_match(value: str | None) -> int | None:
        v = (value or "").strip().strip('"')
        return int(v) if v.isdigit() else None

    @app.put("/v1/jobs/{job_id}/captions")
    def put_captions(job_id: str, body: CaptionsIn, authorization: str | None = Header(None),
                     if_match: str | None = Header(None)):
        return svc.put_captions(writer(authorization), job_id, if_match=_if_match(if_match), cues=body.cues, vtt=body.vtt)

    @app.get("/v1/jobs/{job_id}/captions/revisions")
    def caption_revisions(job_id: str, authorization: str | None = Header(None)):
        return {"revisions": svc.caption_revisions(reader(authorization), job_id)}

    @app.post("/v1/jobs/{job_id}/captions/review")
    def review_captions(job_id: str, authorization: str | None = Header(None), if_match: str | None = Header(None)):
        return svc.review_captions(writer(authorization), job_id, if_match=_if_match(if_match))

    @app.get("/v1/jobs/{job_id}/summary")
    def summary(job_id: str, engine: str = "extractive", authorization: str | None = Header(None)):
        return svc.summary(reader(authorization), job_id, engine)

    @app.get("/v1/jobs/{job_id}/cost")
    def job_cost(job_id: str, authorization: str | None = Header(None)):
        return svc.cost_view(reader(authorization), job_id)

    @app.get("/v1/settings")
    def get_settings(authorization: str | None = Header(None)):
        reader(authorization)
        return svc.settings_view()

    @app.put("/v1/settings/admission")
    def set_admission(body: AdmissionIn, authorization: str | None = Header(None)):
        oid = writer(authorization)
        role = svc.store.one("SELECT role FROM owners WHERE id=?", (oid,))
        if settings.profile != "local" and (role is None or role["role"] != "admin"):
            raise Forbidden("only an administrator can change admission outside the local profile", code="admin_only")
        return svc.set_admission(body.enabled, actor=f"owner:{oid}")

    @app.get("/v1/audit")
    def audit(limit: int = 100, authorization: str | None = Header(None)):
        return {"records": svc.audit_log(reader(authorization), limit)}

    @app.get("/play/{token}/{path:path}")
    def play(token: str, path: str):
        f = svc.resolve_play(token, path)
        cache = "private, max-age=60" if f.suffix == ".ts" else "private, no-store"
        return FileResponse(f, media_type=MEDIA_TYPES.get(f.suffix, "application/octet-stream"),
                            headers={"Cache-Control": cache})

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="ui")
    return app
