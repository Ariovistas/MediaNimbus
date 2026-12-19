# MediaNimbus

![CI](https://img.shields.io/badge/CI-GitHub_Actions-2088FF?logo=githubactions&logoColor=white) ![Python 3.11-3.13](https://img.shields.io/badge/Python-3.11_%7C_3.12_%7C_3.13-3776AB?logo=python&logoColor=white) ![React + TypeScript](https://img.shields.io/badge/UI-React_%2B_TypeScript-61DAFB?logo=react&logoColor=black) ![FFmpeg](https://img.shields.io/badge/FFmpeg-HLS-007808?logo=ffmpeg&logoColor=white) ![Terraform](https://img.shields.io/badge/IaC-Terraform_(not_applied)-7B42BC?logo=terraform&logoColor=white) ![License: MIT](https://img.shields.io/badge/license-MIT-blue)

**Durable, cost-capped video processing: upload a clip, get validated private HLS streaming, reviewed captions and
a summary you can check against the video, and survive a worker crash halfway through.**

MediaNimbus records exactly which bytes you uploaded, plans renditions from the measured media, encodes HLS with
FFmpeg, checks the output independently (decode, durations, keyframe grid, SSIM/PSNR, A/V skew), and only then
publishes it with one compare-and-swap behind a signed, expiring playback grant. Every step is a revisioned,
fenced state change, so a stale or crashed worker can never publish, and every job has a cost estimate, a ledger
and an audit trail.

It implements the MediaNimbus design plan. The plan targets AWS (S3, SQS, Step
Functions, ECS Fargate, CloudFront, Cognito). This repository runs **entirely on your machine** with local
stand-ins that keep the same contracts, and ships the AWS design as Terraform and a Step Functions definition
that are checked in CI but **never applied** (see [Cloud design](#cloud-design-terraform-not-applied)).

![Library](docs/images/ui-library.png)

---

**Contents:** [Highlights](#highlights) · [Architecture](#architecture) · [Quick start](#quick-start) ·
[Demo](#the-demo) · [Web app](#web-app) · [CLI](#cli) · [API](#api) · [Configuration](#configuration) ·
[Benchmarks](#benchmarks) · [Experiments](#experiments-e01-e08) · [Tests](#tests) ·
[Cloud design](#cloud-design-terraform-not-applied) · [Plan coverage](#plan-coverage) · [Limits](#known-limits) ·
[Docs](#documentation)

## Highlights

| Area | What is built |
| --- | --- |
| **Source identity** | Upload sessions declare size and SHA-256 (hashed in the browser); bytes become an immutable version; mismatches are refused; commit is idempotent (`Idempotency-Key`). |
| **Durable dispatch** | SQLite (WAL) jobs with a revisioned state machine, a transactional outbox, named executions (a local engine that behaves like Step Functions: one execution per name, start is idempotent) and a reconciler for stranded work. |
| **Fenced attempts** | Each attempt gets a fence token and a heartbeat lease. Writes from a superseded or expired attempt are refused, so only the current attempt can publish. |
| **Event intake** | S3 `ObjectCreated` notifications are parsed, deduplicated on bucket/key/version/sequencer, malformed ones quarantined, output-bucket events ignored (no publish loops). An SQS-batch Lambda handler with partial batch failures is included. |
| **Media pipeline** | ffprobe eligibility (H.264 MP4/MOV, up to 1080p, 60 fps, 10 min, 250 MiB; silent is fine), deterministic ladder (360p + 720p, never upscaled, portrait and anamorphic handled), 4 s keyframe grid, poster, scratch-space reservation before encoding. |
| **Quality gate** | Every rendition is decoded, frame-counted and duration-checked; SSIM and PSNR against the source; keyframe-aligned segment starts across renditions; audio/video start skew. Below thresholds the job fails or publishes with a warning. |
| **Atomic publication** | A content manifest with every file's SHA-256, then one CAS on the fence sets the published pointer. Crash before publish: nothing is visible, attempt 2 finishes the job. |
| **Private playback** | HMAC-signed, expiring grants re-checked against the current pointer on every request; only manifest-listed files are served; the captions track uses the same grant. |
| **Captions** | Script alignment against detected speech (FFmpeg `silencedetect`, no model needed), optional faster-whisper, WebVTT import, normalization (line length, reading speed, overlaps), immutable revision history, `If-Match` edits, owner review status. |
| **Grounded summaries** | Extractive by default; optional Ollama or OpenAI-compatible model. Every claim must cite existing caption cues or it is dropped; summaries built on unreviewed machine captions say so. |
| **Identity** | HS256 JWT access tokens from a local issuer (Cognito stand-in) with `media.read` / `media.write` scopes and issuer, audience and expiry checks; dev tokens only in the local profile. |
| **Cost control** | Pinned, hashed rate cards (local and illustrative AWS us-east-1), a per-job estimate, a Decimal ledger (reserve, release, measure), budget and job caps at admission, a kill switch and an upload rate limit. |
| **Operations** | Problem JSON errors with trace ids, Prometheus `/metrics`, audit log, evidence export per job, retention sweep, delete inventory with verified cleanup and tombstones, schema migrations. |
| **Interfaces** | React + TypeScript dashboard with an hls.js player, FastAPI with OpenAPI at `/docs`, a CLI, a 13-step scripted demo, 8 plan experiments, benchmarks with charts. |

## Architecture

```mermaid
flowchart LR
    subgraph Client
        UI["Web app<br/>React + hls.js"]
        CLI["CLI"]
    end
    subgraph API["API (FastAPI)"]
        AUTH["JWT / dev token<br/>scopes"]
        UP["Upload sessions<br/>sha256 + versions"]
        ADM["Admission<br/>budget, caps, kill switch"]
        PLAY["Playback grants<br/>HMAC, expiring"]
        CAP["Captions + summary<br/>If-Match revisions"]
    end
    subgraph Core["Durable core (SQLite WAL)"]
        JOBS[("jobs · events<br/>attempts · fences")]
        OUTBOX[("outbox")]
        LEDGER[("ledger · audit")]
    end
    subgraph Exec["Execution"]
        DISP["Dispatcher<br/>named executions"]
        WORKER["Worker<br/>lease + heartbeat"]
        FF["FFmpeg / ffprobe<br/>probe, encode, HLS"]
        QG["Quality gate<br/>decode, SSIM/PSNR, skew"]
        PUB["Publish<br/>manifest + CAS"]
    end
    subgraph Storage
        SRC[("Source versions<br/>files or S3/MinIO")]
        OUT[("Published HLS bundles")]
    end
    EVT["S3 notifications<br/>(replay / SQS Lambda)"] --> UP
    UI --> API
    CLI --> API
    UP --> SRC
    UP --> ADM --> JOBS
    JOBS --> OUTBOX --> DISP --> WORKER
    WORKER --> FF --> QG --> PUB --> OUT
    WORKER -. fenced writes .-> JOBS
    ADM --> LEDGER
    PLAY --> OUT
    CAP --> JOBS
```

```mermaid
stateDiagram-v2
    [*] --> QUEUED: commit admitted (budget reserved)
    QUEUED --> PROBING: attempt claims the fence
    PROBING --> ENCODING
    ENCODING --> VALIDATING
    VALIDATING --> ENRICHING: captions requested
    VALIDATING --> PUBLISHING
    ENRICHING --> PUBLISHING
    PUBLISHING --> READY: CAS on the fence
    PUBLISHING --> READY_WITH_WARNINGS
    PROBING --> FAILED: ineligible
    VALIDATING --> FAILED: quality gate
    QUEUED --> CANCEL_REQUESTED
    ENCODING --> CANCEL_REQUESTED
    CANCEL_REQUESTED --> CANCELED
    FAILED --> QUEUED: retry
    CANCELED --> QUEUED: retry
    READY --> DELETE_PENDING
    FAILED --> DELETE_PENDING
    CANCELED --> DELETE_PENDING
    DELETE_PENDING --> DELETED: verified empty
```

A lost lease sends a processing job back to `QUEUED` for a new attempt (two attempts per job), then to `FAILED`.
More detail: [docs/architecture.md](docs/architecture.md).

## Quick start

Requirements: **Python 3.11+** and **FFmpeg 5+** (with `ffprobe` and libx264) on your PATH. Node 22 is only needed
to change the web app; the built bundle is committed.

```bash
# FFmpeg: Ubuntu/WSL2: sudo apt install ffmpeg   macOS: brew install ffmpeg   Windows: winget install Gyan.FFmpeg
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

medianimbus demo                   # about a minute: generates media, runs 13 steps, prints PASS/FAIL
medianimbus --home demo-run/home serve
# MediaNimbus dashboard: http://127.0.0.1:8040/#token=mn_...
```

Open the printed link. The token travels in the `#` part of the link, which browsers never send to a server; the
app moves it into tab storage and removes it from the address bar.

### Docker

```bash
docker compose up --build                     # http://127.0.0.1:8040, data in a named volume
docker compose logs app | grep dashboard      # the sign-in link
MEDIANIMBUS_BLOB_BACKEND=s3 docker compose --profile s3 up --build    # sources in MinIO (S3 API, versioned bucket)
docker compose --profile ollama up --build    # adds Ollama for the optional model summary
```

The image runs as a non-root user on a read-only root filesystem and is published only on `127.0.0.1`. The MinIO
credentials in `docker-compose.yml` are fixed local placeholders for a throwaway container.

## The demo

`medianimbus demo` generates its own media (a test pattern, a silent portrait clip, an unsupported codec, and a clip
with synthetic speech from FFmpeg's built-in voice), starts the real HTTP API on `127.0.0.1` and checks every claim.
An excerpt of a real run:

```text
== 3. Kill the worker right before publication
  [job_883e2b652b85 a1] PUBLISHING
  [job_883e2b652b85 a1] FAULT INJECTED: worker process killed before publication
  worker exit code 137; job is PUBLISHING (attempt 1), published: None
  playback request -> HTTP 409 not_ready: nothing half-published is visible

== 4. Recover: lease expires, attempt 1 is fenced off, attempt 2 publishes
  [recovery] {'job_id': 'job_883e2b652b85', 'action': 'requeued', 'attempt': 2, 'lost_in': 'PUBLISHING'}
    [job_883e2b652b85 a2] READY manifest sha256:a1f6c4ae0db2a36f…
  job is READY after attempt 2; renditions 360p 640x360, 720p 1280x720
  a write from the dead attempt 1 is refused: attempt 1 was superseded by attempt 2

== 5. Private playback with a signed, expiring grant
  segment seg_0000.ts: HTTP 200, 247,784 bytes; tampered grant -> HTTP 404; path escape -> HTTP 404

== 8. More inputs: silent portrait clip, an unsupported codec, a cancelled and deleted job
  portrait-silent.mp4  -> READY, renditions ['360p 360x640'], notes ['source has no audio track; output will be silent', '720p skipped: source is 360x640, no upscaling']
  unsupported-mpeg4.mov -> FAILED (unsupported_codec: video codec 'mpeg4' is not H.264)

== 9. Speech: synthetic narration, captions timed to the script, then reviewed
  spoken-narration.mp4: 4 cues from align, status machine_generated; largest start-time error 0.23s against the true timeline
  summary note before review: built from machine-generated captions that nobody has reviewed yet
  after the owner reviews revision 1: status reviewed, summary note None

== 10. Signed access tokens (local stand-in for Cognito) and scopes
  read-only JWT (348 chars, 5 min): list jobs -> HTTP 200; playback -> HTTP 200; delete -> HTTP 403 missing_scope; tampered signature -> HTTP 401

== 11. Storage notifications: replayed, duplicated and malformed events
  matched_committed_job; duplicate; quarantined; ignored

== 12. Kill switch: stop admitting new work
  admission off -> commit refused with HTTP 429 admission_disabled; switched back on

== 13. Cost and budget (illustrative AWS-style rate card, not a quote)
  job estimate $0.003655 (compute 0.001207, storage 0.000120); measured local compute $0.000201

== Result
  PASS  duplicate_commit_same_job        PASS  nothing_published_after_crash   PASS  recovered_ready
  PASS  stale_attempt_refused            PASS  playback_ok                     PASS  tampered_grant_refused
  PASS  path_escape_refused              PASS  cross_owner_404                 PASS  unauthenticated_401
  PASS  caption_conflict_412             PASS  silent_portrait_ready           PASS  unsupported_failed
  PASS  cancel_then_delete               PASS  script_captions_timed           PASS  review_clears_note
  PASS  read_scope_cannot_delete         PASS  forged_jwt_401                  PASS  event_dedupe
  PASS  kill_switch_refuses              PASS  reservations_released
```

Evidence lands in `demo-run/evidence/`: the master playlist, captions, the bundle manifest, the job's events,
`/metrics` and a JSON report.

## Web app

React 19 + TypeScript + Vite in [`web/`](web), built into the Python package so `pip install` ships it. It uses
only the public API. Status is always text plus an icon, never color alone.

| | |
| --- | --- |
| ![Job overview](docs/images/ui-job-overview.png) **Job overview**: HLS player with quality switch, job facts, quality gate per rendition, attempts, event timeline. | ![Captions editor](docs/images/ui-captions.png) **Captions**: edit cues with play-from-here, checks for timing and reading speed, `If-Match` saves, review, revision history, WebVTT download. |
| ![Summary](docs/images/ui-summary.png) **Summary**: every claim cites caption cues; ▶ jumps the player to that moment. | ![Cost](docs/images/ui-cost.png) **Cost**: estimate by component, reserve/release/measure ledger, budget. |
| ![Delete](docs/images/ui-delete.png) **Delete**: exactly what is removed and what is kept, typed confirmation, receipt. | ![Settings](docs/images/ui-settings.png) **Settings**: budget meter, kill switch, rate card, limits, quality thresholds. |
| ![Upload](docs/images/ui-upload.png) **Upload**: browser-side SHA-256, profile, optional script, rights acknowledgement, step progress. | ![Failed job](docs/images/ui-failed.png) **Failure**: the reason in plain words and whether a retry can help. |

The screenshots were taken in a headless Chromium build without H.264 decoding, so the player shows the poster
frame there; desktop Chrome, Edge, Firefox and Safari play the streams. Audit log:
[docs/images/ui-audit.png](docs/images/ui-audit.png).

```bash
cd web && npm ci
npm run dev        # http://127.0.0.1:5173, proxies the API on :8040 (run `medianimbus serve` too)
npm test           # 24 unit tests (helpers and API client)
npm run build      # writes src/medianimbus/static
```

## CLI

```bash
medianimbus init                                  # data dir ./.medianimbus and an owner token
medianimbus submit clip.mp4 [--profile fixed360] [--no-speech] [--script-file narration.txt]
medianimbus worker [--once]                       # process queued jobs
medianimbus status [<job_id> --events]
medianimbus cancel|retry|delete <job_id>
medianimbus token --scopes media.read --ttl 600   # signed short-lived access token
medianimbus events notifications.json             # replay S3 ObjectCreated notifications
medianimbus reconcile                             # repair stranded jobs, dispatch due work
medianimbus recover                               # sweep expired leases and orphaned bundles
medianimbus sweep [--dry-run]                     # retention policy
medianimbus admission off|on                      # kill switch
medianimbus evidence <job_id> [--out file.json]   # events, executions, ledger and audit
medianimbus experiments [--only E01,E03]          # the plan's experiments, with evidence files
medianimbus make-fixture out.mp4 --seconds 20 --size 1920x1080 [--silent]
medianimbus make-spoken-fixture out.mp4           # synthetic speech plus its true timeline
medianimbus serve [--port 8040] [--no-worker]     # API + web app + background worker on 127.0.0.1
```

Only process media you have the rights to.

## API

OpenAPI at `http://127.0.0.1:8040/docs`. All `/v1` routes and `/metrics` need `Authorization: Bearer <token>`;
errors are [Problem JSON](https://www.rfc-editor.org/rfc/rfc9457) with a `trace_id` that matches the `X-Trace-Id`
header.

| Method and path | Scope | What it does |
| --- | --- | --- |
| `POST /v1/uploads` | write | Open a session: filename, size, SHA-256, profile, options (`Idempotency-Key`) |
| `PUT /v1/uploads/{id}/content` | write | Upload bytes; returns an immutable `version_id` |
| `POST /v1/uploads/{id}/commit` | write | Admit the job (budget, caps, kill switch); idempotent |
| `GET /v1/jobs`, `GET /v1/jobs/{id}` | read | List / one job with attempts, receipts, warnings |
| `GET /v1/jobs/{id}/events` | read | Revisioned timeline |
| `POST /v1/jobs/{id}/cancel`, `/retry` | write | With `expected_revision` |
| `POST /v1/jobs/{id}/playback` | read | Signed manifest, poster and captions URLs |
| `GET /v1/jobs/{id}/transcript`, `/captions.vtt` | read | Current captions |
| `PUT /v1/jobs/{id}/captions` | write | New revision; needs `If-Match` |
| `POST /v1/jobs/{id}/captions/review` | write | Mark the current revision reviewed |
| `GET /v1/jobs/{id}/captions/revisions` | read | Immutable history with content hashes |
| `GET /v1/jobs/{id}/summary?engine=` | read | `extractive`, `ollama` or `openai`; every claim cites cues |
| `GET /v1/jobs/{id}/cost` | read | Estimate, ledger, budget |
| `GET /v1/jobs/{id}/delete-inventory`, `DELETE /v1/jobs/{id}` | read / write | What deletion removes; delete with a receipt |
| `GET /v1/jobs/{id}/evidence` | read | Events, executions, ledger, audit |
| `GET /v1/settings`, `PUT /v1/settings/admission` | read / write | Settings; kill switch (admin outside the local profile) |
| `GET /v1/audit`, `GET /v1/me`, `GET /metrics` | read | Audit log, identity, Prometheus text |
| `GET /play/{grant}/{path}` | grant | HLS files listed in the published manifest |
| `GET /healthz`, `GET /readyz` | none | Liveness and readiness |

Full reference: [docs/api.md](docs/api.md).

## Configuration

Environment variables (all optional):

| Variable | Default | Meaning |
| --- | --- | --- |
| `MEDIANIMBUS_HOME` | `./.medianimbus` | Data directory (SQLite, blobs, keys) |
| `MEDIANIMBUS_PROFILE` | `local` | `cloud` refuses dev tokens and needs the rights acknowledgement |
| `MEDIANIMBUS_BUDGET_CAP` / `MEDIANIMBUS_MAX_JOBS` | `1.00` / `10` | Admission limits (USD, jobs) |
| `MEDIANIMBUS_RATE_CARD` | `local-illustrative` | Or `aws-us-east-1-illustrative` |
| `MEDIANIMBUS_MAX_CONCURRENT` / `MEDIANIMBUS_UPLOADS_PER_MINUTE` | `2` / `30` | Throughput limits |
| `MEDIANIMBUS_LEASE_SECONDS` / `MEDIANIMBUS_HEARTBEAT_SECONDS` | `30` / `5` | Attempt lease and heartbeat |
| `MEDIANIMBUS_QUALITY_CHECKS` | on | SSIM/PSNR, keyframe and skew gate |
| `MEDIANIMBUS_SCRATCH_LIMIT_BYTES` | | Scratch space a job may reserve |
| `MEDIANIMBUS_BLOB_BACKEND` | `fs` | `s3` stores sources in S3 or MinIO (`MEDIANIMBUS_S3_BUCKET`, `_S3_ENDPOINT`, `_S3_REGION`) |
| `MEDIANIMBUS_JWT_ISSUER` / `MEDIANIMBUS_JWT_AUDIENCE` | `medianimbus-local` / `medianimbus-api` | Token checks |
| `MEDIANIMBUS_ALLOW_DEV_IDENTITY` | on (off in `cloud`) | Accept `mn_` dev tokens |
| `MEDIANIMBUS_FFMPEG` / `MEDIANIMBUS_FFPROBE` | from PATH | Tool paths |
| `OLLAMA_HOST`, `MEDIANIMBUS_OLLAMA_MODEL` | | Optional local model summary |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `MEDIANIMBUS_OPENAI_MODEL` | | Optional OpenAI-compatible summary with your own key |
| `MEDIANIMBUS_WHISPER_MODEL` | `tiny.en` | With `pip install -e ".[speech]"` |

## Benchmarks

`python scripts/bench.py --out docs` on a 4-vCPU Linux container with FFmpeg 6.1 (local numbers, not targets):

| | |
| --- | --- |
| ![Job time](docs/images/bench-job-time.png) | ![API latency](docs/images/bench-api-latency.png) |

![Estimated vs measured cost](docs/images/bench-cost.png)

| Source length | 360p only | 360p + 720p |
| --- | --- | --- |
| 3 s | 1.3 s | 3.3 s |
| 6 s | 2.0 s | 5.3 s |
| 12 s | 2.9 s | 8.6 s |
| 24 s | 5.1 s | 14.9 s |

Wall time covers probe, encode, quality gate and publish. SSIM stays at 0.99 or above for every rendition; API p95
latency is 9-25 ms for the main routes with SQLite on local disk. The admission estimate is deliberately
conservative (orchestration, requests, storage, CDN and a contingency), so it sits far above the measured local
compute cost. Raw numbers: [docs/benchmarks.json](docs/benchmarks.json); method: [docs/benchmarks.md](docs/benchmarks.md).

## Experiments (E01-E08)

`medianimbus experiments` runs local versions of the plan's experiments and writes evidence files:

| Id | Plan experiment | What runs locally |
| --- | --- | --- |
| E01 | Duplicate and lost events | Synthetic S3 events, duplicate deliveries, concurrent commits, crash after start |
| E02 | Native media envelope | Portrait, high motion, silent, short, truncated and unsupported clips |
| E03 | HLS parity | Decode every segment, keyframe alignment across renditions, SSIM/PSNR |
| E04 | Cancellation races | Cancel during encode and at publish boundaries; no partial output |
| E05 | Speech and captions | Script alignment on synthetic speech vs true timelines (WER and timing) |
| E06 | Private playback | Two owners, tampered and expired grants, path escapes, deleted jobs |
| E07 | Spend and teardown | Concurrent admission against the cap, reservations released, delete inventory |
| E08 | Summary grounding | Instruction-like transcripts, citations to missing cues, model fallback |

Results and the limits of each local version: [docs/experiments.md](docs/experiments.md).

## Tests

```bash
pytest -q                     # 165 tests: unit, API, real FFmpeg pipeline, S3 via moto, AWS adapters, IaC checks
ruff check src tests scripts
cd web && npm test            # 24 web tests
python scripts/check_iac.py   # static guardrails on the Terraform and Step Functions definition
```

Tests that need FFmpeg's flite voice skip themselves if your FFmpeg lacks it.
CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs lint and tests on Python 3.11-3.13, the demo, the
experiments and a benchmark smoke run; the web typecheck, tests and build (and checks that the committed bundle is
current); the IaC checks with `terraform validate`; and a Docker build with a health check.

## Cloud design (Terraform, not applied)

[`infra/`](infra) holds the AWS version of the plan, written so it can be reviewed and validated without an account:

- **Modules:** `storage` (versioned, encrypted, private input and output buckets with lifecycle rules), `intake`
  (SQS with a DLQ and the intake Lambda with partial batch failures), `workflow` (Step Functions Standard), `compute`
  (ECS Fargate task for the worker), `cdn` (CloudFront with Origin Access Control, HTTPS only, signed URLs through a
  trusted key group), `identity` (Cognito user pool and app client), `observability` (alarms on the DLQ, failed executions and intake errors) and
  `budget` (AWS Budgets alert).
- **Sandbox environment** in `infra/terraform/envs/sandbox`: `deploy = false` by default, and every module is
  count-gated on it, so a stray `terraform apply` creates nothing.
- **State machine:** [`infra/stepfunctions/media-job.asl.json`](infra/stepfunctions/media-job.asl.json) mirrors the
  local workflow (claim fence, probe and plan, encode, validate, publish, captions, settle) with timeouts, heartbeats
  and catches.
- **Guardrails:** `scripts/check_iac.py` checks statically that there are no account ids or access keys in code, no
  `s3:*` grants, encryption and public-access blocks on every bucket, DLQs, log retention, an HTTPS-only CDN and a
  budget.

Nothing here has been deployed. Running it would need your own AWS account and a cost review; see
[docs/aws-deployment.md](docs/aws-deployment.md) for the runbook and teardown.

## Plan coverage

| Capability (plan) | Status here |
| --- | --- |
| MN-C001 Workspace identity and authorization | Local JWT issuer, scopes, owner isolation; Cognito in Terraform |
| MN-C002 Upload session and source identity | Built (SHA-256, immutable versions, idempotent commit, S3/MinIO backend) |
| MN-C003 Event intake and durable dispatch | Built (dedupe, quarantine, outbox, named executions, reconciler, Lambda handler) |
| MN-C004 Durable workflow and attempt fencing | Built locally; Step Functions definition included |
| MN-C005 Media inspection and eligibility | Built |
| MN-C006 Rendition planner | Built (deterministic recipe hash) |
| MN-C007 Isolated transcode execution | Subprocess with whitelisted protocols, timeouts and scratch reservation; Fargate task in Terraform |
| MN-C008 HLS packaging and quality verification | Built (decode, SSIM/PSNR, keyframes, skew) |
| MN-C009 Speech transcription adapter | Script alignment built; faster-whisper optional; Amazon Transcribe not wired |
| MN-C010 Caption normalization and editor | Built (API and web editor, revisions, review) |
| MN-C011 Evidence-linked media summaries | Built (extractive; Ollama/OpenAI optional; Bedrock not wired) |
| MN-C012 Atomic publication and artifact lineage | Built |
| MN-C013 Private playback and downloads | Built with HMAC grants; CloudFront signed URLs in Terraform |
| MN-C014 Job controls and failure recovery | Built |
| MN-C015 Cost estimation and admission | Built (rate cards, ledger, caps, kill switch); AWS Budgets in Terraform |
| MN-C016 Telemetry, evidence and audit | Built (Prometheus text, trace ids, audit, evidence export) |
| MN-C017 Retention, deletion and teardown | Built (sweep, inventory, verified delete); cloud teardown is a runbook |
| MN-C018 CLI, dashboard and reproducible deployment | Built (CLI, React app, Docker, compose, CI) |

## Known limits

- Single node: SQLite and a local worker. The plan's DynamoDB control-plane adapter is not built; the AWS Lambda
  handler and state machine show the contract only.
- Cost figures come from illustrative rate cards, not quotes, and no billing data is read.
- Captions without a script need the optional faster-whisper model; WER on real recordings has not been measured
  here (the plan asks for 20 licensed clips).
- The Terraform is parsed and policy-checked locally; `terraform validate` runs in CI. It has never been applied.

## Documentation

- [Architecture](docs/architecture.md): components, data model, state machine, failure handling
- [API reference](docs/api.md) · [Cost model](docs/cost-model.md) · [Experiments](docs/experiments.md) · [Benchmarks](docs/benchmarks.md)
- [AWS deployment runbook](docs/aws-deployment.md) (not applied) · [Decision records](docs/adr/)
- [Security](SECURITY.md) · [Changelog](CHANGELOG.md)

## License

MIT, see [LICENSE](LICENSE). Part of a portfolio of engineering projects: [github.com/Ariovistas](https://github.com/Ariovistas).

---

Part of [my software portfolio](https://ariovistas.github.io): projects across AI, security, cloud, DevOps, backend and web.
