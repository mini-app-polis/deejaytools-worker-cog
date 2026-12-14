# ADR-0002: How the worker handles duplicate messages and reruns

**Date:** 2026-12-14
**Status:** Accepted

---

## Context

ecosystem-standards PY-013 asks a pipeline cog that can see the same input
twice to handle duplicates, and to record how. This worker can: SQS
delivers at least once, a message comes back after a failed run or a run
that hit its deadline, and a job whose lease ran out is claimed again,
possibly by another invocation. A Drive job run twice must not make two
files or report twice.

## Decision

Duplicates are handled at three layers, none of which keeps state in this
worker:

- **The queue.** api-deejaytools sends each message to
  deejaytools-worker-jobs.fifo with a deduplication id, so SQS drops a
  repeat sent inside its deduplication window.
- **The API's claims and leases.** A message only wakes the claim loop;
  the work is the API's row, and the API leases each job (and the folder
  sweep) to one claim at a time. A duplicate message that gets through
  finds nothing more to claim. A completion or failure answered
  `409 LEASE_LOST` is skipped: the job was claimed again, and its new
  holder reports it.
- **Drive appProperties.** Every job that creates a Drive file (a
  submission's copy, an FX original, a tagged FX file, an event's FX copy)
  tags it with an appProperty naming what it is for, and looks for a file
  already tagged so before it uploads or copies. A rerun after a lost
  lease or a failed report reuses that file instead of making a second one.
  Folders are found by name before one is made. Trash, rename and move
  leave the file in the same state however often they run.

## Consequences

- No dedup table or content hash in this worker: the API's claim is the
  single record of who holds a job.
- A new job kind that creates a Drive file must tag it and look for the
  tag first, as the existing kinds do.
