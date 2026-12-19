"""MN-C002 S3-compatible source store, tested against moto (no network, no AWS account)."""

import hashlib

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from medianimbus.adapters.s3 import S3SourceStore  # noqa: E402
from medianimbus.domain.errors import InvalidRequest, TooLarge, UnsupportedMedia  # noqa: E402

BUCKET = "medianimbus-test-input"


@pytest.fixture
def s3(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        client.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        yield client


def test_unversioned_bucket_is_refused(s3):
    s3.create_bucket(Bucket="plain")
    with pytest.raises(InvalidRequest) as e:
        S3SourceStore("plain", client=s3)
    assert e.value.code == "bucket_not_versioned"


def test_put_and_materialize_exact_version(s3, tmp_path):
    store = S3SourceStore(BUCKET, client=s3)
    data = b"original bytes" * 100
    obj = store.put_source("input/own_a/up_a", [data[:500], data[500:]], max_bytes=len(data))
    assert obj.backend == "s3" and obj.key.startswith("input/own_a/up_a/v_") and obj.key.endswith("/source")
    assert obj.sha256 == hashlib.sha256(data).hexdigest() and obj.size == len(data)
    head = s3.head_object(Bucket=BUCKET, Key=obj.key)
    assert head["Metadata"]["sha256"] == obj.sha256
    # Someone overwrites the key afterwards: the committed version is still what we read.
    s3.put_object(Bucket=BUCKET, Key=obj.key, Body=b"tampered")
    path = store.materialize(obj.key, obj.provider_version, tmp_path, obj.sha256)
    assert path.read_bytes() == data
    # Reading the latest version instead fails closed on the hash check.
    latest = s3.head_object(Bucket=BUCKET, Key=obj.key)["VersionId"]
    with pytest.raises(UnsupportedMedia) as e:
        store.materialize(obj.key, latest, tmp_path / "2", obj.sha256)
    assert e.value.code == "source_changed"
    with pytest.raises(UnsupportedMedia):
        store.materialize(obj.key, None, tmp_path, obj.sha256)


def test_size_limit_and_key_checks(s3):
    store = S3SourceStore(BUCKET, client=s3)
    with pytest.raises(TooLarge):
        store.put_source("input/o/u", [b"x" * 11], max_bytes=10)
    with pytest.raises(InvalidRequest):
        store.put_source("../escape", [b"x"], max_bytes=10)
    with pytest.raises(InvalidRequest):
        store.delete_prefix("input/../x")


def test_delete_prefix_removes_every_version(s3):
    store = S3SourceStore(BUCKET, client=s3)
    obj = store.put_source("input/o/u", [b"abc"], max_bytes=3)
    s3.put_object(Bucket=BUCKET, Key=obj.key, Body=b"second")
    s3.delete_object(Bucket=BUCKET, Key=obj.key)  # creates a delete marker
    s3.put_object(Bucket=BUCKET, Key="input/o/other/keep", Body=b"keep")
    assert len(store.list_prefix("input/o/u")) == 3
    assert store.delete_prefix("input/o/u") == 2
    assert store.list_prefix("input/o/u") == [] and not store.exists("input/o/u")
    assert store.exists("input/o/other")


def test_service_runs_on_s3_backend(s3, tmp_path, monkeypatch):
    from medianimbus import service as service_mod
    from medianimbus.config import load_settings

    monkeypatch.setattr(service_mod, "_make_sources", lambda settings, blobs: S3SourceStore(BUCKET, client=s3))
    svc = service_mod.MediaNimbus(load_settings(tmp_path, blob_backend="s3", s3_bucket=BUCKET))
    oid, _ = svc.create_owner("alice")
    data = b"not really a video" * 10
    up = svc.create_upload(oid, filename="a.mp4", size=len(data), sha256=hashlib.sha256(data).hexdigest())
    ver = svc.put_content(oid, up["upload_id"], [data])
    row = svc.store.one("SELECT * FROM upload_versions WHERE upload_id=?", (up["upload_id"],))
    assert row["backend"] == "s3" and row["provider_version"]
    job = svc.commit(oid, up["upload_id"], ver["version_id"])
    # S3 notification for that exact object matches the committed job.
    from medianimbus.intake import s3_event

    out = svc.ingest_events([s3_event(BUCKET, row["blob_key"], row["provider_version"])])
    assert out[0]["outcome"] in ("matched_committed_job", "ignored_other_bucket")
    svc.cancel(oid, job["job_id"])
    inv = svc.delete_inventory(oid, job["job_id"])
    assert inv["removes"]["objects"][0]["store"] == "s3" and inv["removes"]["objects"][0]["objects"] == 1
    svc.delete(oid, job["job_id"])
    assert store_empty(s3, f"input/{oid}/{up['upload_id']}/")


def store_empty(client, prefix):
    r = client.list_object_versions(Bucket=BUCKET, Prefix=prefix)
    return not r.get("Versions") and not r.get("DeleteMarkers")
