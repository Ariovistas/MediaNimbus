"""SQLite state store (local stand-in for the DynamoDB tables in plan S04 / DATA).

Rules the rest of the code relies on:
- Every job state change bumps ``revision`` and appends an event in ONE transaction.
- Writes from a worker carry the attempt number and fence token; if the attempt
  was superseded, cancelled or lost its lease the write is refused (FencedOut).
- The published pointer only ever moves inside a transaction that also moves the
  job to READY, so "pointer exists iff validated bundle visible and job ready".
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from .domain.errors import Conflict, FencedOut, NotFound, PreconditionFailed
from .domain.states import JobState, check_transition

SCHEMA_VERSION = 3

# Version 1: the beta schema. Later versions are applied by MIGRATIONS, in order,
# each in its own transaction, so an existing beta database upgrades in place.
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS owners (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL DEFAULT 'owner', created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS uploads (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES owners(id),
  filename TEXT NOT NULL, expected_size INTEGER NOT NULL, expected_sha256 TEXT NOT NULL,
  profile TEXT NOT NULL, options_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL, idempotency_key TEXT, request_digest TEXT NOT NULL,
  expires_at REAL NOT NULL, created_at REAL NOT NULL,
  UNIQUE(owner_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS upload_versions (
  upload_id TEXT NOT NULL REFERENCES uploads(id), version_id TEXT NOT NULL,
  sha256 TEXT NOT NULL, size INTEGER NOT NULL, blob_key TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY (upload_id, version_id)
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES owners(id),
  upload_id TEXT NOT NULL, source_version TEXT NOT NULL, source_sha256 TEXT NOT NULL,
  source_key TEXT NOT NULL, source_size INTEGER NOT NULL, filename TEXT NOT NULL,
  profile TEXT NOT NULL, options_json TEXT NOT NULL DEFAULT '{}',
  probe_json TEXT, recipe_json TEXT, recipe_hash TEXT,
  state TEXT NOT NULL, revision INTEGER NOT NULL, attempt INTEGER NOT NULL,
  max_attempts INTEGER NOT NULL, warnings_json TEXT NOT NULL DEFAULT '[]',
  error_code TEXT, error_detail TEXT,
  estimate_json TEXT, reserved TEXT NOT NULL DEFAULT '0', measured TEXT NOT NULL DEFAULT '0',
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE(upload_id, source_version)
);
CREATE INDEX IF NOT EXISTS jobs_owner ON jobs(owner_id, created_at);
CREATE TABLE IF NOT EXISTS attempts (
  job_id TEXT NOT NULL REFERENCES jobs(id), n INTEGER NOT NULL, fence TEXT NOT NULL,
  worker_id TEXT NOT NULL, state TEXT NOT NULL, lease_expires REAL NOT NULL,
  started_at REAL NOT NULL, ended_at REAL, receipts_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (job_id, n)
);
CREATE TABLE IF NOT EXISTS events (
  job_id TEXT NOT NULL REFERENCES jobs(id), revision INTEGER NOT NULL, at REAL NOT NULL,
  actor TEXT NOT NULL, from_state TEXT, to_state TEXT NOT NULL, detail_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (job_id, revision)
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, attempt INTEGER NOT NULL,
  intent TEXT NOT NULL, status TEXT NOT NULL, next_due REAL NOT NULL,
  claimed_by TEXT, claimed_until REAL,
  UNIQUE(job_id, attempt, intent)
);
CREATE TABLE IF NOT EXISTS artifacts (
  job_id TEXT NOT NULL, manifest_hash TEXT NOT NULL, bundle_key TEXT NOT NULL,
  files_json TEXT NOT NULL, attempt INTEGER NOT NULL, recipe_hash TEXT NOT NULL,
  created_at REAL NOT NULL, PRIMARY KEY (job_id, manifest_hash)
);
CREATE TABLE IF NOT EXISTS published (
  job_id TEXT PRIMARY KEY, manifest_hash TEXT NOT NULL, attempt INTEGER NOT NULL, published_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS captions (
  job_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, cues_json TEXT NOT NULL,
  source TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS budget (
  env TEXT PRIMARY KEY, cap TEXT NOT NULL, reserved TEXT NOT NULL, measured TEXT NOT NULL,
  admitted_jobs INTEGER NOT NULL, max_jobs INTEGER NOT NULL, rate_card_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tombstones (
  job_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, deleted_at REAL NOT NULL, receipts_json TEXT NOT NULL
);
"""


