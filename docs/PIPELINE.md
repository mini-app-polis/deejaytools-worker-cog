# Pipeline

## Where this cog fits

```
api-deejaytools ── adds a Drive job of a worker kind / sweep, a song step or a song build is due, switch on
      │  SQS message (deejaytools-worker-jobs.fifo, one message group)
      ▼
deejaytools-worker-cog (Lambda, reserved concurrency 1)
      │  POST /v1/worker/…  (Bearer DEEJAYTOOLS_WORKER_COG_API_KEY)
      ▼
api-deejaytools ── claims, leases, retries, next to the rows
      │
deejaytools-worker-cog ── Drive work through DriveFacade
```

api-deejaytools is the only producer. A message only wakes the worker: the
job is the API's row, and a send that failed leaves it for the next claim.

## Message → routes

**`deejaytools.drive-job`** (`payload.job_type` one of `copy`, `rename`,
`move`, `trash`, `share_event_folder`, `unshare_event_folder`, `share_song`,
`move_user_shares`, `build_fx_song`, `retag_fx_song`, `place_event_fx`):

1. `POST /v1/worker/drive-jobs/claim` → `{job}` or `{job: null}`.
   `{job: null}` ends the run. Every kind but `trash` carries a `context`:
   what the API's runner would pass to Drive.
2. Run the job, as api-deejaytools' runner does (its `services/drive.py`).
   Folder names are sanitized as the API's are; the destination is
   `<root>/<season_year>/Events/<event_name>/<division>[/<subfolder>]`,
   each folder made if missing (`subfolder` `""` is the division folder).
   - `copy`: a file in the destination tagged
     `deejaytools_submission_id=<submission_id>` is reused; otherwise
     `source_file_id` is copied there as `filename`, with that tag (outside
     production also tagged as a test file).
   - `rename`: `file_id` is renamed `filename`, unless it already is.
   - `move`: `file_id` is moved into the destination, out of every other
     folder, and renamed `filename`.
   - `trash`: `job.file_id` moves to `<root>/_deprecated` (made if
     missing), removing its other parents; outside production it goes to
     the Drive trash instead.

   - `share_event_folder`: `<root>/<season_year>/Events/<event_name>` is
     made if missing and `email` given reader access, with no notification
     email.
   - `unshare_event_folder`: every reader permission `email` holds directly
     on each of `folder_ids` is removed.
   - `share_song`: the partner's `email` is given reader access to
     `file_id`. Best effort: an address Drive refuses is logged and the job
     still completes.
   - `move_user_shares`: `previous_email`'s reader permissions are removed
     from each of `folder_ids`; each of `song_file_ids` is shared with
     `email` (best effort) and `previous_email`'s reader permissions on it
     removed.

   The FX kinds keep the API's FX layout: the pool's tagged files in
   `<root>/FX/` (`FX/_event_only/` for a song uploaded for one event), the
   untouched uploads in `<root>/FX/_originals/`, and each event's copies in
   `<root>/<season_year>/Events/<event_name>/FX/<category>[/<subcategory>]`.
   Each new file carries a Drive tag (an appProperty) a rerun finds it by
   first, so a retry never makes a second file; outside production each is
   also tagged as a test file.
   - `build_fx_song`: `GET /v1/worker/drive-jobs/{id}/staged` returns the
     bytes the upload staged (`application/octet-stream`); they are stored
     as they arrived in `FX/_originals` as `filename` (`mime_type`), tagged
     `deejaytools_fx_song_id=<fx_song_id>`. Nothing staged any more (the
     API's `404`: the song was removed meanwhile) fails the job, and the
     API's next claim finds nothing to do.
   - `retag_fx_song`: `source_file_id` (the original) is downloaded and
     tagged with common-python-utils' `AudioTagger` (`mini_app_polis.mp3`):
     `tags.title`, `tags.artist`, `tags.genre` (`_FX_`), and a comment with
     the title, artist and album the original carries
     (`title=…,artist=…,album=…`); MP3 is saved as ID3v2.3. A file it
     cannot tag is stored untagged, as the API's tagger does. The result
     goes in the pool as `filename`, tagged `deejaytools_fx_tagged=<tag>`.
   - `place_event_fx`: `source_file_id` (the tagged file) is copied into
     the event's folder for its category (`subcategory` `""` is the
     category folder), as `filename`, tagged
     `deejaytools_event_fx_copy=<tag>`.

   Clerk test addresses (`+clerk_test@`) are never shared with. A Drive
   error during `copy`, `move` or making a shared folder drops the folder
   cache, so the retry looks the folders up again.
