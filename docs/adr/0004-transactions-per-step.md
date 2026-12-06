# 4. A transaction per step, not snapshot-and-restore

**Status:** accepted

## Context

An earlier version of this system protected the database by snapshotting it before a job and
restoring the snapshot if the job failed. That is simple, but restoring a whole-database
snapshot also erases everything written by others while the job ran, such as batches
accepted by intake during a 40-minute run.

## Decision

Each step either runs in one transaction (prices, score) or commits per item and is
idempotent (summaries, keyed by a hash of their inputs). A failing step rolls back only its
own work. Backups are still taken before the daily job, for disaster recovery, not as the
undo mechanism.

## Consequences

- Intake can accept batches while a job runs, and nothing it accepts can be lost to a
  rollback.
- Steps must be safe to rerun.
- Steps that read several tables read them in one snapshot, so a batch committed meanwhile is
  seen entirely or not at all.
