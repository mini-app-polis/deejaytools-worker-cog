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


MESSAGE_KINDS = (DriveJobMessage, FolderSweepMessage)
