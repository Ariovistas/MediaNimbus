# ADR 0002: Fence tokens and leases for worker attempts

**Status:** accepted (2026-12-17)

## Context
Workers can crash, stall or come back after being replaced. A stale worker that publishes would show a bundle that
no longer matches the job, and two workers publishing would leave two bundles.

## Decision
Each attempt gets a monotonically increasing fence token and a heartbeat lease. Every write a worker makes (state
change, receipt, publication) checks the fence in the same transaction. When a lease expires, recovery marks the
attempt `LOST` and starts one new attempt with a higher fence. Publication is a compare-and-swap that sets the
published pointer only if the fence still matches.

## Consequences
- A killed worker leaves nothing visible; its later writes are refused with `fenced_out` (demo steps 3-4, E04).
- Retries are bounded (two attempts per job, then `FAILED`).
- In AWS the same token travels in the Step Functions input and is checked by the DynamoDB condition.
