"""Event intake (MN-C003): S3-style object notifications are hints, never the source of truth.

Commit already writes the job and its outbox intent in one transaction, so an
event can only *confirm* or *recover* work, never create a second logical job.
Each record is validated (event source and type, bucket, input prefix, URL-decoded
key, version id), deduplicated by ``(bucket, key, version)`` and matched to the
committed source version. Malformed records are quarantined with a bounded excerpt.

``handle_sqs_batch`` mirrors the Lambda partial-batch contract: it returns only the
message ids that failed for a transient reason, so SQS redelivers just those.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass

from .domain.errors import MediaNimbusError
from .store import Store

MAX_EXCERPT = 300


@dataclass(frozen=True)
class ObjectRef:
    bucket: str
    key: str
    version_id: str
    sequencer: str | None
    event_name: str


class Malformed(ValueError):
    pass


def parse_record(record: dict, *, input_bucket: str, input_prefix: str = "input/") -> ObjectRef | str:
    """Return an ObjectRef, or a string reason when the record is valid but irrelevant."""
    if not isinstance(record, dict):
        raise Malformed("record is not an object")
    if record.get("eventSource") != "aws:s3":
        raise Malformed("eventSource is not aws:s3")
    name = record.get("eventName")
    if not isinstance(name, str):
        raise Malformed("eventName missing")
    try:
        s3 = record["s3"]
        bucket = s3["bucket"]["name"]
        raw_key = s3["object"]["key"]
    except (KeyError, TypeError) as e:
        raise Malformed("s3.bucket.name or s3.object.key missing") from e
    if not name.startswith("ObjectCreated:"):
        return f"ignored_event_type:{name}"
    if bucket != input_bucket:
        return "ignored_other_bucket"  # e.g. the output bucket: it must never trigger processing
    key = urllib.parse.unquote_plus(raw_key)  # S3 event keys are URL-encoded, spaces as '+'
    if not key.startswith(input_prefix) or ".." in key.split("/"):
        return "ignored_not_input_prefix"
    version = s3["object"].get("versionId")
    if not version:
        raise Malformed("versionId missing: the input bucket must be versioned")
    return ObjectRef(bucket, key, str(version), s3["object"].get("sequencer"), name)


def dedupe_key(ref: ObjectRef) -> str:
    return hashlib.sha256(f"{ref.bucket}\n{ref.key}\n{ref.version_id}".encode()).hexdigest()


def _quarantine(c: sqlite3.Connection, reason: str, record: object) -> None:
    excerpt = json.dumps(record, default=str)[:MAX_EXCERPT]
    c.execute("INSERT INTO quarantine(received_at, reason, excerpt) VALUES(?,?,?)", (time.time(), reason[:200], excerpt))


def ingest(store: Store, records: list, *, input_bucket: str) -> list[dict]:
    """Process notification records. Returns one outcome per record."""
    results: list[dict] = []
    for rec in records:
        now = time.time()
        with store.tx() as c:
            try:
                ref = parse_record(rec, input_bucket=input_bucket)
            except Malformed as e:
                _quarantine(c, str(e), rec)
                results.append({"outcome": "quarantined", "reason": str(e)})
                continue
            if isinstance(ref, str):
                results.append({"outcome": "ignored", "reason": ref})
                continue
            dk = dedupe_key(ref)
            seen = c.execute("SELECT * FROM intake_events WHERE dedupe_key=?", (dk,)).fetchone()
            if seen is not None:
                c.execute("UPDATE intake_events SET seen_count=seen_count+1, last_seen=? WHERE dedupe_key=?", (now, dk))
                results.append({"outcome": "duplicate", "job_id": seen["job_id"], "first_outcome": seen["outcome"]})
                continue
            ver = c.execute(
                "SELECT v.*, u.state AS upload_state FROM upload_versions v JOIN uploads u ON u.id=v.upload_id "
                "WHERE v.blob_key=?",
                (ref.key,),
            ).fetchone()
            job = None
            if ver is None:
                outcome = "ignored_unknown_object"
            elif ver["upload_state"] != "COMMITTED":
                outcome = "ignored_not_committed"  # uncommitted bytes never start work
            else:
                job = c.execute(
                    "SELECT id, state FROM jobs WHERE upload_id=? AND source_version=?", (ver["upload_id"], ver["version_id"])
                ).fetchone()
                outcome = "matched_committed_job" if job else "committed_without_job"
            c.execute(
                "INSERT INTO intake_events(dedupe_key, bucket, object_key, version_id, sequencer, event_name, outcome, job_id, "
                "first_seen, last_seen, seen_count) VALUES(?,?,?,?,?,?,?,?,?,?,1)",
                (dk, ref.bucket, ref.key, ref.version_id, ref.sequencer, ref.event_name, outcome,
                 job["id"] if job else None, now, now),
            )
            results.append({"outcome": outcome, "job_id": job["id"] if job else None})
    return results


def handle_sqs_batch(store: Store, event: dict, *, input_bucket: str) -> dict:
    """Lambda-style SQS handler: ``{"batchItemFailures": [{"itemIdentifier": id}]}``."""
    failures = []
    for msg in event.get("Records", []):
        mid = msg.get("messageId", "")
        try:
            body = json.loads(msg.get("body") or "{}")
            if body.get("Event") == "s3:TestEvent":
                continue
            ingest(store, body.get("Records", []), input_bucket=input_bucket)
        except json.JSONDecodeError:
            with store.tx() as c:
                _quarantine(c, "body is not JSON", msg.get("body", "")[:MAX_EXCERPT])
        except (sqlite3.OperationalError, MediaNimbusError):
            failures.append({"itemIdentifier": mid})  # transient: let SQS redeliver this one only
    return {"batchItemFailures": failures}


def s3_event(bucket: str, key: str, version_id: str, *, event_name: str = "ObjectCreated:Put",
             sequencer: str = "0055AED6DCD90281E5", size: int = 0) -> dict:
    """Build a notification record in the S3 shape (used by tests, demo and experiments)."""
    return {
        "eventVersion": "2.1",
        "eventSource": "aws:s3",
        "awsRegion": "us-east-1",
        "eventName": event_name,
        "s3": {
            "s3SchemaVersion": "1.0",
            "bucket": {"name": bucket},
            "object": {"key": urllib.parse.quote_plus(key, safe="/"), "versionId": version_id, "sequencer": sequencer,
                       "size": size},
        },
    }


def intake_stats(store: Store) -> dict:
    rows = store.query("SELECT outcome, COUNT(*) n, SUM(seen_count) seen FROM intake_events GROUP BY outcome")
    q = store.one("SELECT COUNT(*) n FROM quarantine")
    return {"by_outcome": {r["outcome"]: {"objects": r["n"], "notifications": r["seen"]} for r in rows},
            "quarantined": q["n"] if q else 0}
