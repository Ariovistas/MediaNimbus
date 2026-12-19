"""MN-C017 retention sweep and delete inventory; schema migrations from the beta database."""

import hashlib
import sqlite3
import time

import pytest

from medianimbus import retention
from medianimbus.config import load_settings
from medianimbus.service import MediaNimbus
from medianimbus.store import SCHEMA, SCHEMA_VERSION, Store
from medianimbus.worker import Worker

from .conftest import needs_ffmpeg

quiet = lambda *_: None  # noqa: E731
DATA = b"retention" * 30


def _pending_upload(svc, oid):
    up = svc.create_upload(oid, filename="a.mp4", size=len(DATA), sha256=hashlib.sha256(DATA).hexdigest())
    svc.put_content(oid, up["upload_id"], [DATA])
    return up["upload_id"]


def test_expired_upload_is_removed_and_dry_run_changes_nothing(svc, owner):
    oid, _ = owner
    uid = _pending_upload(svc, oid)
    later = time.time() + svc.settings.upload_ttl_seconds + 10
    dry = retention.sweep(svc, now=later, dry_run=True)
    assert {"action": "expire_upload", "upload_id": uid} in dry["actions"]
    assert svc.sources.list_prefix(f"input/{oid}/{uid}")  # still there
    real = retention.sweep(svc, now=later)
    assert real["dry_run"] is False
    assert svc.sources.list_prefix(f"input/{oid}/{uid}") == []
    assert svc.store.one("SELECT state FROM uploads WHERE id=?", (uid,))["state"] == "EXPIRED"
    assert retention.sweep(svc, now=later)["actions"] == [] or all(
        a["action"] != "expire_upload" for a in retention.sweep(svc, now=later)["actions"])  # idempotent


def test_abandoned_staging_is_removed(svc):
    p = svc.blobs.path("staging/job_x/a1")
    p.mkdir(parents=True)
    (p / "seg.ts").write_bytes(b"x")
    acts = retention.sweep(svc, now=time.time() + svc.settings.retain_staging_s + 5)["actions"]
    assert {"action": "remove_staging", "job_id": "job_x", "attempt": "a1"} in acts
    assert not svc.blobs.exists("staging/job_x/a1")


def test_audit_pruned_after_retention(svc, owner):
    oid, _ = owner
    svc.audit("t", "x", "y", "ok")
    acts = retention.sweep(svc, now=time.time() + svc.settings.retain_audit_s + 5)["actions"]
    assert any(a["action"] == "prune_audit" for a in acts)
    assert svc.store.one("SELECT COUNT(*) AS n FROM audit WHERE action='x'")["n"] == 0


@needs_ffmpeg
def test_outputs_expire_through_verified_delete(tmp_path, media_dir):
    svc = MediaNimbus(load_settings(tmp_path, retain_outputs_s=60))
    oid, _ = svc.create_owner("alice")
    job = svc.submit_file(oid, media_dir / "silent.mp4", profile="fixed360")
    Worker(svc, log=quiet).run(once=True)
    jid = job["job_id"]
    inv = svc.delete_inventory(oid, jid)
    assert inv["can_delete_now"] and inv["removes"]["objects"][1]["objects"] > 0
    assert "tombstone" in inv["keeps"]
    acts = retention.sweep(svc, now=time.time() + 120)["actions"]
    assert {"action": "expire_outputs", "job_id": jid} in acts
    v = svc.delete(oid, jid)  # already deleted: returns the stored receipt
    assert v["state"] == "DELETED" and v["receipt"]["verified_empty"]
    assert any(r["actor"] == "retention" and r["action"] == "job.delete" for r in svc.audit_log(oid))


def test_inventory_blocks_active_job(svc, owner):
    oid, _ = owner
    uid = _pending_upload(svc, oid)
    ver = svc.store.one("SELECT version_id FROM upload_versions WHERE upload_id=?", (uid,))["version_id"]
    job = svc.commit(oid, uid, ver)
    inv = svc.delete_inventory(oid, job["job_id"])
    assert inv["can_delete_now"] is False and "cancel" in inv["blocked_reason"]


def test_beta_database_migrates_in_place(tmp_path):
    db = tmp_path / "state.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    c.execute("INSERT INTO meta(key, value) VALUES('schema_version', '1')")
    c.execute("INSERT INTO owners(id, name, token_hash, created_at) VALUES('own_1','beta','h',0)")
    c.execute(
        "INSERT INTO jobs(id, owner_id, upload_id, source_version, source_sha256, source_key, source_size, filename, profile,"
        " state, revision, attempt, max_attempts, created_at, updated_at) VALUES('job_1','own_1','up_1','v_1','s','k',1,'a.mp4',"
        "'standard','READY',5,1,3,0,0)")
    c.commit()
    c.close()
    store = Store(db)
    assert store.schema_version() == SCHEMA_VERSION
    row = store.one("SELECT * FROM jobs WHERE id='job_1'")
    assert row["state"] == "READY" and row["trace_id"] is None
    assert store.one("SELECT disabled FROM owners WHERE id='own_1'")["disabled"] == 0
    assert store.migrate() == []  # idempotent


def test_new_store_is_at_latest_version(tmp_path):
    s = Store(tmp_path / "x.db")
    assert s.schema_version() == SCHEMA_VERSION
    tables = {r["name"] for r in s.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"identities", "executions", "intake_events", "quarantine", "caption_revisions", "ledger", "audit",
            "settings_kv"} <= tables


@pytest.mark.parametrize("bad", ["../x", "/abs", "a//b", "a/./b"])
def test_blob_store_refuses_unsafe_keys(svc, bad):
    with pytest.raises(Exception):
        svc.blobs.path(bad)
