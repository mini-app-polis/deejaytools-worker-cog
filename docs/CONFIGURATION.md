# Configuration

Settings come from the process environment only. Locally that is this
repo's Doppler `dev` config (`doppler run -- …`). On Lambda, infra's
cog-worker module sets the plain configuration on the function and names the
secrets in `SSM_PARAMETERS`, from the `prd` config for production's function
and the `dev` config for development's; `load_secrets()` (the package's `__init__`)
loads them from Parameter Store at cold start and the handler refreshes them
on every invocation.

| Name | Required | Read by | What it is |
|---|---|---|---|
| `KAIANO_API_BASE_URL` / `KAIANO_API_BASE_URL_DEV` | yes | `config.api_base_url` | api-deejaytools' base URL. Production reads the unsuffixed name (infra sets it from `deejaytools_api_base_url`), every other environment the `_DEV` one (infra sets it on the development function from `deejaytools_api_dev_base_url`). |
| `DEEJAYTOOLS_WORKER_COG_API_KEY` | yes | `config.api_key` | This worker's named key; api-deejaytools accepts it only on `/v1/worker`. SSM. |
| `GOOGLE_CREDENTIALS_JSON` | yes | `GoogleAPI.from_env` | deejaytools' service account, the one api-deejaytools uses. SSM. |
| `GOOGLE_DRIVE_PARENT_FOLDER_ID` | yes | `config.root_folder_id` | The root Drive folder, as api-deejaytools has it. Read only once a job or sweep needs Drive. SSM. |
| `FFMPEG_PATH` | no | `config.ffmpeg_path` | The FFmpeg binary the audio checks and waveforms run. Defaults to `/opt/bin/ffmpeg`, where the Lambda's FFmpeg layer (infra) puts it; set it locally to your own. |
| `ENVIRONMENT` | no | `mini_app_polis.environment` | `production` on production's Lambda, `development` on development's (infra). Outside production a trash job trashes the file rather than moving it to `_deprecated`, and a copy is tagged `deejaytools_test_file`, as api-deejaytools tags its own. |
| `LOGGING_LEVEL` | no | `mini_app_polis.logger` | SSM, optional. |
| `SENTRY_DSN_COGS` | no | `init_sentry` | SSM, optional; empty in production logs an ERROR at cold start (CD-038). |

A required setting that is missing fails the run that needs it, by name
(`MissingSetting`); the message comes back and, after its receives,
dead-letters.
