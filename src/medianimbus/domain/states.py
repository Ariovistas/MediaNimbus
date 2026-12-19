"""Job lifecycle (plan S04 / STATE MODEL).

Every transition goes through :func:`check_transition`. The store applies it in
one transaction together with a revision bump and an appended event, so the
state, the revision and the timeline can never disagree.
"""

from __future__ import annotations

from enum import Enum

from .errors import Conflict


class JobState(str, Enum):
    QUEUED = "QUEUED"
    PROBING = "PROBING"
    ENCODING = "ENCODING"
    VALIDATING = "VALIDATING"
    ENRICHING = "ENRICHING"
    PUBLISHING = "PUBLISHING"
    READY = "READY"
    READY_WITH_WARNINGS = "READY_WITH_WARNINGS"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELED = "CANCELED"
    FAILED = "FAILED"
    DELETE_PENDING = "DELETE_PENDING"
    DELETED = "DELETED"


S = JobState

ALLOWED: dict[JobState, frozenset[JobState]] = {
    S.QUEUED: frozenset({S.PROBING, S.CANCEL_REQUESTED, S.FAILED, S.CANCELED}),
    S.PROBING: frozenset({S.ENCODING, S.FAILED, S.CANCEL_REQUESTED, S.QUEUED}),
    S.ENCODING: frozenset({S.VALIDATING, S.FAILED, S.CANCEL_REQUESTED, S.QUEUED}),
    S.VALIDATING: frozenset({S.ENRICHING, S.PUBLISHING, S.FAILED, S.CANCEL_REQUESTED, S.QUEUED}),
    S.ENRICHING: frozenset({S.PUBLISHING, S.FAILED, S.CANCEL_REQUESTED, S.QUEUED}),
    S.PUBLISHING: frozenset({S.READY, S.READY_WITH_WARNINGS, S.FAILED, S.QUEUED}),
    S.CANCEL_REQUESTED: frozenset({S.CANCELED}),
    S.FAILED: frozenset({S.QUEUED, S.DELETE_PENDING}),
    S.CANCELED: frozenset({S.QUEUED, S.DELETE_PENDING}),
    S.READY: frozenset({S.DELETE_PENDING}),
    S.READY_WITH_WARNINGS: frozenset({S.DELETE_PENDING}),
    S.DELETE_PENDING: frozenset({S.DELETED}),
    S.DELETED: frozenset(),
}
# Processing states may go back to QUEUED only through crash recovery
# (expired lease -> new attempt). Users retry from FAILED / CANCELED.

PROCESSING = frozenset({S.PROBING, S.ENCODING, S.VALIDATING, S.ENRICHING, S.PUBLISHING})
TERMINAL = frozenset({S.READY, S.READY_WITH_WARNINGS, S.FAILED, S.CANCELED, S.DELETED})
READY_STATES = frozenset({S.READY, S.READY_WITH_WARNINGS})
CANCELLABLE = frozenset({S.QUEUED}) | PROCESSING - {S.PUBLISHING}
RETRYABLE = frozenset({S.FAILED, S.CANCELED})
DELETABLE = frozenset({S.READY, S.READY_WITH_WARNINGS, S.FAILED, S.CANCELED})


def check_transition(current: JobState | str, target: JobState | str) -> JobState:
    cur = JobState(current)
    tgt = JobState(target)
    if tgt not in ALLOWED[cur]:
        raise Conflict(f"transition {cur.value} -> {tgt.value} is not allowed", code="invalid_transition")
    return tgt
