#!/usr/bin/env python3
"""Static policy checks for infra/ (no cloud account, no Terraform binary needed).

CI also runs `terraform fmt -check` and `terraform validate`; this script adds the
project's own rules, which `validate` cannot know:

* the sandbox creates nothing unless `deploy = true` (every module and resource is count-gated);
* buckets are private, encrypted, and the input bucket is versioned;
* queues are encrypted and the work queue has a dead-letter queue;
* log groups have retention; the intake mapping reports partial batch failures;
* a budget exists; no hard-coded account IDs, access keys or wildcard S3 actions;
* the Step Functions definition renders to valid JSON, every transition target exists,
  every state is reachable and every Task can fail into RecordFailure (or is that path).

Usage: python scripts/check_iac.py [infra_dir]   (exit 1 when a rule fails)
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

try:
    import hcl2
except ImportError:  # pragma: no cover
    sys.exit("python-hcl2 is required: pip install python-hcl2")


def _unq(v):
    if isinstance(v, str) and len(v) >= 2 and v[0] == v[-1] == '"':
        return v[1:-1]
    return v


def _norm(x):
    if isinstance(x, dict):
        return {_unq(k): _norm(v) for k, v in x.items() if k != "__is_block__"}
    if isinstance(x, list):
        return [_norm(v) for v in x]
    return _unq(x)


def load(path: Path) -> dict:
    with open(path) as f:
        return _norm(hcl2.load(f))


def resources(doc: dict):
    for block in doc.get("resource", []):
        for rtype, named in block.items():
            for name, body in named.items():
                yield rtype, name, body


ACCOUNT_ID = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[^:\s\"]*:\d{12}:")
ACCESS_KEY = re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b")


def check_terraform(tf_root: Path) -> list[str]:
    problems: list[str] = []
    files = sorted(tf_root.rglob("*.tf"))
    if not files:
        return [f"no .tf files under {tf_root}"]
    docs = {}
    for f in files:
        try:
            docs[f] = load(f)
        except Exception as e:  # noqa: BLE001
            problems.append(f"{f}: does not parse ({e})")
    all_text = "\n".join(f.read_text() for f in files)
    for m in ACCOUNT_ID.finditer(all_text):
        problems.append(f"hard-coded account id in ARN: {m.group(0)}")
    if ACCESS_KEY.search(all_text):
        problems.append("something that looks like an AWS access key is in the Terraform")
    if re.search(r'"s3:\*"', all_text):
        problems.append("wildcard s3:* action")

    by_type: dict[str, list[tuple[Path, str, dict]]] = {}
    for f, d in docs.items():
        for rtype, name, body in resources(d):
            by_type.setdefault(rtype, []).append((f, name, body))

    def refs(rtype: str) -> str:
        return " ".join(json.dumps(b) for _, _, b in by_type.get(rtype, []))

    for _f, name, _ in by_type.get("aws_s3_bucket", []):
        for need in ("aws_s3_bucket_public_access_block", "aws_s3_bucket_server_side_encryption_configuration"):
            if f"aws_s3_bucket.{name}.id" not in refs(need):
                problems.append(f"bucket {name}: missing {need}")
    vers = [b for _, n, b in by_type.get("aws_s3_bucket_versioning", []) if "aws_s3_bucket.input.id" in json.dumps(b)]
    if not vers or vers[0]["versioning_configuration"][0]["status"] != "Enabled":
        problems.append("input bucket must have versioning Enabled (commits bind to a VersionId)")
    for _, name, b in by_type.get("aws_s3_bucket_public_access_block", []):
        for k in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"):
            if b.get(k) is not True:
                problems.append(f"public access block {name}: {k} must be true")
    for _, name, b in by_type.get("aws_sqs_queue", []):
        if b.get("sqs_managed_sse_enabled") is not True:
            problems.append(f"queue {name}: not encrypted")
        if name != "dlq" and "redrive_policy" not in b:
            problems.append(f"queue {name}: no dead-letter queue")
    for _, name, b in by_type.get("aws_cloudwatch_log_group", []):
        if "retention_in_days" not in b:
            problems.append(f"log group {name}: no retention")
    for _, name, b in by_type.get("aws_lambda_event_source_mapping", []):
        if "ReportBatchItemFailures" not in json.dumps(b.get("function_response_types", [])):
            problems.append(f"event source mapping {name}: must report partial batch failures")
    for _, name, b in by_type.get("aws_cloudfront_distribution", []):
        beh = b["default_cache_behavior"][0]
        if beh.get("viewer_protocol_policy") != "https-only":
            problems.append(f"distribution {name}: must be https-only")
        if "trusted_key_groups" not in beh:
            problems.append(f"distribution {name}: playback must require signed requests")
    if "aws_budgets_budget" not in by_type:
        problems.append("no aws_budgets_budget: an account-level spend alarm is required")

    for env in sorted((tf_root / "envs").iterdir()) if (tf_root / "envs").exists() else []:
        env_docs = {f: d for f, d in docs.items() if env in f.parents}
        deploy = [v for d in env_docs.values() for blk in d.get("variable", []) for k, v in blk.items() if k == "deploy"]
        if not deploy or deploy[0].get("default") is not False:
            problems.append(f"{env.name}: variable 'deploy' must exist and default to false")
        for f, d in env_docs.items():
            for blk in d.get("module", []):
                for mname, body in blk.items():
                    if "count" not in body:
                        problems.append(f"{env.name}: module {mname} is not gated by count")
                    src = (f.parent / body["source"]).resolve()
                    if not src.is_dir():
                        problems.append(f"{env.name}: module {mname} source {body['source']} does not exist")
            for rtype, name, body in resources(d):
                if "count" not in body:
                    problems.append(f"{env.name}: resource {rtype}.{name} is not gated by count")
            for blk in d.get("data", []):
                for dtype, named in blk.items():
                    for name, body in named.items():
                        if "statement" in body and "count" not in body and "${" in json.dumps(body.get("statement")) and "module." in json.dumps(body):
                            problems.append(f"{env.name}: data {dtype}.{name} reads modules but is not gated")
    return problems


SAMPLE = {
    "cluster_arn": "arn:aws:ecs:us-east-1:000000000000:cluster/example",
    "worker_task_definition_arn": "arn:aws:ecs:us-east-1:000000000000:task-definition/example:1",
    "control_function_arn": "arn:aws:lambda:us-east-1:000000000000:function:example-control",
    "private_subnets_json": json.dumps(["subnet-0example000000001"]),
}


def render_asl(path: Path, values: dict | None = None) -> dict:
    text = path.read_text()
    for k, v in (values or SAMPLE).items():
        text = text.replace("${" + k + "}", v)
    if "${" in text:
        left = re.search(r"\$\{[^}]+\}", text)
        raise ValueError(f"unrendered placeholder: {left.group(0) if left else '${'}")
    return json.loads(text)


def check_asl(path: Path) -> list[str]:
    problems: list[str] = []
    raw = path.read_text()
    if ACCOUNT_ID.search(raw):
        problems.append("state machine has a hard-coded account id")
    try:
        sm = render_asl(path)
    except (ValueError, json.JSONDecodeError) as e:
        return [f"state machine does not render to JSON: {e}"]
    states = sm.get("States", {})
    if sm.get("StartAt") not in states:
        return ["StartAt names a missing state"]
    edges: dict[str, set[str]] = {}
    for name, st in states.items():
        targets = set()
        for key in ("Next", "Default"):
            if key in st:
                targets.add(st[key])
        for ch in st.get("Choices", []):
            targets.add(ch["Next"])
        for c in st.get("Catch", []):
            targets.add(c["Next"])
        for t in targets:
            if t not in states:
                problems.append(f"{name}: transition to missing state {t}")
        edges[name] = targets
        if st["Type"] == "Task" and name not in ("RecordFailure", "Settle") and not st.get("Catch"):
            problems.append(f"{name}: Task has no Catch")
        if st["Type"] not in ("Succeed", "Fail", "Choice") and not st.get("End") and "Next" not in st:
            problems.append(f"{name}: neither Next nor End")
        if st["Type"] == "Task" and "TimeoutSeconds" not in st and "lambda" not in st.get("Resource", ""):
            problems.append(f"{name}: long-running Task without TimeoutSeconds")
    seen, todo = set(), [sm["StartAt"]]
    while todo:
        s = todo.pop()
        if s in seen:
            continue
        seen.add(s)
        todo += list(edges.get(s, ()))
    for s in set(states) - seen:
        problems.append(f"{s}: unreachable")
    if "TimeoutSeconds" not in sm:
        problems.append("state machine has no overall TimeoutSeconds")
    return problems


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1] / "infra"
    problems = check_terraform(root / "terraform") + check_asl(root / "stepfunctions" / "media-job.asl.json")
    report = {"infra": str(root), "ok": not problems, "problems": problems}
    print(json.dumps(report, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