3. `POST /v1/worker/drive-jobs/{id}/complete`, which the API records: a
   `copy` with `{result: {file_id, reused}}`, a `share_event_folder` with
   `{result: {folder_id}}`, a `move_user_shares` with `{result: {moved}}`,
   one entry per folder and song file (`kind` `folder` or `song_file`,
   `file_id`, `removed` and, for a song file, `shared`); a `build_fx_song`
   with `{result: {original_file_id}}`, a `retag_fx_song` with
   `{result: {file_id, tagged_with, replaces}}` (the claim's `tagged_with`
   and `replaces`), a `place_event_fx` with
   `{result: {file_id, folder_id, source_file_id}}` (the claim's
   `source_file_id`); the others with no body. A file the API cannot
   record (it lost a race) is queued by the API for trashing. On an error, `POST /v1/worker/drive-jobs/{id}/fail` with
   `{error, refused}`. Drive's refusals of a `share_event_folder`
   (`invalidSharingRequest`, `appNotAuthorizedToChild`, an address Drive
   cannot share with) are `refused: true`, which fails the job at once, as
   the API's runner refuses it; reasons name the user id, never the
   address. Any other error is `refused: false`, and the API retries it with
   its backoff and attempt limit. A claimed kind this worker does not run,
   or a claim missing its context, is failed the same way.
4. Back to 1, until no job is due or less than a minute is left before the
   run's deadline.

**`deejaytools.folder-sweep`**:

