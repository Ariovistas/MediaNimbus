"""HTTP contract for the v1.0 additions: tracing, metrics, settings, audit, inventory, caption review."""

import hashlib

import pytest
from fastapi.testclient import TestClient

from medianimbus.api import create_app
from medianimbus.config import load_settings
from medianimbus.service import MediaNimbus
from medianimbus.worker import Worker

from .conftest import needs_ffmpeg

quiet = lambda *_: None  # noqa: E731


@pytest.fixture
def client(svc):
    return TestClient(create_app(svc.settings, svc))


def H(token, **extra):
    return {"Authorization": f"Bearer {token}", **extra}


def test_health_ready_and_security_headers(client):
    r = client.get("/healthz")
    assert r.json()["ok"] and r.json()["version"] == "1.0.0"
    for h in ("X-Content-Type-Options", "Content-Security-Policy", "Referrer-Policy", "X-Frame-Options"):
        assert h in r.headers
    assert len(r.headers["X-Trace-Id"]) == 16
    assert client.get("/readyz").json()["schema_version"] >= 3


def test_problem_trace_id_matches_header_and_title_is_redacted(client):
    r = client.get("/v1/jobs", headers=H("mn_this-token-value-should-not-come-back"))
    assert r.status_code == 401
    assert r.json()["trace_id"] == r.headers["X-Trace-Id"]
    assert "this-token-value" not in r.text


def test_metrics_need_auth_and_count_requests(client, owner):
    assert client.get("/metrics").status_code == 401
    client.get("/v1/jobs", headers=H(owner[1]))
    text = client.get("/metrics", headers=H(owner[1])).text
    assert 'http_requests_total{route="/v1/jobs",status="200"}' in text
    assert "budget_cap_usd" in text and "medianimbus_http_request_seconds" in text
    assert owner[1] not in text


def test_metrics_render_with_queued_work(client, svc, owner, media_dir):
    """Regression: /metrics failed once the outbox had rows (nested gauge values)."""
    svc.submit_file(owner[0], media_dir / "clip.mp4", profile="fixed360", speech=False)
    r = client.get("/metrics", headers=H(owner[1]))
    assert r.status_code == 200
    assert 'outbox{status="' in r.text and 'jobs{state="' in r.text
    assert "outbox_oldest_age_seconds" in r.text
    for line in r.text.splitlines():
        if line and not line.startswith("#"):
            float(line.rsplit(" ", 1)[1])  # every sample value is a number


