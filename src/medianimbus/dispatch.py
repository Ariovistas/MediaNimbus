"""Durable dispatch and reconciliation (MN-C003, MN-C004).

``LocalWorkflowEngine`` gives the local profile the semantics of Step Functions
``StartExecution`` that the design depends on:

* same name + same input while running -> the existing execution (idempotent);
* same name + different input, or a name that is already closed ->
  ``ExecutionAlreadyExists`` (never a blind second execution).

``Dispatcher`` moves due outbox intents to a started execution. If the
StartExecution response is lost (fault ``lost_start_response``) the outbox row
stays PENDING; the next pass starts the same name again and adopts the existing
execution. ``reconcile`` repairs the other ways a committed job can be stranded.
"""

from __future__ import annotations

import time

from .domain.errors import Conflict
from .domain.states import JobState
from .domain.workflow import execution_arn, execution_input, execution_name, input_hash
from .store import Store


class ExecutionAlreadyExists(Conflict):
    code = "execution_already_exists"


class StartResponseLost(RuntimeError):
    """Simulates a network failure after the provider accepted the request."""


class LocalWorkflowEngine:
    def __init__(self, store: Store):
        self.store = store

    def start_execution(self, name: str, canonical_input: str, *, job_id: str, attempt: int) -> str:
        h = input_hash(canonical_input)
        with self.store.tx() as c:
            row = c.execute("SELECT * FROM executions WHERE name=?", (name,)).fetchone()
            if row is not None:
                if row["input_hash"] != h:
                    raise ExecutionAlreadyExists(f"execution {name} exists with a different input")
                if row["status"] not in ("STARTED", "RUNNING"):
                    raise ExecutionAlreadyExists(f"execution {name} is already {row['status']}")
                return row["arn"]
            arn = execution_arn(name)
            c.execute(
                "INSERT INTO executions(name, job_id, attempt, input_hash, arn, status, started_at) VALUES(?,?,?,?,?,?,?)",
                (name, job_id, attempt, h, arn, "STARTED", time.time()),
            )
            return arn

    def describe(self, name: str) -> dict | None:
        row = self.store.one("SELECT * FROM executions WHERE name=?", (name,))
        return dict(row) if row else None


class Dispatcher:
    def __init__(self, store: Store, engine: LocalWorkflowEngine | None = None):
        self.store = store
        self.engine = engine or LocalWorkflowEngine(store)

    def dispatch_due(self, *, fault: str | None = None, limit: int = 50) -> list[dict]:
        actions = []
        rows = self.store.query(
            "SELECT o.*, j.owner_id, j.source_version, j.source_sha256, j.profile, j.state, j.attempt AS job_attempt "
            "FROM outbox o JOIN jobs j ON j.id=o.job_id "
            "WHERE o.intent='process' AND o.status='PENDING' AND o.next_due<=? ORDER BY o.id LIMIT ?",
            (time.time(), limit),
        )
        for row in rows:
            if row["state"] != JobState.QUEUED.value or row["job_attempt"] != row["attempt"]:
                with self.store.tx() as c:
                    c.execute("UPDATE outbox SET status='SKIPPED' WHERE id=? AND status='PENDING'", (row["id"],))
                actions.append({"job_id": row["job_id"], "action": "skipped_stale_intent"})
                continue
            name = execution_name(row["job_id"], row["attempt"])
            canonical = execution_input(job_id=row["job_id"], owner_id=row["owner_id"], attempt=row["attempt"],
                                        source_version=row["source_version"], source_sha256=row["source_sha256"],
                                        profile=row["profile"])
            try:
                arn = self.engine.start_execution(name, canonical, job_id=row["job_id"], attempt=row["attempt"])
                if fault == "lost_start_response":
                    raise StartResponseLost(name)
            except StartResponseLost:
                actions.append({"job_id": row["job_id"], "action": "start_response_lost", "execution": name})
                continue
            except ExecutionAlreadyExists as e:
                existing = self.engine.describe(name)
                if existing and existing["input_hash"] == input_hash(canonical):
                    arn = existing["arn"]  # closed with the same identity: adopt, never start a second one
                else:
                    with self.store.tx() as c:
                        c.execute("UPDATE outbox SET status='CONFLICT' WHERE id=?", (row["id"],))
                    actions.append({"job_id": row["job_id"], "action": "conflict", "detail": str(e)})
                    continue
            with self.store.tx() as c:
                c.execute(
                    "UPDATE outbox SET status='DISPATCHED', execution_name=? WHERE id=? AND status='PENDING'",
                    (name, row["id"]),
                )
            actions.append({"job_id": row["job_id"], "action": "dispatched", "execution": name, "arn": arn})
        return actions


def reconcile(store: Store, *, dispatcher: Dispatcher | None = None, stale_after_s: float = 60.0) -> list[dict]:
    """Repair stranded work (plan T03B): every QUEUED job must have a live intent and every
    DISPATCHED intent must name a known execution."""
    actions: list[dict] = []
    now = time.time()
    with store.tx() as c:
        stranded = c.execute(
            "SELECT j.id, j.attempt FROM jobs j WHERE j.state='QUEUED' AND NOT EXISTS ("
            "SELECT 1 FROM outbox o WHERE o.job_id=j.id AND o.attempt=j.attempt AND o.intent='process' "
            "AND o.status IN ('PENDING','DISPATCHED','CLAIMED'))"
        ).fetchall()
        for j in stranded:
            c.execute(
                "INSERT INTO outbox(job_id, attempt, intent, status, next_due, created_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(job_id, attempt, intent) DO UPDATE SET status='PENDING', next_due=excluded.next_due",
                (j["id"], j["attempt"], "process", "PENDING", now, now),
            )
            actions.append({"job_id": j["id"], "action": "re_enqueued_stranded_job", "attempt": j["attempt"]})
        lost = c.execute(
            "SELECT o.id, o.job_id, o.execution_name FROM outbox o LEFT JOIN executions e ON e.name=o.execution_name "
            "WHERE o.status='DISPATCHED' AND e.name IS NULL"
        ).fetchall()
        for o in lost:
            c.execute("UPDATE outbox SET status='PENDING', execution_name=NULL WHERE id=?", (o["id"],))
            actions.append({"job_id": o["job_id"], "action": "re_dispatch_unknown_execution"})
        claimed = c.execute(
            "SELECT o.id, o.job_id, o.attempt FROM outbox o WHERE o.status='CLAIMED' AND o.claimed_until<? AND NOT EXISTS ("
            "SELECT 1 FROM attempts a WHERE a.job_id=o.job_id AND a.n=o.attempt)",
            (now - stale_after_s,),
        ).fetchall()
        for o in claimed:
            c.execute("UPDATE outbox SET status='PENDING' WHERE id=?", (o["id"],))
            actions.append({"job_id": o["job_id"], "action": "released_orphan_claim"})
    if dispatcher is not None:
        actions += dispatcher.dispatch_due()
    return actions


def outbox_stats(store: Store) -> dict:
    rows = store.query("SELECT status, COUNT(*) n, MIN(COALESCE(created_at, next_due)) oldest FROM outbox GROUP BY status")
    now = time.time()
    return {r["status"]: {"count": r["n"], "oldest_age_s": round(now - r["oldest"], 1) if r["oldest"] else None}
            for r in rows}


def executions_for(store: Store, job_id: str) -> list[dict]:
    return [dict(r) for r in store.query("SELECT * FROM executions WHERE job_id=? ORDER BY attempt", (job_id,))]


__all__ = ["Dispatcher", "ExecutionAlreadyExists", "LocalWorkflowEngine", "outbox_stats", "reconcile"]
