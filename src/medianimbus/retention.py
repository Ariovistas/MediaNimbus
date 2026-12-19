"""Retention and cleanup (MN-C017).

``sweep`` applies the retention policy in ``Settings`` and is safe to run at any
time and as often as you like (every action is idempotent):

* upload sessions that expired before commit: their bytes are removed;
* staging left behind by attempts that are no longer running;
* published outputs older than ``retain_outputs_s`` (``0`` keeps them forever):
  the job goes through the normal verified delete, so a tombstone and receipt remain;
* deletes that stopped half way (``DELETE_PENDING``) are finished;
* audit records older than ``retain_audit_s`` and old intake dedupe rows are pruned.

``dry_run=True`` lists the same actions without changing anything.
"""

from __future__ import annotations

import time

from .domain.errors import MediaNimbusError
from .domain.states import JobState


def sweep(svc, *, now: float | None = None, dry_run: bool = False) -> dict:
    now = time.time() if now is None else now
    s = svc.settings
    actions: list[dict] = []

    # 1. Expired upload sessions (never committed).
    for up in svc.store.query("SELECT * FROM uploads WHERE state='PENDING' AND expires_at<?", (now,)):
        prefix = f"input/{up['owner_id']}/{up['id']}"
        actions.append({"action": "expire_upload", "upload_id": up["id"]})
        if not dry_run:
            svc.sources.delete_prefix(prefix)
            with svc.store.tx() as c:
                c.execute("UPDATE uploads SET state='EXPIRED' WHERE id=? AND state='PENDING'", (up["id"],))
                svc.audit("retention", "upload.expire", up["id"], "ok", c=c)

    # 2. Staging that no running attempt owns.
    root = svc.blobs.path("staging") if svc.blobs.exists("staging") else None
    if root is not None:
        for job_dir in root.iterdir():
            for att_dir in job_dir.iterdir():
                n = att_dir.name.lstrip("a")
                running = svc.store.one("SELECT 1 FROM attempts WHERE job_id=? AND n=? AND state='RUNNING'",
                                        (job_dir.name, int(n) if n.isdigit() else -1))
                age = now - att_dir.stat().st_mtime
                if running is None and age > s.retain_staging_s:
                    actions.append({"action": "remove_staging", "job_id": job_dir.name, "attempt": att_dir.name})
                    if not dry_run:
                        svc.blobs.delete_prefix(f"staging/{job_dir.name}/{att_dir.name}")

    # 3. Published outputs past their retention.
    if s.retain_outputs_s > 0:
        old = svc.store.query(
            "SELECT j.id, j.owner_id FROM jobs j JOIN published p ON p.job_id=j.id WHERE p.published_at<? AND j.state IN (?,?)",
            (now - s.retain_outputs_s, JobState.READY.value, JobState.READY_WITH_WARNINGS.value),
        )
        for j in old:
            actions.append({"action": "expire_outputs", "job_id": j["id"]})
            if not dry_run:
                try:
                    svc.delete(j["owner_id"], j["id"], actor="retention")
                except MediaNimbusError as e:
                    actions[-1]["error"] = e.code

    # 4. Deletes that stopped half way.
    for j in svc.store.query("SELECT id, owner_id FROM jobs WHERE state=?", (JobState.DELETE_PENDING.value,)):
        actions.append({"action": "resume_delete", "job_id": j["id"]})
        if not dry_run:
            try:
                svc.delete(j["owner_id"], j["id"], actor="retention")
            except MediaNimbusError as e:
                actions[-1]["error"] = e.code

    # 5. Audit and intake bookkeeping.
    n_audit = svc.store.one("SELECT COUNT(*) AS n FROM audit WHERE at<?", (now - s.retain_audit_s,))["n"]
    n_intake = svc.store.one("SELECT COUNT(*) AS n FROM intake_events WHERE last_seen<?", (now - s.retain_audit_s,))["n"]
    if n_audit:
        actions.append({"action": "prune_audit", "records": n_audit})
    if n_intake:
        actions.append({"action": "prune_intake_dedupe", "records": n_intake})
    if not dry_run and (n_audit or n_intake):
        with svc.store.tx() as c:
            c.execute("DELETE FROM audit WHERE at<?", (now - s.retain_audit_s,))
            c.execute("DELETE FROM intake_events WHERE last_seen<?", (now - s.retain_audit_s,))
    return {"dry_run": dry_run, "at": now, "actions": actions}
