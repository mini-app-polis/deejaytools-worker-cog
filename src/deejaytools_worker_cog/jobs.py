"""The two flows: Drive jobs and the deleted-event folder sweep.

Each claims its work from api-deejaytools, does the Drive work, and reports
the outcome back (api-deejaytools ADR-0020). The API keeps the claims, the
leases and the retries; a flow holds nothing between runs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mini_app_polis import logger as logger_mod
from mini_app_polis.deadline import RunDeadlineReached, remaining_seconds
from mini_app_polis.pipeline_status import RunReport

from deejaytools_worker_cog import drive_ops
from deejaytools_worker_cog.api_client import (
    DriveJob,
    LeaseLost,
    NotHandedToWorker,
    WorkerApi,
)

log = logger_mod.get_logger()

#: The Drive job kinds this worker runs. api-deejaytools hands the worker the
#: kinds in its ``WORKER_KINDS``; a kind joins there and here together.
DRIVE_JOB_KINDS = frozenset({"trash"})

#: No new claim with less than this left before the run's deadline: a claim
#: leases a job for the API's whole lease, so one the run cannot finish waits
#: that long to be claimed again.
CLAIM_RESERVE_SECONDS = 60.0


@dataclass(frozen=True)
class Drive:
    """The Drive facade (built on first use) and the root folder."""

    facade: Callable[[], Any]
    root: Callable[[], str]
    to_trash: bool


def _lazy(factory: Callable[[], Any]) -> Callable[[], Any]:
    made: list[Any] = []

    def get() -> Any:
        if not made:
            made.append(factory())
        return made[0]

    return get


def default_drive(*, to_trash: bool) -> Drive:
    """This environment's Drive: built only once a flow has work for it."""
    from deejaytools_worker_cog import config

    return Drive(
        facade=_lazy(drive_ops.drive_facade),
        root=_lazy(config.root_folder_id),
        to_trash=to_trash,
    )


def _time_left_to_claim() -> bool:
    left = remaining_seconds()
    return left is None or left > CLAIM_RESERVE_SECONDS


def run_trash_job(drive: Drive, job: DriveJob) -> None:
    """The ``trash`` job, as api-deejaytools runs it: ``soft_delete`` its
    file. Raises on a missing ``file_id`` or a Drive error."""
    if not job.file_id:
        raise RuntimeError(f"{job.kind} job {job.id} has no file_id")
    drive_ops.soft_delete(
        drive.facade(), drive.root(), job.file_id, to_trash=drive.to_trash
    )
    log.info("drive_trash_succeeded job=%s drive_file_id=%s", job.id, job.file_id)


def run_drive_jobs(api: WorkerApi, drive: Drive, report: RunReport) -> None:
    """Claim and run Drive jobs until none is due or the run's time is short.

    Each job is completed, or failed with the error. Failures are retried by
    the API with its backoff and attempt limit; none is ``refused``, as the
    API's own trash runner refuses none. A kind this worker does not run is
    failed the same way, for the API to retry. A lost lease is skipped: the
    job's new holder reports it. Switched off in the API, the flow stops.
    """
    while True:
        if not _time_left_to_claim():
            report.notice("stopped_for_time")
            log.warning("drive_jobs_stopped reason=deadline")
            return
        try:
            job = api.claim_drive_job()
        except NotHandedToWorker:
            report.note("not_handed_to_worker")
            log.info("drive_jobs_skipped reason=not_handed_to_worker")
            return
        if job is None:
            return
        try:
            if job.kind not in DRIVE_JOB_KINDS:
                raise RuntimeError(
                    f"deejaytools-worker-cog does not run {job.kind} jobs"
                )
            run_trash_job(drive, job)
        except RunDeadlineReached:
            # Out of time mid-job: the lease runs out and the API claims it
            # again. Not the job's failure.
            raise
        except Exception as exc:  # noqa: BLE001 — reported to the API
            error = str(exc) or type(exc).__name__
            log.warning("drive_job_failed job=%s kind=%s: %s", job.id, job.kind, error)
            try:
                api.fail_drive_job(job.id, error, refused=False)
            except LeaseLost:
                report.note("lease_lost", job.id)
                continue
            report.issue("failed", job.id, detail=error)
            continue
        try:
            api.complete_drive_job(job.id)
        except LeaseLost:
            report.note("lease_lost", job.id)
            log.warning("drive_job_lease_lost job=%s", job.id)
            continue
        report.ok()
        report.removed("Drive file", job.file_id)


def sweep_event_folders(
    drive: Drive,
    limit: int,
    keeps: Callable[[str, str], bool],
    trashed: list[drive_ops.EventFolder],
) -> None:
    """Trash event folders no event maps to and that hold no untrashed file,
    with the folders inside them, until ``trashed`` holds ``limit``.

    Each folder trashed is appended to ``trashed`` as it goes, so a caller
    whose sweep a Drive error ended still knows what was done. An event maps
    to a folder when its season and name, as folder names, are the
    folder's (``keeps``). Folders go to the Drive trash, never deleted for
    good; a folder with any file in it stays.
    """
    facade, root = drive.facade(), drive.root()
    folders = drive_ops.list_event_folders(facade, root)
    for folder in folders:
        if len(trashed) >= limit:
            break
        if keeps(folder.season, folder.name):
            continue
        tree = drive_ops.empty_folder_tree(facade, folder.folder_id)
        if tree is None:
            continue
        drive_ops.trash_folders(facade, tree)
        trashed.append(folder)
        log.info(
            "drive_event_folder_trashed folder=%s path=%s/%s/%s subfolders=%d",
            folder.folder_id,
            folder.season,
            drive_ops.EVENTS_FOLDER,
            folder.name,
            len(tree) - 1,
        )
    log.info(
        "drive_event_folders_swept folders=%d trashed=%d", len(folders), len(trashed)
    )


def run_folder_sweep(api: WorkerApi, drive: Drive, report: RunReport) -> None:
    """Claim the sweep, trash what it may, and release the claim.

    A Drive error ends the sweep: the claim is released with what was
    trashed so far, and the error is raised so the message comes back; the
    next sweep picks up where this one stopped.
    """
    try:
        claim = api.claim_folder_sweep()
    except NotHandedToWorker:
        report.note("not_handed_to_worker")
        log.info("folder_sweep_skipped reason=not_handed_to_worker")
        return
    if claim is None:
        report.note("held_by_another_claim")
        log.info("folder_sweep_skipped reason=held_by_another_claim")
        return
    trashed: list[drive_ops.EventFolder] = []
    try:
        sweep_event_folders(drive, claim.limit, claim.keeps, trashed)
    except BaseException:
        try:
            api.complete_folder_sweep(claim.claim_id, len(trashed))
        except Exception:  # noqa: BLE001 — the lease runs out by itself
            log.exception("folder_sweep_release_failed claim=%s", claim.claim_id)
        raise
    for folder in trashed:
        report.removed(
            "event folder", f"{folder.season}/{drive_ops.EVENTS_FOLDER}/{folder.name}"
        )
    report.ok(len(trashed))
    try:
        api.complete_folder_sweep(claim.claim_id, len(trashed))
    except LeaseLost:
        report.note("lease_lost", claim.claim_id)
        log.warning("folder_sweep_lease_lost claim=%s", claim.claim_id)
