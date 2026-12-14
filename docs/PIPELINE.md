# Pipeline

## Where this cog fits

```
api-deejaytools ── adds a trash job / sweep is due, switch on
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

**`deejaytools.drive-job`** (`payload.job_type` must be `trash`):

1. `POST /v1/worker/drive-jobs/claim` → `{job}` or `{job: null}`.
   `{job: null}` ends the run.
2. Run the job: `trash` moves `job.file_id` to `<root>/_deprecated`
   (made if missing), removing its other parents; outside production it
   puts the file in the Drive trash instead. As api-deejaytools'
   `soft_delete`.
3. `POST /v1/worker/drive-jobs/{id}/complete`, or on any error
   `POST /v1/worker/drive-jobs/{id}/fail` with `{error, refused: false}`.
   The API retries with its backoff and attempt limit. Nothing is refused:
   the API's own trash runner refuses nothing either. A claimed kind this
   worker does not run is failed the same way.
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