MIGRATIONS: dict[int, str] = {
    2: """
CREATE TABLE IF NOT EXISTS identities (
  issuer TEXT NOT NULL, subject TEXT NOT NULL, owner_id TEXT NOT NULL REFERENCES owners(id),
  created_at REAL NOT NULL, PRIMARY KEY (issuer, subject)
);
ALTER TABLE owners ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS intake_events (
  dedupe_key TEXT PRIMARY KEY, bucket TEXT NOT NULL, object_key TEXT NOT NULL, version_id TEXT NOT NULL,
  sequencer TEXT, event_name TEXT NOT NULL, outcome TEXT NOT NULL, job_id TEXT,
  first_seen REAL NOT NULL, last_seen REAL NOT NULL, seen_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS quarantine (
  id INTEGER PRIMARY KEY AUTOINCREMENT, received_at REAL NOT NULL, reason TEXT NOT NULL, excerpt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS executions (
  name TEXT PRIMARY KEY, job_id TEXT NOT NULL, attempt INTEGER NOT NULL, input_hash TEXT NOT NULL,
  arn TEXT NOT NULL, status TEXT NOT NULL, started_at REAL NOT NULL, closed_at REAL
);
ALTER TABLE outbox ADD COLUMN execution_name TEXT;
ALTER TABLE outbox ADD COLUMN created_at REAL;
CREATE TABLE IF NOT EXISTS caption_revisions (
  job_id TEXT NOT NULL, revision INTEGER NOT NULL, cues_json TEXT NOT NULL, content_hash TEXT NOT NULL,
  source TEXT NOT NULL, actor TEXT NOT NULL, review_status TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY (job_id, revision)
);
ALTER TABLE captions ADD COLUMN review_status TEXT NOT NULL DEFAULT 'machine_generated';
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, env TEXT NOT NULL, job_id TEXT, kind TEXT NOT NULL,
  amount TEXT NOT NULL, rate_card_hash TEXT NOT NULL, at REAL NOT NULL, note TEXT
);
CREATE INDEX IF NOT EXISTS ledger_job ON ledger(job_id);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, trace_id TEXT, actor TEXT NOT NULL,
  action TEXT NOT NULL, target TEXT, result TEXT NOT NULL, reason TEXT
);
CREATE INDEX IF NOT EXISTS audit_at ON audit(at);
ALTER TABLE jobs ADD COLUMN trace_id TEXT;
ALTER TABLE budget ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0
""",
    3: """
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(status, next_due);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, updated_at);
CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
ALTER TABLE upload_versions ADD COLUMN provider_version TEXT;
ALTER TABLE upload_versions ADD COLUMN backend TEXT NOT NULL DEFAULT 'fs'
""",
}


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def _now() -> float:
    return time.time()


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', '1')")
        self.migrate()

    def schema_version(self) -> int:
        row = self.one("SELECT value FROM meta WHERE key='schema_version'")
        return int(row["value"]) if row else 0

    def migrate(self) -> list[int]:
        """Apply pending migrations in order. Returns the versions applied."""
        applied = []
        for version in sorted(MIGRATIONS):
            with self.tx() as c:
                cur = int(c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
                if cur >= version:
                    continue
                for stmt in [x.strip() for x in MIGRATIONS[version].split(";") if x.strip()]:
                    c.execute(stmt)
                c.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(version),))
                applied.append(version)
        return applied

    # -- plumbing -----------------------------------------------------------------
    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE transaction: one writer at a time, all-or-nothing."""
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            else:
                c.execute("COMMIT")

    def query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.connect() as c:
            return list(c.execute(sql, args))

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        rows = self.query(sql, args)
        return rows[0] if rows else None

    # -- owners -------------------------------------------------------------------
    def add_owner(self, owner_id: str, name: str, token_hash: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO owners(id, name, token_hash, created_at) VALUES(?,?,?,?)",
                (owner_id, name, token_hash, _now()),
            )

    def owner_by_token_hash(self, token_hash: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM owners WHERE token_hash=?", (token_hash,))

    # -- jobs ---------------------------------------------------------------------
    def get_job(self, job_id: str, owner_id: str | None = None) -> sqlite3.Row:
        row = self.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if row is None or (owner_id is not None and row["owner_id"] != owner_id):
            raise NotFound("job not found")
        return row

    def append_event(
        self, c: sqlite3.Connection, job_id: str, revision: int, actor: str, from_state: str | None,
        to_state: str, detail: dict | None = None,
    ) -> None:
        c.execute(
            "INSERT INTO events(job_id, revision, at, actor, from_state, to_state, detail_json) VALUES(?,?,?,?,?,?,?)",
            (job_id, revision, _now(), actor, from_state, to_state, json.dumps(detail or {}, sort_keys=True)),
        )

    def check_fence(self, c: sqlite3.Connection, job_id: str, attempt: int, fence: str) -> sqlite3.Row:
        job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        att = c.execute("SELECT * FROM attempts WHERE job_id=? AND n=?", (job_id, attempt)).fetchone()
        if job is None or att is None:
            raise FencedOut("attempt does not exist")
        if job["attempt"] != attempt or att["fence"] != fence:
            raise FencedOut(f"attempt {attempt} was superseded by attempt {job['attempt']}")
        if att["state"] != "RUNNING":
            raise FencedOut(f"attempt {attempt} is {att['state']}")
        if att["lease_expires"] < _now():
            raise FencedOut(f"attempt {attempt} lease expired")
        return job

    def transition(
        self,
        c: sqlite3.Connection,
        job_id: str,
        target: JobState,
        *,
        actor: str,
        expected_revision: int | None = None,
        fence: tuple[int, str] | None = None,
        detail: dict | None = None,
        **fields: Any,
    ) -> int:
        """Move a job to ``target`` inside the caller's transaction. Returns the new revision."""
        if fence is not None:
            job = self.check_fence(c, job_id, *fence)
        else:
            job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise NotFound("job not found")
        if expected_revision is not None and job["revision"] != expected_revision:
            raise PreconditionFailed(
                f"job is at revision {job['revision']}, not {expected_revision}", code="stale_revision"
            )
        check_transition(job["state"], target)
        rev = job["revision"] + 1
        sets = ["state=?", "revision=?", "updated_at=?"] + [f"{k}=?" for k in fields]
        c.execute(
            f"UPDATE jobs SET {', '.join(sets)} WHERE id=? AND revision=?",
            (target.value, rev, _now(), *fields.values(), job_id, job["revision"]),
        )
        self.append_event(c, job_id, rev, actor, job["state"], target.value, detail)
        return rev

    def update_job_fields(self, c: sqlite3.Connection, job_id: str, fence: tuple[int, str], **fields: Any) -> None:
        """Non-state write by a worker (e.g. probe result); still fenced."""
        self.check_fence(c, job_id, *fence)
        sets = ", ".join(f"{k}=?" for k in fields)
        c.execute(f"UPDATE jobs SET {sets}, updated_at=? WHERE id=?", (*fields.values(), _now(), job_id))

    def add_warning(self, c: sqlite3.Connection, job_id: str, warning: str) -> None:
        row = c.execute("SELECT warnings_json FROM jobs WHERE id=?", (job_id,)).fetchone()
        warnings = json.loads(row["warnings_json"])
        if warning not in warnings:
            warnings.append(warning)
        c.execute("UPDATE jobs SET warnings_json=? WHERE id=?", (json.dumps(warnings), job_id))

    def events(self, job_id: str) -> list[dict]:
        return [
            {
                "revision": r["revision"],
                "at": r["at"],
                "actor": r["actor"],
                "from": r["from_state"],
                "to": r["to_state"],
                "detail": json.loads(r["detail_json"]),
            }
            for r in self.query("SELECT * FROM events WHERE job_id=? ORDER BY revision", (job_id,))
        ]

    # -- outbox and attempts --------------------------------------------------------
    def enqueue(self, c: sqlite3.Connection, job_id: str, attempt: int, intent: str = "process") -> None:
        c.execute(
            "INSERT OR IGNORE INTO outbox(job_id, attempt, intent, status, next_due, created_at) VALUES(?,?,?,?,?,?)",
            (job_id, attempt, intent, "PENDING", _now(), _now()),
        )

    def claim_next(self, worker_id: str, lease_seconds: float, max_concurrent: int) -> tuple[str, int, str] | None:
        """Claim the next due outbox item and open a fenced attempt for it.

        Returns (job_id, attempt, fence) or None. Respects the concurrency cap.
        """
        now = _now()
        with self.tx() as c:
            running = c.execute(
                "SELECT COUNT(*) FROM attempts WHERE state='RUNNING' AND lease_expires>=?", (now,)
            ).fetchone()[0]
            if running >= max_concurrent:
                return None
            row = c.execute(
                "SELECT * FROM outbox WHERE intent='process' AND status IN ('PENDING','DISPATCHED') AND next_due<=? "
                "ORDER BY id LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            job = c.execute("SELECT * FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
            if job is None or job["state"] != JobState.QUEUED.value or job["attempt"] != row["attempt"]:
                # Stale intent (cancelled, deleted or superseded): settle it, never run it.
                c.execute("UPDATE outbox SET status='SKIPPED' WHERE id=?", (row["id"],))
                return None
            fence = secrets.token_hex(8)
            c.execute(
                "UPDATE outbox SET status='CLAIMED', claimed_by=?, claimed_until=? WHERE id=?",
                (worker_id, now + lease_seconds, row["id"]),
            )
            c.execute(
                "INSERT INTO attempts(job_id, n, fence, worker_id, state, lease_expires, started_at) VALUES(?,?,?,?,?,?,?)",
                (job["id"], job["attempt"], fence, worker_id, "RUNNING", now + lease_seconds, now),
            )
            self._ensure_execution(c, job, now)
            return job["id"], job["attempt"], fence

    def _ensure_execution(self, c: sqlite3.Connection, job: sqlite3.Row, now: float) -> None:
        """Every attempt runs under exactly one named execution (created here if no dispatcher ran)."""
        from .domain.workflow import (
            execution_arn,
            execution_input,
            execution_name,
            input_hash,
        )

        name = execution_name(job["id"], job["attempt"])
        canonical = execution_input(job_id=job["id"], owner_id=job["owner_id"], attempt=job["attempt"],
                                    source_version=job["source_version"], source_sha256=job["source_sha256"],
                                    profile=job["profile"])
        c.execute(
            "INSERT OR IGNORE INTO executions(name, job_id, attempt, input_hash, arn, status, started_at) VALUES(?,?,?,?,?,?,?)",
            (name, job["id"], job["attempt"], input_hash(canonical), execution_arn(name), "RUNNING", now),
        )
        c.execute("UPDATE executions SET status='RUNNING' WHERE name=?", (name,))
        c.execute("UPDATE outbox SET execution_name=? WHERE job_id=? AND attempt=? AND intent='process'",
                  (name, job["id"], job["attempt"]))

    def heartbeat(self, job_id: str, attempt: int, fence: str, lease_seconds: float) -> str:
        """Extend the lease. Returns the job state so the worker can notice cancellation."""
        with self.tx() as c:
            job = self.check_fence(c, job_id, attempt, fence)
            c.execute(
                "UPDATE attempts SET lease_expires=? WHERE job_id=? AND n=?", (_now() + lease_seconds, job_id, attempt)
            )
            return job["state"]

    def finish_attempt(self, c: sqlite3.Connection, job_id: str, attempt: int, state: str, receipts: dict | None = None) -> None:
        c.execute(
            "UPDATE attempts SET state=?, ended_at=?, receipts_json=? WHERE job_id=? AND n=?",
            (state, _now(), json.dumps(receipts or {}, sort_keys=True), job_id, attempt),
        )
        c.execute("UPDATE outbox SET status='DONE' WHERE job_id=? AND attempt=? AND intent='process'", (job_id, attempt))
        status = {"SUCCEEDED": "SUCCEEDED", "FAILED": "FAILED", "CANCELED": "ABORTED", "LOST": "TIMED_OUT"}.get(state, state)
        c.execute(
            "UPDATE executions SET status=?, closed_at=? WHERE job_id=? AND attempt=?", (status, _now(), job_id, attempt)
        )

    def attempts(self, job_id: str) -> list[dict]:
        return [
            {
                "n": r["n"],
                "worker_id": r["worker_id"],
                "state": r["state"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "receipts": json.loads(r["receipts_json"]),
            }
            for r in self.query("SELECT * FROM attempts WHERE job_id=? ORDER BY n", (job_id,))
        ]

    def expired_attempts(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM attempts WHERE state='RUNNING' AND lease_expires<?", (_now(),))

    # -- budget -------------------------------------------------------------------
    def ensure_budget(self, cap: Decimal, max_jobs: int, rate_card_hash: str, env: str = "local") -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO budget(env, cap, reserved, measured, admitted_jobs, max_jobs, rate_card_hash) "
                "VALUES(?,?,?,?,?,?,?)",
                (env, str(cap), "0", "0", 0, max_jobs, rate_card_hash),
            )

    def budget(self, env: str = "local") -> dict:
        r = self.one("SELECT * FROM budget WHERE env=?", (env,))
        if r is None:
            raise Conflict("budget not initialised")
        return {
            "env": r["env"],
            "cap": Decimal(r["cap"]),
            "reserved": Decimal(r["reserved"]),
            "measured": Decimal(r["measured"]),
            "admitted_jobs": r["admitted_jobs"],
            "max_jobs": r["max_jobs"],
            "rate_card_hash": r["rate_card_hash"],
        }


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
