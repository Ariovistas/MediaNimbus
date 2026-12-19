"""Execution identity for the durable workflow (MN-C003, MN-C004).

The cloud design starts one Standard Step Functions execution per job attempt.
Its name is derived from the job and attempt, and its input is canonical, so a
repeated or lost StartExecution can be reconciled by name instead of starting a
second execution (plan S04 / CLOUD WORKFLOW, "Execution identity").
"""

from __future__ import annotations

import hashlib
import json

STATE_MACHINE_ARN = "arn:aws:states:local:000000000000:stateMachine:medianimbus-media"


def execution_name(job_id: str, attempt: int) -> str:
    job_hash = hashlib.sha256(job_id.encode()).hexdigest()[:16]
    return f"MN-{job_hash}-{attempt}"


def execution_input(*, job_id: str, owner_id: str, attempt: int, source_version: str, source_sha256: str,
                    profile: str) -> str:
    """Canonical JSON input: IDs only, never media or transcript bodies."""
    return json.dumps(
        {"job_id": job_id, "owner_id": owner_id, "attempt": attempt, "source_version": source_version,
         "source_sha256": source_sha256, "profile": profile},
        sort_keys=True, separators=(",", ":"),
    )


def input_hash(canonical: str) -> str:
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def execution_arn(name: str) -> str:
    return STATE_MACHINE_ARN.replace(":stateMachine:", ":execution:") + f":{name}"
