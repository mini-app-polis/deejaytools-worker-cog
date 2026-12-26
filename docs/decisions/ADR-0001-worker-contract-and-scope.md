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
  `place_event_fx` Drive jobs, the folder sweep, and the song lengths,
  audio checks and waveform backfill (api-deejaytools ADR-0020, group 4),
  and song builds (group 5), and nothing else.
  (The others joined after `trash`: their claim carries a `context` with
  what the API's runner would pass to Drive, and a `copy`,
  `share_event_folder`, `move_user_shares` or FX job is completed with its
  result. A `build_fx_song` fetches the bytes its upload staged through the
  API. The song steps have no job row: each claims one song at a time,
  leased to the claim, and completes with what the worker measured. A song
  build is claimed with the build's own claim and lease, renewed while the
  worker works; the worker tags and uploads the staged bytes, records the
  file id as soon as the upload returns, and never uploads for a claim
  that names a file already.)
  Each further job type joins in its own change, together with the API's
  `WORKER_KINDS` and its contract.
- **The contract is api-deejaytools'.** `tests/contract/fixtures/
  worker_contract.json` is a copy of api-deejaytools'
  `tests/fixtures/worker_contract.json`. This repository's contract tests
  play every pinned interaction against the real client; the API's tests
  hold the API to the same file. A change is made in both repositories.
  A live suite also calls the routes on the deployed development API, only
  in ways it refuses (an unknown key, a claim that does not exist), so it
  never takes work from the development worker.
- **Messages only wake.** A `deejaytools.drive-job` message runs the claim
  loop (every due job of the worker's kinds, not only the one named); a
  `deejaytools.folder-sweep` message runs the sweep; a
  `deejaytools.song-length`, `deejaytools.audio-check` or
  `deejaytools.waveform` message runs that step's claim loop, and a
  `deejaytools.song-build` message the build's (every due song, not only
  the one named). An unknown type,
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
- **Measure as the API measures.** The song steps' measurements are the
  API's own, ported into `audio.py`: the length from the file's headers
  (mutagen, from the `mp3` extra), the audio check's `ebur128` pass and
  waveform PCM, and the waveform's arithmetic. Whether a check meets the
  standard stays the API's (its ADR-0019), judged when a check is read.
  One difference: the API reads the format and stream with `ffprobe`, and
  the Lambda's FFmpeg layer ships `ffmpeg` only, so the worker reads them
  from `ffmpeg -i`'s input summary. Codec, container, sample rate, bit
  depth and channels are the same; the bitrate is whole kb/s (truncated,
  so an "at least" rule judges it the same) and the duration hundredths of
  a second. A measurement that failed is completed with its `error`, as
  the API stores its own; a file that cannot be downloaded is failed.
- **Switch off is not a failure.** `409 NOT_HANDED_TO_WORKER` ends the run
  quietly; `409 LEASE_LOST` skips the job, sweep or song, whose new
  holder reports it.
- **Run reports are logged.** Run reports go to api-kaianolevine-com's
  `/v1/notify`, and this worker's only key is api-deejaytools'. Each run's
  report is built with `CogReporter` and logged instead.

## Consequences

- Production behaves as before until a switch is set in api-deejaytools;
  setting it back is the rollback, and a job this worker held is reclaimed
  when its lease runs out.
- The audio checks and waveforms need FFmpeg on the function: infra's
  FFmpeg layer at `/opt/bin/ffmpeg` (`FFMPEG_PATH` to run another).
- The worker needs the Drive root, `GOOGLE_DRIVE_PARENT_FOLDER_ID`, which
  the sweep's claim does not carry, as a setting of its own.
- A failed run is visible in CloudWatch, Sentry and, after its receives,
  the dead-letter alarm, but not in the Discord runs channel.
