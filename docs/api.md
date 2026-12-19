# API reference

The server publishes OpenAPI at `/docs` (Swagger UI) and `/openapi.json`. This page adds the rules that the schema
does not show.

## Authentication

Send `Authorization: Bearer <token>`. Two kinds of token work:

- **Signed access tokens** (`medianimbus token --scopes media.read --ttl 600`): HS256 JWTs with `iss`, `aud`, `sub`,
  `exp`, `jti` and `scope`. A wrong signature, issuer, audience or an expired token gives 401.
- **Dev tokens** (`mn_...`, printed by `medianimbus init`): both scopes, local profile only.

| Scope | Routes |
| --- | --- |
| `media.read` | `GET` routes, `POST /v1/jobs/{id}/playback`, `/metrics` |
| `media.write` | Uploads, commit, cancel, retry, delete, caption edits and review, admission |

A missing scope gives 403 `missing_scope`. Jobs of another owner always answer 404.

## Errors

Every error is `application/problem+json`:

```json
{
  "code": "stale_revision",
  "title": "job is at revision 7, not 5",
  "status": 412,
  "trace_id": "4f1c2a9e0b7d4c55",
  "retryable": false
}
```

The same `trace_id` is in the `X-Trace-Id` response header and in the audit log.

Codes by status:

| Status | Codes |
| --- | --- |
| 400 | `checksum_mismatch`, `rights_not_acknowledged`, `if_match_required`, `bucket_not_versioned` |
| 401 | `unauthenticated` |
| 403 | `missing_scope`, `admin_only` |
| 404 | `not_found` (also for other owners' jobs) |
| 409 | `not_ready`, `invalid_transition`, `not_cancellable`, `not_retryable`, `job_active`, `no_captions`, `upload_committed`, `upload_expired`, `idempotency_mismatch`, `rate_card_stale`, `rate_card_region`, `fenced_out` |
| 412 | `stale_revision` (an out-of-date `expected_revision` or `If-Match`) |
| 413 | `limit_exceeded` (upload larger than declared or than the limit) |
| 422 | media envelope: `unsupported_codec`, `unsupported_container`, `too_long`, `too_large`, `too_many_pixels`, `unsupported_frame_rate`, `unreadable_media`, `source_changed`, `scratch_insufficient`, `validation_failed`, ... |
| 429 | `budget_refused`, `admission_disabled`, `rate_limited` |

Envelope and validation codes also appear in a failed job's `error` field, since they are found by the worker.

## Upload and commit

```bash
TOKEN=mn_...   # from medianimbus init
SHA=$(sha256sum clip.mp4 | cut -d' ' -f1); SIZE=$(stat -c%s clip.mp4)
curl -s -X POST localhost:8040/v1/uploads -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: clip-1' \
  -d "{\"filename\":\"clip.mp4\",\"size\":$SIZE,\"sha256\":\"$SHA\",\"profile\":\"standard\",\"options\":{\"speech\":true,\"rights_acknowledged\":true}}"
# -> {"upload_id": "up_...", ...}
curl -s -X PUT localhost:8040/v1/uploads/up_.../content -H "Authorization: Bearer $TOKEN" --data-binary @clip.mp4
# -> {"version_id": "v_...", "sha256": "..."}
curl -s -X POST localhost:8040/v1/uploads/up_.../commit -H "Authorization: Bearer $TOKEN"
# -> 202 {"job_id": "job_...", "state": "QUEUED", ...}
```

`options.script` may carry the text the speaker reads; captions are then timed to the detected speech.

## Jobs

- `GET /v1/jobs` lists the caller's jobs; `GET /v1/jobs/{id}` adds attempts, renditions, the quality report,
  warnings, the error and the published manifest hash.
- `POST /v1/jobs/{id}/cancel` and `/retry` take `{"expected_revision": n}`; a stale revision gives 412.
- `GET /v1/jobs/{id}/delete-inventory` lists the prefixes and files deletion removes and what it keeps (the
  tombstone and ledger lines). `DELETE /v1/jobs/{id}` returns a receipt; repeating it returns the same receipt.

## Playback

`POST /v1/jobs/{id}/playback` returns:

```json
{"manifest_url": "/play/<grant>/master.m3u8", "poster_url": "/play/<grant>/poster.jpg",
 "captions_url": "/v1/jobs/<job_id>/captions.vtt?grant=<grant>", "expires_at": 1797675300.0}
```

The grant is HMAC-signed for this job, owner and manifest hash, and expires after 15 minutes. Each `/play` request
checks it against the current published pointer, so a deleted or re-published job stops serving at once. Only files
in the manifest are served; anything else, including path escapes, answers 404.

## Captions

- `GET /v1/jobs/{id}/transcript` returns the cues, the current revision, its source, `review_status` and content hash.
- `PUT /v1/jobs/{id}/captions` takes `{"cues": [...]}` or `{"vtt": "..."}` and needs `If-Match: "<revision>"`.
  The server normalizes line length, reading speed and overlaps and returns what changed.
- `POST /v1/jobs/{id}/captions/review` marks the current revision reviewed (also needs `If-Match`).
- `GET /v1/jobs/{id}/captions/revisions` lists every revision with its author, source and content hash.

## Summary

`GET /v1/jobs/{id}/summary?engine=extractive|ollama|openai` returns claims, each with the caption cue ids and the
time range it rests on. If the model fails, or its output cites a missing cue or makes a claim with no citation,
the response falls back to the extractive summary with a `warning` that says why. A `note` appears while the
captions are unreviewed machine output.

## Admin and operations

- `GET /v1/settings`: budget, rate card, limits, quality thresholds, admission state.
- `PUT /v1/settings/admission` with `{"enabled": false}` is the kill switch (admin outside the local profile).
- `GET /v1/audit`: who did what, with trace ids.
- `GET /metrics`: Prometheus text (jobs by state, outbox depth and age, intake outcomes, auth denials, durations).
- `GET /healthz`, `GET /readyz`: no authentication.
