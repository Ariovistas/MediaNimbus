import hashlib
import time
from decimal import Decimal

import pytest

from medianimbus.config import load_settings
from medianimbus.domain.errors import Conflict, FencedOut, InvalidRequest, NotFound, QuotaExceeded
from medianimbus.domain.states import JobState
from medianimbus.service import MediaNimbus

DATA = b"not really a video, but uploads only check size and sha256" * 10
SHA = hashlib.sha256(DATA).hexdigest()


def _commit(svc, oid, data=DATA, key=None):
    up = svc.create_upload(oid, filename="a.mp4", size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                           idempotency_key=key)
    ver = svc.put_content(oid, up["upload_id"], [data])
    return up, ver, svc.commit(oid, up["upload_id"], ver["version_id"])


def test_upload_idempotency_and_checksum(svc, owner):
    oid, _ = owner
    a = svc.create_upload(oid, filename="a.mp4", size=len(DATA), sha256=SHA, idempotency_key="k1")
    b = svc.create_upload(oid, filename="a.mp4", size=len(DATA), sha256=SHA, idempotency_key="k1")
    assert a["upload_id"] == b["upload_id"]
    with pytest.raises(Conflict):
        svc.create_upload(oid, filename="b.mp4", size=len(DATA), sha256=SHA, idempotency_key="k1")
    with pytest.raises(InvalidRequest) as e:
        svc.put_content(oid, a["upload_id"], [DATA[:-1] + b"!"])
    assert e.value.code == "checksum_mismatch"
    with pytest.raises(InvalidRequest):
        svc.create_upload(oid, filename="../evil.mp4.exe", size=1, sha256=SHA)


def test_source_versions_are_immutable(svc, owner):
    oid, _ = owner
    up = svc.create_upload(oid, filename="a.mp4", size=len(DATA), sha256=SHA)
    v1 = svc.put_content(oid, up["upload_id"], [DATA])
    v2 = svc.put_content(oid, up["upload_id"], [DATA])
    assert v1["version_id"] != v2["version_id"]
    p = svc.blobs.path(f"input/{oid}/{up['upload_id']}/{v1['version_id']}/source")
    assert p.read_bytes() == DATA
    assert not p.stat().st_mode & 0o222  # read-only on disk (root can still write, so check the bits)


def test_commit_is_idempotent_and_creates_job_with_outbox(svc, owner):
    oid, _ = owner
    up, ver, job = _commit(svc, oid)
    again = svc.commit(oid, up["upload_id"], ver["version_id"])
    assert again["job_id"] == job["job_id"] and again["duplicate"]
    assert job["state"] == "QUEUED" and job["revision"] == 2
    assert [e["to"] for e in svc.events(oid, job["job_id"])] == ["COMMITTED", "QUEUED"]
    assert svc.store.one("SELECT COUNT(*) n FROM outbox")["n"] == 1
    assert svc.store.one("SELECT COUNT(*) n FROM jobs")["n"] == 1


def test_owner_isolation(svc, owner):
    oid, _ = owner
    other, _ = svc.create_owner("bob")
    _, _, job = _commit(svc, oid)
    with pytest.raises(NotFound):
        svc.job_view(other, job["job_id"])
    with pytest.raises(NotFound):
        svc.delete(other, job["job_id"])


def test_budget_admission_refuses_over_cap(tmp_path):
    svc = MediaNimbus(load_settings(tmp_path / "h", budget_cap=Decimal("0.000001")))
    oid, _ = svc.create_owner("alice")
    with pytest.raises(QuotaExceeded):
        _commit(svc, oid)
    assert svc.store.one("SELECT COUNT(*) n FROM jobs")["n"] == 0


def test_job_cap(tmp_path):
    svc = MediaNimbus(load_settings(tmp_path / "h", max_jobs=1))
    oid, _ = svc.create_owner("alice")
    _commit(svc, oid)
    with pytest.raises(QuotaExceeded):
        _commit(svc, oid, DATA + b"2")


def test_cancel_queued_retry_and_delete(svc, owner):
    oid, _ = owner
    _, _, job = _commit(svc, oid)
    jid = job["job_id"]
    assert svc.cancel(oid, jid)["state"] == "CANCELED"
    assert svc.store.budget()["reserved"] == 0
    assert svc.store.claim_next("w", 5, 2) is None  # the stale intent is skipped, never run
    r = svc.retry(oid, jid)
    assert r["state"] == "QUEUED" and r["attempt"] == 2
    svc.cancel(oid, jid)
    d1 = svc.delete(oid, jid)
    assert d1["state"] == "DELETED" and d1["receipt"]["verified_empty"]
    assert svc.delete(oid, jid) == d1  # repeat is stable
    assert not any(svc.blobs.root.glob(f"input/{oid}/*"))


def test_stale_revision_is_refused(svc, owner):
    oid, _ = owner
    _, _, job = _commit(svc, oid)
    from medianimbus.domain.errors import PreconditionFailed

    with pytest.raises(PreconditionFailed):
        svc.cancel(oid, job["job_id"], expected_revision=1)


def test_fencing_and_lease_recovery(svc, owner):
    oid, _ = owner
    _, _, job = _commit(svc, oid)
    jid = job["job_id"]
    claimed = svc.store.claim_next("w1", 0.2, 2)
    assert claimed and claimed[1] == 1
    _, n, fence = claimed
    with svc.store.tx() as c:
        svc.store.transition(c, jid, JobState.PROBING, actor="w1", fence=(n, fence))
    time.sleep(0.3)
    actions = svc.recover()
    assert {"job_id": jid, "action": "requeued", "attempt": 2, "lost_in": "PROBING"} in actions
    with pytest.raises(FencedOut):
        svc.store.heartbeat(jid, 1, fence, 5)
    with pytest.raises(FencedOut):
        with svc.store.tx() as c:
            svc.store.transition(c, jid, JobState.ENCODING, actor="w1", fence=(1, fence))
    # second loss exceeds max_attempts (2) -> FAILED, reservation released
    _, n2, f2 = svc.store.claim_next("w2", 0.2, 2)
    with svc.store.tx() as c:
        svc.store.transition(c, jid, JobState.PROBING, actor="w2", fence=(n2, f2))
    time.sleep(0.3)
    svc.recover()
    v = svc.job_view(oid, jid)
    assert v["state"] == "FAILED" and v["error"]["code"] == "worker_lost"
    assert [a["state"] for a in v["attempts"]] == ["LOST", "LOST"]
    assert svc.store.budget()["reserved"] == 0


def test_concurrency_cap(svc, owner):
    oid, _ = owner
    for i in range(3):
        _commit(svc, oid, DATA + bytes([i]))
    assert svc.store.claim_next("w", 30, 2) and svc.store.claim_next("w", 30, 2)
    assert svc.store.claim_next("w", 30, 2) is None


def test_list_jobs_pagination(svc, owner):
    oid, _ = owner
    ids = [_commit(svc, oid, DATA + bytes([i]))[2]["job_id"] for i in range(3)]
    page1 = svc.list_jobs(oid, limit=2)
    page2 = svc.list_jobs(oid, limit=2, cursor=page1["next_cursor"])
    got = [j["job_id"] for j in page1["jobs"] + page2["jobs"]]
    assert sorted(got) == sorted(ids) and page2["next_cursor"] is None
