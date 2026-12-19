import hashlib

import pytest
from fastapi.testclient import TestClient

from medianimbus.api import create_app
from medianimbus.worker import Worker

from .conftest import needs_ffmpeg


@pytest.fixture
def client(svc):
    return TestClient(create_app(svc.settings, svc))


def H(token):
    return {"Authorization": f"Bearer {token}"}


def test_auth_and_problem_json(client, owner):
    r = client.get("/v1/jobs")
    assert r.status_code == 401
    body = r.json()
    assert r.headers["content-type"].startswith("application/problem+json")
    assert set(body) == {"code", "title", "status", "trace_id", "retryable"}
    assert client.get("/v1/jobs/job_nope", headers=H(owner[1])).status_code == 404


def test_upload_rejects_bad_input(client, owner):
    r = client.post("/v1/uploads", json={"filename": "a.mp4", "size": 10, "sha256": "zz"}, headers=H(owner[1]))
    assert r.status_code == 400
    r = client.post("/v1/uploads", json={"filename": "a.mp4", "size": 300 * 1024 * 1024, "sha256": "a" * 64},
                    headers=H(owner[1]))
    assert r.status_code == 413


@needs_ffmpeg
def test_full_http_flow(client, svc, owner, media_dir):
    oid, token = owner
    data = (media_dir / "clip.mp4").read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    up = client.post("/v1/uploads", json={"filename": "clip.mp4", "size": len(data), "sha256": sha,
                                          "options": {"speech": False}}, headers=H(token)).json()
    ver = client.put(up["upload_url"], content=data, headers=H(token)).json()
    r = client.post(f"/v1/uploads/{up['upload_id']}/commit", json={"version_id": ver["version_id"]}, headers=H(token))
    assert r.status_code == 202
    jid = r.json()["job_id"]
    assert client.post(f"/v1/jobs/{jid}/playback", headers=H(token)).status_code == 409
    Worker(svc, log=lambda *_: None).run(once=True)
    assert client.get(f"/v1/jobs/{jid}", headers=H(token)).json()["state"] == "READY"
    g = client.post(f"/v1/jobs/{jid}/playback", headers=H(token))
    assert g.headers["cache-control"] == "no-store"
    m = client.get(g.json()["manifest_url"])
    assert m.status_code == 200 and m.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    # captions with optimistic concurrency
    cues = [{"start": 0, "end": 2, "text": "hello"}]
    assert client.put(f"/v1/jobs/{jid}/captions", json={"cues": cues}, headers=H(token)).status_code == 400
    ok = client.put(f"/v1/jobs/{jid}/captions", json={"cues": cues}, headers=H(token) | {"If-Match": "0"})
    assert ok.json()["revision"] == 1
    assert client.put(f"/v1/jobs/{jid}/captions", json={"cues": cues}, headers=H(token) | {"If-Match": "0"}).status_code == 412
    tok = g.json()["manifest_url"].split("/")[2]
    assert "hello" in client.get(f"/v1/jobs/{jid}/captions.vtt?grant={tok}").text
    assert client.get(f"/v1/jobs/{jid}/summary", headers=H(token)).json()["claims"][0]["cue_ids"] == ["c001"]
    # deleting revokes playback immediately
    assert client.delete(f"/v1/jobs/{jid}", headers=H(token)).json()["state"] == "DELETED"
    assert client.get(g.json()["manifest_url"]).status_code == 404


def test_dashboard_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "MediaNimbus" in r.text
