"""The settings this worker reads, by name.

Settings come from the process environment only: Doppler locally
(`doppler run -- …`), SSM and the function environment on Lambda. No .env
file is read. Each is read when it is needed, not at import, so a warm
container picks up a value refreshed from SSM.
"""

from __future__ import annotations

import os

from mini_app_polis.environment import env_var, env_var_name, is_production

#: Base URL of api-deejaytools. The name is the one infra's cog-worker module
#: gives every worker for the API it calls back to; for this worker it holds
#: api-deejaytools' URL. Production reads it unsuffixed, every other
#: environment as ``KAIANO_API_BASE_URL_DEV``.
API_BASE_URL_VAR = "KAIANO_API_BASE_URL"

#: This cog's key for api-deejaytools' /v1/worker routes.
API_KEY_VAR = "DEEJAYTOOLS_WORKER_COG_API_KEY"

#: The root Drive folder every deejaytools file lives under: api-deejaytools'
#: own setting of the same name, with the same value.
ROOT_FOLDER_VAR = "GOOGLE_DRIVE_PARENT_FOLDER_ID"

#: The FFmpeg binary the audio checks and waveforms run.
FFMPEG_PATH_VAR = "FFMPEG_PATH"

#: Where the Lambda's FFmpeg layer, which mini-app-polis/infra builds,
#: puts it.
DEFAULT_FFMPEG_PATH = "/opt/bin/ffmpeg"


class MissingSetting(RuntimeError):
    """A setting the run needs is unset or empty."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} is not set")
        self.name = name


def api_base_url() -> str:
    """api-deejaytools' base URL for this environment, without a trailing
    slash."""
    value = env_var(API_BASE_URL_VAR).strip().rstrip("/")
    if not value:
        raise MissingSetting(env_var_name(API_BASE_URL_VAR))
    return value


def api_key() -> str:
    """This cog's key for api-deejaytools."""
    value = (os.environ.get(API_KEY_VAR) or "").strip()
    if not value:
        raise MissingSetting(API_KEY_VAR)
    return value


def root_folder_id() -> str:
    """The root Drive folder the jobs work under."""
    value = (os.environ.get(ROOT_FOLDER_VAR) or "").strip()
    if not value:
        raise MissingSetting(ROOT_FOLDER_VAR)
    return value


def ffmpeg_path() -> str:
    """The FFmpeg binary to run: ``FFMPEG_PATH``, or the Lambda layer's."""
    return (os.environ.get(FFMPEG_PATH_VAR) or "").strip() or DEFAULT_FFMPEG_PATH


def marks_test_files() -> bool:
    """Whether a trash job puts files in the Drive trash rather than
    ``_deprecated``, and a copy is tagged as a test file: everywhere but
    production, as api-deejaytools does."""
    return not is_production()


def effective_settings() -> dict[str, object]:
    """The settings above by environment variable name, as resolved (values
    are logged only for names in SETTINGS_ALLOWLIST)."""
    return {
        env_var_name(API_BASE_URL_VAR): env_var(API_BASE_URL_VAR).strip(),
        API_KEY_VAR: os.environ.get(API_KEY_VAR),
        ROOT_FOLDER_VAR: (os.environ.get(ROOT_FOLDER_VAR) or "").strip(),
        FFMPEG_PATH_VAR: ffmpeg_path(),
    }
