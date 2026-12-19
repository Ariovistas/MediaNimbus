"""MN-C003/C004 durable dispatch: named executions, lost responses, reconciliation."""

import hashlib

import pytest

from medianimbus.dispatch import Dispatcher, ExecutionAlreadyExists, LocalWorkflowEngine, executions_for, outbox_stats
from medianimbus.domain.workflow import execution_input, execution_name, input_hash

DATA = b"dispatch test bytes" * 20


def _job(svc, oid):
    up = svc.create_upload(oid, filename="a.mp4", size=len(DATA), sha256=hashlib.sha256(DATA).hexdigest())
    ver = svc.put_content(oid, up["upload_id"], [DATA])
    return svc.commit(oid, up["upload_id"], ver["version_id"])["job_id"]


def test_execution_names_are_deterministic_and_bounded():
    a = execution_name("job_abc", 1)
    assert a == execution_name("job_abc", 1) and a != execution_name("job_abc", 2)
    assert len(a) <= 80 and a.startswith("MN-")
    i1 = execution_input(job_id="j", owner_id="o", attempt=1, source_version="v", source_sha256="s", profile="standard")
    i2 = execution_input(job_id="j", owner_id="o", attempt=1, source_version="v", source_sha256="s", profile="fixed360")
    assert input_hash(i1) != input_hash(i2)


def test_engine_start_execution_semantics(svc):
    eng = LocalWorkflowEngine(svc.store)
    arn = eng.start_execution("MN-x-1", '{"a":1}', job_id="j", attempt=1)
    assert eng.start_execution("MN-x-1", '{"a":1}', job_id="j", attempt=1) == arn  # idempotent while running
    with pytest.raises(ExecutionAlreadyExists):
        eng.start_execution("MN-x-1", '{"a":2}', job_id="j", attempt=1)  # same name, different input
    with svc.store.tx() as c:
        c.execute("UPDATE executions SET status='SUCCEEDED' WHERE name='MN-x-1'")
    with pytest.raises(ExecutionAlreadyExists):
        eng.start_execution("MN-x-1", '{"a":1}', job_id="j", attempt=1)  # closed names are never reused


def test_dispatch_lost_response_then_adopt(svc, owner):
    oid, _ = owner
    job = _job(svc, oid)
    d = Dispatcher(svc.store)
    first = d.dispatch_due(fault="lost_start_response")
    assert first[0]["action"] == "start_response_lost"
    assert svc.store.one("SELECT status FROM outbox WHERE job_id=?", (job,))["status"] == "PENDING"
    second = d.dispatch_due()
    assert second[0]["action"] == "dispatched"
    assert len(executions_for(svc.store, job)) == 1


def test_dispatch_adopts_closed_execution_with_same_input(svc, owner):
    oid, _ = owner
    job = _job(svc, oid)
    d = Dispatcher(svc.store)
    d.dispatch_due(fault="lost_start_response")
    with svc.store.tx() as c:
        c.execute("UPDATE executions SET status='SUCCEEDED' WHERE job_id=?", (job,))
    acts = d.dispatch_due()
    assert acts[0]["action"] == "dispatched"
    assert len(executions_for(svc.store, job)) == 1


def test_dispatch_conflict_on_different_input(svc, owner):
    oid, _ = owner
    job = _job(svc, oid)
    eng = LocalWorkflowEngine(svc.store)
    eng.start_execution(execution_name(job, 1), '{"something":"else"}', job_id=job, attempt=1)
    acts = Dispatcher(svc.store, eng).dispatch_due()
    assert acts[0]["action"] == "conflict"
    assert svc.store.one("SELECT status FROM outbox WHERE job_id=?", (job,))["status"] == "CONFLICT"


def test_stale_intent_is_skipped(svc, owner):
    oid, _ = owner
    job = _job(svc, oid)
    with svc.store.tx() as c:
        c.execute("UPDATE jobs SET state='CANCELED' WHERE id=?", (job,))
    acts = Dispatcher(svc.store).dispatch_due()
    assert acts[0]["action"] == "skipped_stale_intent"


def test_reconcile_repairs_three_kinds_of_strand(svc, owner):
    oid, _ = owner
    j1, j2 = _job(svc, oid), _job(svc, oid)
    svc.dispatch()
    with svc.store.tx() as c:
        c.execute("DELETE FROM outbox WHERE job_id=?", (j1,))  # stranded QUEUED job
        c.execute("DELETE FROM executions WHERE job_id=?", (j2,))  # dispatched to an execution that vanished
    acts = {a["action"] for a in svc.reconcile()}
    assert {"re_enqueued_stranded_job", "re_dispatch_unknown_execution"} <= acts
    assert svc.reconcile() == []  # repaired state is stable
    stats = outbox_stats(svc.store)
    assert stats["DISPATCHED"]["count"] == 2  # reconcile re-dispatches straight away
    assert all(len(executions_for(svc.store, j)) == 1 for j in (j1, j2))


def test_claim_records_the_execution(svc, owner):
    oid, _ = owner
    job = _job(svc, oid)
    claim = svc.store.claim_next("w1", 30, 2)
    assert claim[0] == job
    ex = executions_for(svc.store, job)
    assert ex[0]["status"] == "RUNNING"
    with svc.store.tx() as c:
        svc.store.finish_attempt(c, job, 1, "FAILED", {})
    assert executions_for(svc.store, job)[0]["status"] == "FAILED"


def test_cancel_before_start_aborts_execution(svc, owner):
    oid, _ = owner
    job = _job(svc, oid)
    svc.dispatch()
    svc.cancel(oid, job)
    assert executions_for(svc.store, job)[0]["status"] == "ABORTED"
