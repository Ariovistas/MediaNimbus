# Changelog

All notable changes to MediaNimbus. Dates are UTC.

## 1.0.0 (2026-12-18)

The full local build of the design plan: every plan capability (MN-C001 to MN-C018) has a working local version,
and the AWS design is included as Terraform and a Step Functions definition that are checked but never applied.

### Added
- **Identity:** HS256 JWT access tokens from a local issuer with `media.read` / `media.write` scopes, issuer,
  audience and expiry checks; `medianimbus token`; dev `mn_` tokens limited to the local profile; scope errors
  return 403 `missing_scope`.
- **Event intake:** S3 `ObjectCreated` parsing, dedupe on bucket/key/version/sequencer, quarantine for malformed
  events, output-bucket events ignored; `medianimbus events` replay; an SQS-batch Lambda handler with partial
  batch failures.
- **Durable dispatch:** transactional outbox, a local workflow engine with named executions (Step Functions
  semantics), `medianimbus reconcile` for stranded work and lost start responses.
- **Quality gate:** SSIM and PSNR against the source, keyframe-aligned segment starts across renditions, audio/video
  start skew; jobs below the floor fail, below the warning line publish as `READY_WITH_WARNINGS`.
- **Speech:** script alignment against detected speech with FFmpeg `silencedetect` (no model needed), a synthetic
  speech fixture with its true timeline, WER helpers, optional faster-whisper.
- **Captions:** immutable revision history with content hashes, owner review status, summaries that say when they
  rest on unreviewed machine captions.
- **Cost control:** versioned, hashed rate cards (local and illustrative AWS us-east-1) with staleness and region
  checks, a Decimal ledger (reserve, release, measure), kill switch, upload rate limit.
- **Storage:** an S3 source store (boto3) that works with AWS, MinIO or moto, and refuses unversioned buckets.
- **Operations:** Prometheus `/metrics`, audit log, `medianimbus evidence`, retention sweep, delete inventory,
  schema migrations, scratch-space reservation before encoding.
- **Web app:** React + TypeScript + Vite dashboard (library, upload with browser-side SHA-256, job overview with an
  hls.js player and quality gate, captions editor, summary, cost, delete, settings, audit) built into the package.
- **Demo:** 13 steps and 20 checks, now including speech, JWT scopes, event replay, the kill switch and metrics.
- **Experiments:** local versions of the plan's E01-E08 with JSON evidence.
- **Benchmarks:** `scripts/bench.py` with job-time, API latency and cost charts.
- **Infrastructure as code:** Terraform modules (storage, intake, workflow, compute, cdn, identity, observability,
  budget), a sandbox environment with `deploy = false`, the Step Functions definition, and `scripts/check_iac.py`.
- **Packaging:** Dockerfile (non-root, read-only root filesystem friendly, health check), docker-compose with
  MinIO and Ollama profiles, Makefile, GitHub Actions CI (Python 3.11-3.13, web, IaC, Docker).
- **Docs:** architecture, API, cost model, experiments, benchmarks, AWS runbook, decision records.
- **Tests:** from 41 to 165 Python tests, plus 24 web tests.

### Fixed
- `/metrics` raised an error once work was queued, because outbox gauges were nested dictionaries.
- A budget refusal no longer rolls back its own audit record.
- Turning admission off requires an admin outside the local profile.
- hls.js is bundled with the app instead of loaded from a CDN, so the strict content security policy holds.

## 0.1.0b1 (2026-12-17)

First beta: the plan's "Start here" slice plus parts of WP1-WP3, running fully locally.

- Upload sessions with declared size and SHA-256, immutable source versions, idempotent commit.
- SQLite job store with revisioned state machine, event timeline, transactional outbox, fenced attempts and leases.
- Real FFmpeg probe, eligibility checks, deterministic 360p/720p rendition planning, HLS packaging, poster.
- Independent validation (playlists, segment files, decode errors, decoded frame counts, durations, sizes).
- Atomic publication with a compare-and-swap on the attempt fence; crash recovery with bounded retries.
- Cancel, retry, delete with verified cleanup and tombstones.
- Signed, expiring playback grants; owner isolation.
- Caption import and edit with normalization and revision checks; evidence-linked summaries.
- Illustrative cost estimates, budget cap and job cap admission.
- FastAPI API, dashboard, CLI and a scripted demo.
