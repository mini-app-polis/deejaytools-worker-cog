# Pipeline

## Where this cog fits

```
api-deejaytools ── adds a Drive job of a worker kind / sweep is due, switch on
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
`move_user_shares`):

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

   Clerk test addresses (`+clerk_test@`) are never shared with. A Drive
   error during `copy`, `move` or making a shared folder drops the folder
   cache, so the retry looks the folders up again.
3. `POST /v1/worker/drive-jobs/{id}/complete`, which the API records: a
   `copy` with `{result: {file_id, reused}}`, a `share_event_folder` with
   `{result: {folder_id}}`, a `move_user_shares` with `{result: {moved}}`,
   one entry per folder and song file (`kind` `folder` or `song_file`,
   `file_id`, `removed` and, for a song file, `shared`); the others with no
   body. On an error, `POST /v1/worker/drive-jobs/{id}/fail` with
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

**Either route** answering `409 NOT_HANDED_TO_WORKER` means the switch is
off: the run logs it and ends without failing. `409 LEASE_LOST` means the
claim ran out and someone else holds the job or sweep: it is skipped.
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
