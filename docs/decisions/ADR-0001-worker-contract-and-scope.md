# ADR-0001: The worker's contract with api-deejaytools, and its first scope

**Date:** 2026-12-14
**Status:** Accepted

---

## Context

ecosystem-standards ADR-0020 (section 4) moves api-deejaytools' heavy work
to this worker: a Lambda function behind its own SQS FIFO queue, reaching
the jobs only through the API, as a named machine. api-deejaytools
ADR-0020 decides the API's side: the `/v1/worker` routes, the claims and
leases, one switch per job type, and the messages that wake the worker. It
starts the handover with the `trash` Drive job and the deleted-event
folder sweep, the two that make Drive calls and write nothing else.

## Decision

- **Scope.** This worker runs the `copy`, `rename`, `move`, `trash`,
  `share_event_folder`, `unshare_event_folder`, `share_song`,
  `move_user_shares`, `build_fx_song`, `retag_fx_song` and
  `place_event_fx` Drive jobs and the folder sweep, and nothing else.
  (The others joined after `trash`: their claim carries a `context` with
  what the API's runner would pass to Drive, and a `copy`,
  `share_event_folder`, `move_user_shares` or FX job is completed with its
  result. A `build_fx_song` fetches the bytes its upload staged through the
  API.)
  Each further job type joins in its own change, together with the API's
  `WORKER_KINDS` and its contract.
- **The contract is api-deejaytools'.** `tests/contract/fixtures/
  worker_contract.json` is a copy of api-deejaytools'
  `tests/fixtures/worker_contract.json`. This repository's contract tests
  play every pinned interaction against the real client; the API's tests
  hold the API to the same file. A change is made in both repositories.
- **Messages only wake.** A `deejaytools.drive-job` message runs the claim
  loop (every due job of the worker's kinds, not only the one named); a
  `deejaytools.folder-sweep` message runs the sweep. An unknown type,
  version or job kind is unprocessable and dead-letters.
- **Mirror the API's runners.** The Drive work is the API's own (its
  `services/drive.py`, the share runners in
  `services/drive_jobs/share_jobs.py` and the FX runners in
  `services/drive_jobs/fx_jobs.py`), through the fleet's `DriveFacade`,
  so a job runs the same whichever side runs it. An FX file's tags are
  written with common-python-utils' `AudioTagger` (the `mp3` extra), never
  a copy of the API's tagger: the same fields and comment, though not the
  same bytes. Drive's refusals of a
  share, which the API's runner refuses, are reported `refused` and fail at
  once; every other failure is reported unrefused, and the API retries it
  with its backoff and attempt limit.
- **Switch off is not a failure.** `409 NOT_HANDED_TO_WORKER` ends the run
  quietly; `409 LEASE_LOST` skips the job or sweep, whose new holder
  reports it.
- **Run reports are logged.** Run reports go to api-kaianolevine-com's
  `/v1/notify`, and this worker's only key is api-deejaytools'. Each run's
  report is built with `CogReporter` and logged instead.

## Consequences

- Production behaves as before until a switch is set in api-deejaytools;
  setting it back is the rollback, and a job this worker held is reclaimed
  when its lease runs out.
- The worker needs the Drive root, `GOOGLE_DRIVE_PARENT_FOLDER_ID`, which
  the sweep's claim does not carry, as a setting of its own.
- A failed run is visible in CloudWatch, Sentry and, after its receives,
  the dead-letter alarm, but not in the Discord runs channel.
