# deejaytools-worker-cog

api-deejaytools' heavy jobs, run on AWS Lambda behind their own SQS FIFO
queue (`deejaytools-worker-jobs.fifo`), as ecosystem-standards ADR-0020
section 4 decides. The worker reaches its jobs only through api-deejaytools'
`/v1/worker` routes, as a named machine: it claims a job, does the Drive
work, and reports the outcome. Claims, leases and retries stay in the API.

## What this cog does

Two things, each handed over by its own switch in api-deejaytools
(`WORKER_DRIVE_JOBS`, `WORKER_FOLDER_SWEEP`); with a switch off the API runs
that work itself, as before:

- **Drive jobs of the kinds `copy`, `rename`, `move`, `trash`,
  `share_event_folder`, `unshare_event_folder`, `share_song`,
  `move_user_shares`, `build_fx_song`, `retag_fx_song` and
  `place_event_fx`.** It claims every due job and does what the API's
  runner would: copies a submission's song into its event's division folder
  (reusing a copy already tagged for the submission), renames or moves that
  copy, moves a file to `<root>/_deprecated` (outside production, to the
  Drive trash), gives an address reader access to an event's folder or a
  song's file or takes it away, or moves a person's access from their old
  address to their new one. For FX music it stores an upload's staged
  bytes, as they arrived, in `<root>/FX/_originals/`, writes a song's tagged
  file into the FX pool from its original (common-python-utils'
  `AudioTagger`), and copies a tagged file into an event's FX folder for its
  category; each FX file is found again by its Drive tag on a retry. Then
  it completes the job (a copy with its copy's id, a folder share with its
  folder, a moved address with each share it moved, an FX job with the file
  it stored) or fails it, refused when Drive refuses the share.
- **The deleted-event folder sweep.** It claims the sweep, lists the event
  folders `<root>/<season>/Events/<event>/`, and trashes those no event
  maps to and that hold no file, up to the limit the claim gives.

Nothing else yet: song builds, the other Drive job kinds, song lengths,
audio checks and the waveform backfill move here later, each in its own
change ([ADR-0001](docs/decisions/ADR-0001-worker-contract-and-scope.md)).

## Inputs

One SQS message per run, sent by api-deejaytools:

| Message | Payload | Runs |
|---|---|---|
| `deejaytools.drive-job` (version 1) | `{job_type, job_id}`, `job_type` one of the Drive job kinds above | The claim loop: every due job of the worker's kinds |
| `deejaytools.folder-sweep` (version 1) | `{job_type: "folder_sweep"}` | The folder sweep |

Any other type, version or job kind is an unprocessable message: it
dead-letters. See [docs/PIPELINE.md](docs/PIPELINE.md).

## Outputs

- Submission copies made, renamed and moved under
  `<root>/<season>/Events/<event>/<division>/`; FX originals, tagged FX
  files and events' FX copies under `<root>/FX/` and
  `<root>/<season>/Events/<event>/FX/`; files moved to `_deprecated`
  (or trashed), empty event folders trashed, and reader permissions on event
  folders and song files given and removed in deejaytools' Drive tree.
- Each job's outcome posted to api-deejaytools (`complete`, `fail`), and the
  sweep's count of trashed folders.
- One run report per message, logged (not posted: run reports go to
  api-kaianolevine-com, and this worker holds no key for it).

## Environment variables

Every name and what it does is in [docs/CONFIGURATION.md](docs/CONFIGURATION.md);
`.env.example` lists them. In short: `KAIANO_API_BASE_URL` (api-deejaytools'
URL, the name infra gives every worker for the API it calls back to),
`DEEJAYTOOLS_WORKER_COG_API_KEY`, `GOOGLE_CREDENTIALS_JSON`,
`GOOGLE_DRIVE_PARENT_FOLDER_ID`, and optionally `LOGGING_LEVEL` and
`SENTRY_DSN_COGS`.

## Running locally with uv (DOC-013)

**Prerequisites:** Python ≥ 3.14, [uv](https://docs.astral.sh/uv/), and the
[Doppler CLI](https://docs.doppler.com/docs/install-cli). Secrets come from
this repo's own Doppler `dev` config — nothing reads a `.env` file, and local
commands use `dev` (ecosystem-standards CFG-003).

```bash
git clone git@github.com:mini-app-polis/deejaytools-worker-cog.git
cd deejaytools-worker-cog
doppler setup                              # reads doppler.yaml: deejaytools-worker-cog / dev
uv sync --all-extras
uv run pre-commit install
uv run pre-commit run --all-files
uv run check-doppler-keys                  # every required .env.example name is in dev
```

The handler runs one message from a shell, against the dev API and Drive:

```bash
doppler run -- uv run python -c 'from deejaytools_worker_cog.worker import lambda_handler; print(lambda_handler({"Records": [{"messageId": "local", "body": "{\"type\": \"deejaytools.folder-sweep\", \"version\": 1, \"payload\": {\"job_type\": \"folder_sweep\"}}"}]}, None))'
```

## Running tests

```bash
uv run pytest                              # tests/unit, tests/integration, tests/contract
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

- `tests/unit`: the client, the Drive work and the flows, with an in-memory
  Drive and a fake API. No network, no Drive.
- `tests/integration`: the Lambda handler end to end, with its real wiring:
  an SQS event in, the real client's requests answered by a respx router,
  and the in-memory Drive. No network, no Drive.
- `tests/contract`: the consumer side of api-deejaytools' worker contract.
  `tests/contract/fixtures/worker_contract.json` is a copy of
  api-deejaytools' `tests/fixtures/worker_contract.json`; every pinned
  interaction is played against the real client. A change to the contract is
  made in both repositories; with api-deejaytools checked out beside this
  one, a test says when the copies differ.

## Running pre-commit

```bash
uv run pre-commit run --all-files
```

Ruff, the pygrep hooks, gitleaks, and `facts generate`, which regenerates
`facts.json` and stages it.

## Versioning

semantic-release on `main`, from Conventional Commits. It writes
`src/deejaytools_worker_cog/_version.py` and `CHANGELOG.md`; neither is
edited by hand.

## Dependencies

[miniapppolis-common-utils](https://github.com/mini-app-polis/common-python-utils)
with the `google` extra (Drive through `DriveFacade`, the Lambda worker
helpers, settings, logging, Sentry), httpx for api-deejaytools, pydantic for
its messages and answers.

## License

MIT. See [LICENSE](LICENSE).
