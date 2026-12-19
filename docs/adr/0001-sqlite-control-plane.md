# ADR 0001: SQLite as the local control plane

**Status:** accepted (2026-12-17)

## Context
The plan's control plane is DynamoDB with conditional writes. The project must run on one machine with no cloud
account, and its correctness rests on atomic state changes: a transition, its revision bump, its timeline event and
its outbox row must happen together.

## Decision
Use one SQLite database in WAL mode. Every change is a `BEGIN IMMEDIATE` transaction; every job update is
`UPDATE ... WHERE id=? AND revision=?`, which is the same compare-and-swap a DynamoDB condition expression gives.

## Consequences
- The invariants (one job per upload, one publication per job, fenced attempts, caps never exceeded) are tested for
  real, including under concurrency.
- It is single-node. A DynamoDB adapter would have to keep the same operations and pass the same tests; it is not
  built.
