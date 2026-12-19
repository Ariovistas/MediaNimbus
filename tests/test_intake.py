"""MN-C003 event intake: parse, dedupe, quarantine, never start work for uncommitted bytes."""

import json

import pytest

from medianimbus import intake

BUCKET = "medianimbus-input"


def rec(key="input/own_x/up_y/v_z/source", version="pv-1", name="ObjectCreated:Put", bucket=BUCKET):
    return intake.s3_event(bucket, key, version, event_name=name)


def test_parse_record_variants():
    ref = intake.parse_record(rec(key="input/a b/c+d/source"), input_bucket=BUCKET)
    assert ref.key == "input/a b/c+d/source"  # URL-decoded, '+' in the original survives quote_plus round trip
    assert intake.parse_record(rec(name="ObjectRemoved:Delete"), input_bucket=BUCKET).startswith("ignored_event_type")
    assert intake.parse_record(rec(bucket="medianimbus-output"), input_bucket=BUCKET) == "ignored_other_bucket"
    assert intake.parse_record(rec(key="published/x/master.m3u8"), input_bucket=BUCKET) == "ignored_not_input_prefix"
    assert intake.parse_record(rec(key="input/../secrets"), input_bucket=BUCKET) == "ignored_not_input_prefix"


@pytest.mark.parametrize(
    "bad",
    ["string", {"eventSource": "aws:sqs"}, {"eventSource": "aws:s3"}, {"eventSource": "aws:s3", "eventName": "x", "s3": {}}],
)
def test_malformed_records_raise(bad):
    with pytest.raises(intake.Malformed):
        intake.parse_record(bad, input_bucket=BUCKET)


def test_missing_version_is_malformed():
    r = rec()
    del r["s3"]["object"]["versionId"]
    with pytest.raises(intake.Malformed, match="versioned"):
        intake.parse_record(r, input_bucket=BUCKET)


def test_dedupe_key_depends_on_version():
    a = intake.parse_record(rec(version="1"), input_bucket=BUCKET)
    b = intake.parse_record(rec(version="2"), input_bucket=BUCKET)
    assert intake.dedupe_key(a) != intake.dedupe_key(b)
    assert intake.dedupe_key(a) == intake.dedupe_key(intake.parse_record(rec(version="1"), input_bucket=BUCKET))


def _uploaded(svc, oid, commit: bool):
    data = b"x" * 100
    import hashlib

    up = svc.create_upload(oid, filename="a.mp4", size=100, sha256=hashlib.sha256(data).hexdigest())
    ver = svc.put_content(oid, up["upload_id"], [data])
    job = svc.commit(oid, up["upload_id"], ver["version_id"]) if commit else None
    key = svc.store.one("SELECT blob_key FROM upload_versions WHERE upload_id=?", (up["upload_id"],))["blob_key"]
    return key, job


def test_ingest_outcomes(svc, owner):
    oid, _ = owner
    key_uncommitted, _ = _uploaded(svc, oid, commit=False)
    key_committed, job = _uploaded(svc, oid, commit=True)
    out = svc.ingest_events([
        rec(key=key_uncommitted), rec(key=key_committed), rec(key=key_committed), rec(key="input/unknown/object"),
        {"eventSource": "nope"}, rec(name="ObjectRemoved:Delete"),
    ])
    assert [o["outcome"] for o in out] == [
        "ignored_not_committed", "matched_committed_job", "duplicate", "ignored_unknown_object", "quarantined", "ignored"]
    assert out[1]["job_id"] == job["job_id"]
    stats = intake.intake_stats(svc.store)
    assert stats["quarantined"] == 1
    assert stats["by_outcome"]["matched_committed_job"]["notifications"] == 2
    # Events never create jobs or intents by themselves.
    assert svc.store.one("SELECT COUNT(*) AS n FROM jobs")["n"] == 1


def test_sqs_batch_handler(svc, owner):
    oid, _ = owner
    key, _ = _uploaded(svc, oid, commit=True)
    event = {"Records": [
        {"messageId": "m1", "body": json.dumps({"Records": [rec(key=key)]})},
        {"messageId": "m2", "body": json.dumps({"Event": "s3:TestEvent"})},
        {"messageId": "m3", "body": "{not json"},
    ]}
    assert intake.handle_sqs_batch(svc.store, event, input_bucket=BUCKET) == {"batchItemFailures": []}
    assert svc.store.one("SELECT COUNT(*) AS n FROM quarantine")["n"] == 1


def test_sqs_batch_reports_only_transient_failures(svc, monkeypatch):
    import sqlite3

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(intake, "ingest", boom)
    event = {"Records": [{"messageId": "m1", "body": json.dumps({"Records": [rec()]})}]}
    assert intake.handle_sqs_batch(svc.store, event, input_bucket=BUCKET) == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_quarantine_excerpt_is_bounded(svc):
    svc.ingest_events([{"eventSource": "x", "junk": "y" * 10_000}])
    row = svc.store.one("SELECT excerpt FROM quarantine")
    assert len(row["excerpt"]) <= intake.MAX_EXCERPT + 10
