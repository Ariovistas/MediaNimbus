"""AWS Lambda entry point for S3 -> SQS -> Lambda intake (MN-C003).

The handler only adapts the event shape: it hands the SQS batch to
:func:`medianimbus.intake.handle_sqs_batch`, which parses each S3 notification,
deduplicates it and records the outcome, and returns ``batchItemFailures`` so SQS
retries only the messages that failed for a transient reason (the function's event
source mapping must enable ``ReportBatchItemFailures``).

Persistence: this repository runs the store on SQLite. In the planned AWS
deployment the same intake rules sit on DynamoDB conditional writes; that adapter
is NOT part of this repository, so ``MEDIANIMBUS_HOME`` here points at a local
SQLite file. That keeps the handler testable locally with recorded events
(``tests/test_aws_contracts.py``) and honest about what is built.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from .. import intake
from ..store import Store


@lru_cache(maxsize=1)
def _store() -> Store:
    home = Path(os.environ.get("MEDIANIMBUS_HOME", "/tmp/medianimbus"))  # noqa: S108 - Lambda's only writable dir
    return Store(home / "state.db")


def handler(event: dict, context=None) -> dict:
    bucket = os.environ.get("MEDIANIMBUS_S3_BUCKET", "medianimbus-input")
    return intake.handle_sqs_batch(_store(), event, input_bucket=bucket)
