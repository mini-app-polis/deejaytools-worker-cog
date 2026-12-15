"""The messages api-deejaytools sends to this worker's queue
(deejaytools-worker-jobs.fifo), in the fleet's envelope ``{type, version,
payload}``. A message only wakes the worker: the job is the API's row, and
the worker claims it through the API.
"""

from __future__ import annotations

from typing import Literal

from mini_app_polis.api.contract import QueueMessage
from pydantic import BaseModel, Field

DRIVE_JOB = "deejaytools.drive-job"
FOLDER_SWEEP = "deejaytools.folder-sweep"
SONG_LENGTH = "deejaytools.song-length"
AUDIO_CHECK = "deejaytools.audio-check"
WAVEFORM = "deejaytools.waveform"
SONG_BUILD = "deejaytools.song-build"


class DriveJobPayload(BaseModel):
    """A Drive job was added: its kind and id."""

    job_type: str = Field(..., description="The job's kind, e.g. trash.")
    job_id: str = Field(..., description="The job's id.")


class DriveJobMessage(QueueMessage[DriveJobPayload]):
    """``deejaytools.drive-job``: a Drive job of a worker kind was added."""

    type: Literal["deejaytools.drive-job"] = "deejaytools.drive-job"


class FolderSweepPayload(BaseModel):
    """The deleted-event folder sweep is due."""

    job_type: str = Field(..., description="Always folder_sweep.")


class FolderSweepMessage(QueueMessage[FolderSweepPayload]):
    """``deejaytools.folder-sweep``: the sweep is due."""

    type: Literal["deejaytools.folder-sweep"] = "deejaytools.folder-sweep"


class SongStepPayload(BaseModel):
    """A song is due for one of the song steps or its build: the step and
    the song."""

    job_type: str = Field(
        ...,
        description="The step: song_length, audio_check, waveform or song_build.",
    )
    song_id: str = Field(..., description="The song that is due.")


class SongLengthMessage(QueueMessage[SongStepPayload]):
    """``deejaytools.song-length``: a song is due for its length."""

    type: Literal["deejaytools.song-length"] = "deejaytools.song-length"


class AudioCheckMessage(QueueMessage[SongStepPayload]):
    """``deejaytools.audio-check``: a song is due for its audio check."""

    type: Literal["deejaytools.audio-check"] = "deejaytools.audio-check"


class WaveformMessage(QueueMessage[SongStepPayload]):
    """``deejaytools.waveform``: a song is due for its waveform."""

    type: Literal["deejaytools.waveform"] = "deejaytools.waveform"


class SongBuildMessage(QueueMessage[SongStepPayload]):
    """``deejaytools.song-build``: a song is due for its build."""

    type: Literal["deejaytools.song-build"] = "deejaytools.song-build"


SongStepMessage = (
    SongLengthMessage | AudioCheckMessage | WaveformMessage | SongBuildMessage
)

AnyMessage = DriveJobMessage | FolderSweepMessage | SongStepMessage

MESSAGE_KINDS = (
    DriveJobMessage,
    FolderSweepMessage,
    SongLengthMessage,
    AudioCheckMessage,
    WaveformMessage,
    SongBuildMessage,
)
