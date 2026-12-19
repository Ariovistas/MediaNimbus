# Architecture

MediaNimbus turns one uploaded clip into a validated, private HLS bundle with captions and a grounded summary. The
design goal from the design plan is that **nothing is ever half-published and nothing is paid for twice**, even with
duplicate events, lost responses, crashed workers and concurrent users.

## Components

| Module | Plan capability | Responsibility |
| --- | --- | --- |
| `auth.py` | MN-C001 | Local JWT issuer and verifier (HS256, scopes), dev tokens, owner lookup |
| `service.py`, `blobs.py`, `adapters/s3.py` | MN-C002 | Upload sessions, SHA-256 checks, immutable source versions (disk or S3/MinIO) |
| `intake.py`, `dispatch.py`, `adapters/lambda_intake.py` | MN-C003 | S3 event parsing and dedupe, quarantine, outbox relay, named executions, reconciler |
| `store.py`, `domain/states.py`, `domain/workflow.py` | MN-C004 | SQLite WAL store, revisioned transitions, attempts with fences and leases |
| `media.py` | MN-C005 | ffprobe parsing and the eligibility envelope |
| `domain/recipe.py` | MN-C006 | Deterministic rendition ladder and recipe hash |
| `worker.py`, `domain/resources.py` | MN-C007 | Attempt loop, heartbeats, FFmpeg subprocesses, scratch reservation |
| `hls.py`, `quality.py` | MN-C008 | HLS packaging, structural validation, SSIM/PSNR, keyframes, A/V skew |
| `speech.py`, `wer.py`, `fixtures.py` | MN-C009 | Script alignment, optional faster-whisper, WER, synthetic speech fixtures |
| `captions.py` | MN-C010 | WebVTT parse and render, normalization, revisions |
| `summary.py` | MN-C011 | Extractive, Ollama or OpenAI-compatible summaries with citation checks |
| `service.py` (publish), `store.py` (`published`) | MN-C012 | Manifest with file hashes, CAS on the fence |
| `grants.py`, `api.py` (`/play`) | MN-C013 | HMAC playback grants, manifest-only file serving |
| `service.py` | MN-C014 | Cancel, retry, delete, recovery |
| `domain/cost.py`, `ratecards/` | MN-C015 | Rate cards, estimates, ledger, admission |
| `telemetry.py` | MN-C016 | Metrics, trace ids, audit, evidence export |
| `retention.py` | MN-C017 | Retention sweep, delete inventory, tombstones |
| `cli.py`, `api.py`, `web/` | MN-C018 | CLI, HTTP API, dashboard |

## Data model

All state lives in one SQLite database in WAL mode. Writes use `BEGIN IMMEDIATE`, so each change below is one
transaction.

- `owners`, `identities`: who can act, and which JWT subjects map to them.
- `uploads`, `upload_versions`: declared size and hash, then immutable stored versions.
- `jobs`: state, `revision`, current attempt, published pointer, options and warnings.
- `attempts`: one row per attempt with its fence token, lease expiry, heartbeat and receipts.
- `events`: append-only timeline; every transition writes one, with the new revision.
- `outbox`: intents to start executions, written in the same transaction as the job change.
- `executions`: the local workflow engine's named executions (Step Functions semantics).
- `intake_events`, `quarantine`: storage notifications seen, and the ones that could not be parsed.
- `artifacts`, `published`: bundle files with hashes, and the one published bundle per job.
- `captions`, `caption_revisions`: current captions and immutable history with content hashes.
- `budget`, `ledger`: reserved and measured money (Decimal as text) per environment.
- `audit`, `tombstones`, `settings_kv`, `meta`: audit log, delete receipts, kill switch, schema version.

## Lifecycle

```text
upload session --PUT bytes--> version (sha256 checked) --commit--> QUEUED + outbox row + budget reserved
outbox relay --> named execution MN-<jobhash>-<attempt> --> worker claims attempt (fence, lease)
PROBING -> ENCODING -> VALIDATING -> [ENRICHING] -> PUBLISHING -> READY | READY_WITH_WARNINGS
```

- **Commit** checks the kill switch, the rate limit, the rate card's age and region, and the budget and job caps;
  then it reserves the estimate in the ledger. A repeated commit or the same `Idempotency-Key` returns the same job.
- **Probing** runs ffprobe on the stored version and checks the envelope (codec, container, size, duration, frame
  rate, pixel format). Failures are permanent: `unsupported_codec`, `too_long`, and so on.
- **Encoding** reserves scratch space from the planned bitrates, then runs FFmpeg with a `file`-only protocol
  whitelist, a timeout and the recipe's fixed arguments. Keyframes are forced every 4 seconds so segments line up.
- **Validating** checks the playlists and segments structurally (durations, decoded frames, no remote URLs), then
  the quality gate: SSIM below 0.80 fails the job, below 0.92 adds a warning; keyframe starts must align across
  renditions; audio/video start skew must stay under 100 ms.
- **Enriching** (optional) builds captions from the owner's script and the detected speech, or from faster-whisper.
- **Publishing** writes a manifest with every file's SHA-256 and then sets the published pointer with one
  compare-and-swap that also checks the attempt's fence. Measured cost is recorded and the reservation released.

## Failure handling

| Failure | What happens |
| --- | --- |
| Duplicate commit or event | Same job; the intake dedupes on bucket, key, version and sequencer |
| Malformed event | Quarantined with the reason; nothing starts |
| Lost `StartExecution` response | The reconciler finds the outbox row and adopts the existing execution by name |
| Worker crash | The lease expires; the attempt is marked `LOST`; a new attempt with a higher fence starts (once) |
| Late write from an old attempt | Refused (`fenced_out`); it can never publish or change state |
| Cancel during encode | The worker sees `CANCEL_REQUESTED`, kills FFmpeg, discards staging, closes the execution |
| Quality below the floor | `FAILED` with the measured numbers in the error |
| Delete | Inventory first, then removal, then a check that every prefix is empty; a tombstone keeps the receipt |

The demo (steps 3 and 4) and experiment E04 show the crash path end to end with a real killed process.

## Interfaces

- **HTTP API** (`api.py`): FastAPI, Problem JSON errors with trace ids, strict security headers. See [api.md](api.md).
- **Web app** (`web/`): React + TypeScript, built into `src/medianimbus/static`, served by the API.
- **CLI** (`cli.py`): every operation, plus the demo, fixtures, experiments and evidence export.

## Local stand-ins for the cloud design

| Plan (AWS) | Here |
| --- | --- |
| S3 input and output buckets | Version folders on disk, or S3/MinIO for sources (`MEDIANIMBUS_BLOB_BACKEND=s3`) |
| S3 notifications through SQS | `medianimbus events` replay; the Lambda handler takes SQS batches |
| Step Functions Standard | `LocalWorkflowEngine` with named executions; the ASL file in `infra/` |
| ECS Fargate worker | In-process or `medianimbus worker` subprocess |
| DynamoDB control plane | SQLite with the same invariants (not built as an adapter) |
| CloudFront signed URLs | HMAC grants at `/play/` |
| Cognito | Local HS256 issuer |
| AWS Budgets | Ledger caps and kill switch; a Budgets alert in Terraform |