1. `POST /v1/worker/folder-sweep/claim` → `{claim}` with `claim_id`,
   `limit` and `keep` (each event's `{season, name}` as folder names), or
   `{claim: null}` while another claim holds the lease (the run ends).
2. List `<root>/<season>/Events/<event>/`. Skip each folder in `keep`; trash
   each other one that holds no untrashed file anywhere below it, deepest
   folder first, until `limit` are trashed.
3. `POST /v1/worker/folder-sweep/{claim_id}/complete` with `{trashed}`.
   On a Drive error the claim is released with the count so far and the
   message comes back; the next sweep picks up where this one stopped.

**`deejaytools.song-length`**, **`deejaytools.audio-check`**,
**`deejaytools.waveform`** (`payload` `{job_type, song_id}`; `job_type`
`song_length`, `audio_check` or `waveform`): the step's claim loop, under
`/v1/worker/song-lengths`, `/v1/worker/audio-checks` or
`/v1/worker/waveforms`. The song named only woke the worker.

1. `POST /v1/worker/<step>/claim` → `{claim}` with `claim_id`, `song_id`
   and `drive_file_id`, or `{claim: null}` (the run ends). An audio check's
   claim adds `extension` (null: read it from the bytes, as the API's
   upload does) and `peaks`, a waveform's `suffix` and `peaks`.
2. Download `drive_file_id` and measure it as the API's scheduler step does
   (`audio.py`, ported from the API's `services/song_lengths.py` and
   `services/audio_checks.py`):
   - song length: the file's headers, read by mutagen (no decode).
   - audio check: the file, written as `song.<extension>`, is probed and
     then measured by one `ffmpeg` pass of `ebur128=peak=true` over its
     first audio stream, whose second output writes 8 kHz mono PCM for
     `peaks` waveform points (each stretch's peak and RMS level, 0 to 1).
     The API probes with `ffprobe`; the Lambda's FFmpeg layer has no
     `ffprobe`, so the worker reads the same codec, container, sample
     rate, bit depth, channels, bitrate and duration from the input summary
     `ffmpeg -i` prints. The bitrate comes out in whole kb/s (truncated) and
     the duration in hundredths of a second; the rest are ffprobe's values.
   - waveform: the file, written as `song<suffix>`, decoded once to the
     same PCM, with no loudness filter.
3. `POST /v1/worker/<step>/{claim_id}/complete`: a length with
   `{duration_ms}`; an audio check with every measurement (null where not
   measured), `extension`, and `error` when FFmpeg could not measure the
   file, as the API stores a check whose measuring failed; a waveform with
   `{waveform_peaks, waveform_rms}`. The API records it with the step's
   own code (and, for an audio check, adds SH Labs' AI detection inside the
   request, so that one call may take minutes).
   `POST /v1/worker/<step>/{claim_id}/fail` with `{error}` when the file
   cannot be downloaded, a length cannot be read from its headers, or a
   waveform cannot be decoded: the API stamps the song as tried, and tries
   it again a day later.
4. Back to 1, until no song is due or less than a minute is left.

**`deejaytools.song-build`** (`payload` `{job_type: "song_build",
song_id}`): the build's claim loop, under `/v1/worker/song-builds`. The
song named only woke the worker.

1. `POST /v1/worker/song-builds/claim` → `{claim}` or `{claim: null}` (the
   run ends). The claim holds the build's own claim and lease
   (`lease_expires_at`) and names the reserved `filename` and `mime_type`,
   the `folder_id` to upload into, the `tags` (`title`, `artist`, `year`,
   `genre`), the `app_properties` to store as given, the addresses to
   share with (`share_with`) and `drive_file_id`, the file already
   recorded for the song (null: none).
2. With `drive_file_id` null:
   - `POST /v1/worker/song-builds/{claim_id}/renew`, then
     `GET /v1/worker/song-builds/{claim_id}/staged` (octet-stream).
   - Read the length from the bytes' headers (mutagen), as the API's build
     does, then tag them with common-python-utils' `AudioTagger` in a
     temporary file named with the filename's extension: the claim's tags
     and a comment recording the tags the file arrived with. A file that
     cannot be tagged is uploaded as it is, as the API's tagger leaves it.
   - Renew again, upload the tagged bytes into `folder_id` as `filename`
     with `app_properties`, and `POST /v1/worker/song-builds/{claim_id}/
     drive-file` with `{file_id}` as soon as the upload returns. The API
     answers with the file it keeps (the one posted, or one recorded
     meanwhile, the other queued for trashing).
   With `drive_file_id` set, nothing is fetched or uploaded: a crash after
   the upload is retried with the file the API recorded or found by its
   appProperty, and the length is left to the song-length step.
3. Give each address in `share_with` reader access to the file (best
   effort, as a `share_song` job: a refused address is logged).
4. `POST /v1/worker/song-builds/{claim_id}/complete` with `{duration_ms}`
   (null when not read). The API records the song as its build does.
   Any error fails the build: `POST /v1/worker/song-builds/{claim_id}/fail`
   with `{error}`, and the API retries it with the build's backoff,
   keeping any recorded file.
5. Back to 1, until no build is due or less than a minute is left.

**Any route** answering `409 NOT_HANDED_TO_WORKER` means the switch is
off: the run logs it and ends without failing. `409 LEASE_LOST` means the
claim ran out and someone else holds the job, sweep, song or build (also
when a build fetches its staged bytes or renews its lease): it is skipped.
Any other error answer fails the message, which comes back and, after
three receives, dead-letters.

## Failure and retry

- The handler names a failed record in `batchItemFailures`; SQS redelivers
  it. Three receives, then the dead-letter queue and its alarm (infra).
- A run is stopped 30 seconds before the function's timeout
  (`mini_app_polis.lambda_worker.deadline`); a job it held is reclaimed by
  the API when its lease runs out.
- Drive's transient errors are retried by `DriveFacade`; api-deejaytools'
  502/503/504 and transport errors by the client, three attempts.

## Run reports

One `RunReport` per message (`CogReporter`, repo `deejaytools-worker-cog`),
under the SQS message id, logged at the end of the run: INFO when clean,
WARNING when it flagged something. It is not posted to
api-kaianolevine-com's `/v1/notify`: this worker's only key is
api-deejaytools'.
