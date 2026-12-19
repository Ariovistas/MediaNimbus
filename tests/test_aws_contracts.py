"""Cloud contracts checked locally: Lambda intake handler, Step Functions definition, Terraform policy."""

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra"
hcl2 = pytest.importorskip("hcl2")


def _checker():
    spec = importlib.util.spec_from_file_location("check_iac", ROOT / "scripts" / "check_iac.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_lambda_handler_processes_recorded_sqs_event(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIANIMBUS_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIANIMBUS_S3_BUCKET", "medianimbus-input")
    from medianimbus.adapters import lambda_intake
    from medianimbus.intake import s3_event

    lambda_intake._store.cache_clear()
    event = {"Records": [
        {"messageId": "1", "body": json.dumps({"Records": [s3_event("medianimbus-input", "input/o/u/v/source", "pv")]})},
        {"messageId": "2", "body": "not json"},
    ]}
    assert lambda_intake.handler(event, None) == {"batchItemFailures": []}
    store = lambda_intake._store()
    assert store.one("SELECT COUNT(*) AS n FROM quarantine")["n"] == 1
    assert store.one("SELECT COUNT(*) AS n FROM intake_events")["n"] == 1
    lambda_intake._store.cache_clear()


def test_infra_passes_policy_checks():
    mod = _checker()
    assert mod.check_terraform(INFRA / "terraform") == []
    assert mod.check_asl(INFRA / "stepfunctions" / "media-job.asl.json") == []


def test_state_machine_shape_matches_worker_states():
    sm = _checker().render_asl(INFRA / "stepfunctions" / "media-job.asl.json")
    states = sm["States"]
    assert sm["StartAt"] == "ClaimAttempt"
    assert states["Captions"]["Catch"][0]["Next"] == "Settle"  # speech failure never fails the job
    assert states["StaleAttempt"]["Type"] == "Succeed"  # a fenced-out attempt exits quietly
    for name in ("ProbeAndPlan", "EncodeValidatePublish"):
        assert states[name]["Resource"].endswith("runTask.sync") and states[name]["HeartbeatSeconds"] > 0


@pytest.fixture
def infra_copy(tmp_path):
    dst = tmp_path / "infra"
    shutil.copytree(INFRA, dst)
    return dst


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text, old
    path.write_text(text.replace(old, new, 1))


@pytest.mark.parametrize(
    ("file", "old", "new", "expect"),
    [
        ("terraform/modules/storage/main.tf", 'status = "Enabled"', 'status = "Suspended"', "versioning"),
        ("terraform/modules/storage/main.tf", "restrict_public_buckets = true", "restrict_public_buckets = false",
         "restrict_public_buckets"),
        ("terraform/modules/intake/main.tf", '["ReportBatchItemFailures"]', "[]", "partial batch"),
        ("terraform/modules/compute/main.tf", "retention_in_days = var.log_retention_days\n", "\n", "retention"),
        ("terraform/envs/sandbox/variables.tf", "default     = false", "default     = true", "deploy"),
        ("terraform/envs/sandbox/main.tf", "  count  = local.n\n  name   = var.name\n  tags   = local.tags\n}\n\nmodule \"identity\"",
         "  name   = var.name\n  tags   = local.tags\n}\n\nmodule \"identity\"", "not gated"),
        ("terraform/modules/cdn/main.tf", 'viewer_protocol_policy = "https-only"', 'viewer_protocol_policy = "allow-all"',
         "https-only"),
        ("terraform/envs/sandbox/iam.tf", '"s3:GetObject", "s3:GetObjectVersion"', '"s3:*"', "s3:*"),
        ("terraform/envs/sandbox/iam.tf", "arn:aws:logs:${var.region}:*:", "arn:aws:logs:${var.region}:123456789012:",
         "account id"),
    ],
)
def test_policy_catches_regressions(infra_copy, file, old, new, expect):
    _edit(infra_copy / file, old, new)
    problems = _checker().check_terraform(infra_copy / "terraform")
    assert any(expect in p for p in problems), problems


@pytest.mark.parametrize(
    ("old", "new", "expect"),
    [
        ('"Next": "Settle"\n    },\n    "Settle"', '"Next": "Nowhere"\n    },\n    "Settle"', "missing state"),
        ('"Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": "RecordFailure"}],\n      "Next": "ClaimGranted"',
         '"Next": "ClaimGranted"', "no Catch"),
    ],
)
def test_asl_checks_catch_regressions(infra_copy, old, new, expect):
    p = infra_copy / "stepfunctions" / "media-job.asl.json"
    _edit(p, old, new)
    assert any(expect in x for x in _checker().check_asl(p))
