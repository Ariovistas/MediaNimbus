# Cost model

MediaNimbus never spends money on its own: locally it runs on your machine. It still prices every job as if it ran
on the plan's AWS design, so the admission rule, the ledger and the kill switch behave the way they would in a
sandbox account. **All rates are illustrative, not quotes.**

## Rate cards

Rate cards are JSON files in `src/medianimbus/ratecards/`:

| Card | Region | Use |
| --- | --- | --- |
| `local-illustrative` | `local` | Default; AWS-shaped rates so local runs show a rough cloud cost |
| `aws-us-east-1-illustrative` | `us-east-1` | Planning a sandbox run; recheck every rate before any deployment |

Each card has `as_of` and `valid_until` dates. Admission refuses a card past `valid_until` (`rate_card_stale`) or
for another region than the environment (`rate_card_region`). Every estimate records the card's content hash, so a
later reader knows exactly which rates produced it.

## The estimate

```text
encode_s      = sum(duration x encode_rtf[rendition]) + 20 s probe and startup
compute       = (vCPU x vcpu_hour + GB x gb_hour) x encode_s / 3600
storage       = output GB x s3_gb_month            (output from the planned bitrates)
requests      = (segments + manifests) x s3_put_per_1000 / 1000
orchestration = transitions_per_job x sfn_per_1000_transitions / 1000
speech        = minutes x transcribe_per_minute    (only when captions are requested)
model         = tokens x model rates               (only for a model summary)
cdn           = output GB x playback_views_per_job x cdn_gb
total         = sum of the above + contingency_pct
```

All arithmetic is `Decimal`, rounded to millionths of a dollar. No free tier is assumed.

Example (`local-illustrative`, 12-second 720p source, 360p + 720p, captions): **$0.003655**, of which compute is
$0.001207. The measured local compute for the same job (wall time x the card's hourly worker rate) was about
$0.0002, because a local 4-vCPU encode is much faster than the card's conservative real-time factors.

## Admission and the ledger

At commit, admission checks, in order: the kill switch, the upload rate limit, the rate card, the job cap
(`MEDIANIMBUS_MAX_JOBS`) and the budget cap (`MEDIANIMBUS_BUDGET_CAP`):

```text
admit if admitted_jobs < max_jobs and reserved + estimate <= cap
```

The check and the reservation happen in one `BEGIN IMMEDIATE` transaction, so concurrent commits can never reserve
past the cap (experiment E07 fires 12 concurrent commits at a cap that fits 4).

The ledger records each money movement as a row:

| Kind | When |
| --- | --- |
| `reserve` | Job admitted; the estimate is held against the budget |
| `measure` | Job finished; wall time priced with the same card |
| `release` | Job finished, failed, was cancelled or deleted; the reservation is returned |

The dashboard's **Cost** tab and `GET /v1/jobs/{id}/cost` show the estimate by component, the ledger lines and the
budget. `GET /metrics` exposes the reserved amount.

## Kill switch

`medianimbus admission off` (or the switch on the Settings screen, or `PUT /v1/settings/admission`) stops new
commits with 429 `admission_disabled`. Work already admitted finishes. In the cloud design the same flag would sit
in front of the Step Functions start, and an AWS Budgets alert (in `infra/terraform/modules/budget`) would page
someone; the app-level cap stays the hard stop because billing alerts lag.