def test_me_settings_audit(client, owner, svc):
    oid, tok = owner
    me = client.get("/v1/me", headers=H(tok)).json()
    assert me == {"owner_id": oid, "name": "alice", "scopes": ["media.read", "media.write"], "kind": "dev"}
    s = client.get("/v1/settings", headers=H(tok)).json()
    assert s["profile"] == "local" and s["rate_card"]["hash"].startswith("sha256:")
    assert s["identity"]["dev_identity"] is True and s["admission_enabled"] is True
    r = client.put("/v1/settings/admission", headers=H(tok), json={"enabled": False})
    assert r.json() == {"admission_enabled": False}
    up = client.post("/v1/uploads", headers=H(tok), json={"filename": "a.mp4", "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}).json()
    ver = client.put(up["upload_url"], headers=H(tok), content=b"abc").json()
    r = client.post(f"/v1/uploads/{up['upload_id']}/commit", headers=H(tok), json={"version_id": ver["version_id"]})
    assert r.status_code == 429 and r.json()["code"] == "admission_disabled"
    acts = [a["action"] for a in client.get("/v1/audit", headers=H(tok)).json()["records"]]
    assert "admission.disable" in acts


def test_admission_is_admin_only_outside_local(tmp_path):
    svc = MediaNimbus(load_settings(tmp_path, profile="cloud", allow_dev_identity=False))
    oid, _ = svc.create_owner("alice")
    c = TestClient(create_app(svc.settings, svc))
    r = c.put("/v1/settings/admission", headers=H(svc.issue_token(oid)), json={"enabled": False})
    assert r.status_code == 403 and r.json()["code"] == "admin_only"


def test_cloud_profile_requires_rights_acknowledgement(tmp_path):
    svc = MediaNimbus(load_settings(tmp_path, profile="cloud", allow_dev_identity=False))
    oid, _ = svc.create_owner("alice")
    c = TestClient(create_app(svc.settings, svc))
    body = {"filename": "a.mp4", "size": 3, "sha256": "0" * 64}
    r = c.post("/v1/uploads", headers=H(svc.issue_token(oid)), json=body)
    assert r.status_code == 400 and r.json()["code"] == "rights_not_acknowledged"
    r = c.post("/v1/uploads", headers=H(svc.issue_token(oid)), json=body | {"options": {"rights_acknowledged": True}})
    assert r.status_code == 201


def test_owner_isolation_on_new_routes(client, svc, owner):
    oid, tok = owner
    _, other = svc.create_owner("mallory")
    up = client.post("/v1/uploads", headers=H(tok), json={"filename": "a.mp4", "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}).json()
    ver = client.put(up["upload_url"], headers=H(tok), content=b"abc").json()
    job = client.post(f"/v1/uploads/{up['upload_id']}/commit", headers=H(tok), json={"version_id": ver["version_id"]}).json()
    for path in ("delete-inventory", "evidence", "captions/revisions", "cost", "transcript"):
        assert client.get(f"/v1/jobs/{job['job_id']}/{path}", headers=H(other)).status_code == 404, path
    assert client.post(f"/v1/jobs/{job['job_id']}/captions/review", headers=H(other, **{"If-Match": "1"})).status_code == 404


@needs_ffmpeg
def test_inventory_evidence_review_over_http(client, svc, owner, media_dir):
    oid, tok = owner
    job = svc.submit_file(oid, media_dir / "clip.mp4", profile="fixed360", speech=False)
    Worker(svc, log=quiet).run(once=True)
    jid = job["job_id"]
    inv = client.get(f"/v1/jobs/{jid}/delete-inventory", headers=H(tok)).json()
    assert inv["can_delete_now"] is True
    ev = client.get(f"/v1/jobs/{jid}/evidence", headers=H(tok)).json()
    assert ev["executions"][0]["status"] == "SUCCEEDED"
    assert [e["kind"] for e in ev["ledger"]][:1] == ["reserve"]
    assert ev["bundle_manifest"]["files"]
    # No captions were requested, so review is refused with a clear code.
    r = client.post(f"/v1/jobs/{jid}/captions/review", headers=H(tok, **{"If-Match": "0"}))
    assert r.status_code == 409 and r.json()["code"] == "no_captions"
    cue = [{"start": 0.5, "end": 2.0, "text": "Hello"}]
    r = client.put(f"/v1/jobs/{jid}/captions", headers=H(tok, **{"If-Match": "0"}), json={"cues": cue})
    assert r.status_code == 200 and r.json()["revision"] == 1
    r = client.post(f"/v1/jobs/{jid}/captions/review", headers=H(tok, **{"If-Match": '"1"'}))
    assert r.json()["review_status"] == "reviewed"
    revs = client.get(f"/v1/jobs/{jid}/captions/revisions", headers=H(tok)).json()["revisions"]
    assert revs[0]["review_status"] == "reviewed" and revs[0]["source"] == "owner"
    grant = client.post(f"/v1/jobs/{jid}/playback", headers=H(tok)).json()
    vtt = client.get(grant["captions_url"])
    assert vtt.status_code == 200 and "Hello" in vtt.text
    assert client.delete(f"/v1/jobs/{jid}", headers=H(tok)).json()["state"] == "DELETED"
    assert client.get(grant["manifest_url"]).status_code == 404
