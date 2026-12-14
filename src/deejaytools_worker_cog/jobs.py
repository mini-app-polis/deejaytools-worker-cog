"""The two flows: Drive jobs and the deleted-event folder sweep.

Each claims its work from api-deejaytools, does the Drive work, and reports
the outcome back (api-deejaytools ADR-0020). The API keeps the claims, the
leases and the retries; a flow holds nothing between runs.

Duplicate handling (ADR-0002): a duplicate message or a rerun does no work
twice. A message only wakes the claim loop, and the API leases each job to
one claim, so a duplicate delivery finds nothing more to claim; a report
answered ``LEASE_LOST`` is skipped, because the job's new holder reports it.
A job that creates a Drive file first looks for the one already tagged for
it (its appProperty) and reuses it, so a rerun never makes a duplicate file.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mini_app_polis import logger as logger_mod
from mini_app_polis.deadline import RunDeadlineReached, remaining_seconds
from mini_app_polis.pipeline_status import RunReport

from deejaytools_worker_cog import drive_ops, tagging
from deejaytools_worker_cog.api_client import (
    CompletionResult,
    CopyResult,
    DriveJob,
    EventFxContext,
    EventFxResult,
    FxOriginalResult,
    FxSongContext,
    FxTaggedResult,
    JobContext,
    LeaseLost,
    MovedShare,
    MoveSharesResult,
    NotHandedToWorker,
    ShareContext,
    ShareFolderResult,
    WorkerApi,
)

log = logger_mod.get_logger()

#: The Drive job kinds this worker runs. api-deejaytools hands the worker the
#: kinds in its ``WORKER_KINDS``; a kind joins there and here together.
DRIVE_JOB_KINDS = frozenset(
    {
        "copy",
        "rename",
        "move",
        "trash",
        "share_event_folder",
        "unshare_event_folder",
        "share_song",
        "move_user_shares",
        "build_fx_song",
        "retag_fx_song",
        "place_event_fx",
    }
)

#: No new claim with less than this left before the run's deadline: a claim
#: leases a job for the API's whole lease, so one the run cannot finish waits
#: that long to be claimed again.
CLAIM_RESERVE_SECONDS = 60.0


class DriveJobRefused(RuntimeError):
    """Drive refused the job in a way no retry can change: reported with
    ``refused``, so the API fails it at once, as its runner's refusal."""


@dataclass(frozen=True)
class Drive:
    """The Drive facade (built on first use) and the root folder.

    ``to_trash`` (outside production): a trash job puts the file in the
    Drive trash rather than ``_deprecated``, and a copy or an FX file is
    tagged as a test file, as api-deejaytools does.
    """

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


def time_left_to_claim() -> bool:
    """Whether the run has time for another claim (:data:`CLAIM_RESERVE_SECONDS`
    or more before its deadline, or no deadline)."""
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


def _context(job: DriveJob, *fields: str) -> tuple[JobContext, list[str]]:
    """The job's context and the named fields of it. Raises when the claim
    came without them."""
    context = job.context
    if not isinstance(context, JobContext):
        raise RuntimeError(f"{job.kind} job {job.id} has no context")
    values = [getattr(context, name) for name in fields]
    missing = [name for name, value in zip(fields, values, strict=True) if not value]
    if missing:
        raise RuntimeError(
            f"{job.kind} job {job.id} context has no {', '.join(missing)}"
        )
    return context, values


def run_copy_job(drive: Drive, job: DriveJob) -> CopyResult:
    """The ``copy`` job, as api-deejaytools runs it: copy the song into its
    event's division folder (made if missing), tagged with the submission,
    or reuse a tagged copy already there."""
    context, (source, season, event, division) = _context(
        job, "source_file_id", "season_year", "event_name", "division"
    )
    copy = drive_ops.copy_song_to_event_folder(
        drive.facade(),
        drive.root(),
        source,
        submission_id=context.submission_id,
        filename=context.filename,
        season_year=season,
        event_name=event,
        division=division,
        subfolder=context.subfolder or None,
        test_file=drive.to_trash,
    )
    log.info(
        "drive_copy_succeeded job=%s submission=%s drive_file_id=%s reused=%s",
        job.id,
        context.submission_id,
        copy.file_id,
        copy.reused,
    )
    return CopyResult(file_id=copy.file_id, reused=copy.reused)


def run_rename_job(drive: Drive, job: DriveJob) -> None:
    """The ``rename`` job: give the submission's copy its current name."""
    context, (file_id,) = _context(job, "file_id")
    changed = drive_ops.rename_file(drive.facade(), file_id, context.filename)
    log.info(
        "%s job=%s submission=%s drive_file_id=%s filename=%s",
        "drive_rename_succeeded" if changed else "drive_rename_noop",
        job.id,
        context.submission_id,
        file_id,
        context.filename,
    )


def run_move_job(drive: Drive, job: DriveJob) -> None:
    """The ``move`` job: put the submission's copy in the folder its
    division and round now say, under its current name."""
    context, (file_id, season, event, division) = _context(
        job, "file_id", "season_year", "event_name", "division"
    )
    folder_id = drive_ops.move_event_copy(
        drive.facade(),
        drive.root(),
        file_id,
        filename=context.filename,
        season_year=season,
        event_name=event,
        division=division,
        subfolder=context.subfolder or None,
    )
    log.info(
        "drive_move_succeeded job=%s submission=%s drive_file_id=%s folder=%s",
        job.id,
        context.submission_id,
        file_id,
        folder_id,
    )


def _share_context(job: DriveJob, *fields: str) -> ShareContext:
    """A share job's context. Raises when the claim came without it or
    without any of the named fields (an empty list counts as given)."""
    context = job.context
    if not isinstance(context, ShareContext):
        raise RuntimeError(f"{job.kind} job {job.id} has no context")
    missing = [name for name in fields if getattr(context, name) is None]
    if missing:
        raise RuntimeError(
            f"{job.kind} job {job.id} context has no {', '.join(missing)}"
        )
    return context


def run_share_folder_job(drive: Drive, job: DriveJob) -> ShareFolderResult:
    """The ``share_event_folder`` job, as api-deejaytools runs it: make the
    event's folder if missing and give the person's address reader access.

    Drive's refusals fail the job at once (:class:`DriveJobRefused`): the
    address refused (``invalidSharingRequest``), a file in the folder the
    app cannot share (``appNotAuthorizedToChild``), or an address Drive
    cannot share with. Reasons name the user id, never the address.
    """
    context = _share_context(job, "season_year", "event_name")
    user = context.user_id
    folder_id = drive_ops.ensure_event_folder(
        drive.facade(),
        drive.root(),
        season_year=context.season_year or "",
        event_name=context.event_name or "",
    )
    result = drive_ops.share_with_reader(drive.facade(), folder_id, context.email)
    if result.failed:
        error = result.failed[0][1]
        if drive_ops.is_refused_recipient(error):
            raise DriveJobRefused(
                f"{job.kind}: Drive refuses to share the event folder with the "
                f"address of user {user} (invalidSharingRequest)"
            )
        if drive_ops.is_unauthorized_child(error):
            raise DriveJobRefused(
                f"{job.kind}: Drive refuses to share event folder {folder_id}: "
                "it holds a file added outside the app, which the app cannot "
                "share (appNotAuthorizedToChild)"
            )
        raise error
    if not result.shared:
        raise DriveJobRefused(
            f"{job.kind}: the email address of user {user} is not one Drive "
            "can share with"
        )
    log.info(
        "drive_folder_shared job=%s event=%s user=%s folder=%s",
        job.id,
        context.event_id,
        user,
        folder_id,
    )
    return ShareFolderResult(folder_id=folder_id)


def run_unshare_folder_job(drive: Drive, job: DriveJob) -> None:
    """The ``unshare_event_folder`` job: remove every reader permission the
    address holds directly on each of the folders."""
    context = _share_context(job, "folder_ids")
    for folder_id in context.folder_ids or []:
        removed = drive_ops.remove_reader(drive.facade(), folder_id, context.email)
        log.info(
            "drive_folder_unshared job=%s event=%s user=%s folder=%s removed=%d",
            job.id,
            context.event_id,
            context.user_id,
            folder_id,
            removed,
        )


def run_share_song_job(drive: Drive, job: DriveJob) -> None:
    """The ``share_song`` job: give the partner's address reader access to
    the song's file. Best effort, as the API's: an address Drive refuses is
    logged and the job still completes."""
    context = _share_context(job, "file_id")
    file_id = context.file_id or ""
    result = drive_ops.share_song_file(drive.facade(), file_id, [context.email])
    if result.failed:
        failed = [(type(err).__name__, str(err)) for _email, err in result.failed]
        log.warning(
            "song_drive_share_partial_failure job=%s song=%s file=%s shared=%d "
            "failed=%s",
            job.id,
            context.song_id,
            file_id,
            len(result.shared),
            failed,
        )
        return
    log.info(
        "drive_share_song_succeeded job=%s song=%s drive_file_id=%s",
        job.id,
        context.song_id,
        file_id,
    )


def run_move_shares_job(drive: Drive, job: DriveJob) -> MoveSharesResult:
    """The ``move_user_shares`` job: take ``previous_email``'s reader access
    from each folder, then share each song file with the new address (best
    effort) and take the old one's access from it. Each folder and song file
    is reported (``moved``). A Drive error raises, for the API to retry the
    job; every step is safe to repeat."""
    context = _share_context(job, "previous_email", "folder_ids", "song_file_ids")
    facade, old, new = drive.facade(), context.previous_email or "", context.email
    moved: list[MovedShare] = []
    for folder_id in context.folder_ids or []:
        removed = drive_ops.remove_reader(facade, folder_id, old)
        moved.append(MovedShare(kind="folder", file_id=folder_id, removed=removed))
    for file_id in context.song_file_ids or []:
        result = drive_ops.share_song_file(facade, file_id, [new])
        removed = drive_ops.remove_reader(facade, file_id, old)
        moved.append(
            MovedShare(
                kind="song_file",
                file_id=file_id,
                removed=removed,
                shared=not result.failed,
            )
        )
    not_shared = sum(1 for m in moved if m.shared is False)
    if not_shared:
        log.warning(
            "drive_move_user_shares_partial_failure job=%s user=%s "
            "song_files_not_shared=%d",
            job.id,
            context.user_id,
            not_shared,
        )
    log.info(
        "drive_move_user_shares_done job=%s user=%s folders=%d song_files=%d "
        "old_permissions_removed=%d",
        job.id,
        context.user_id,
        len(context.folder_ids or []),
        len(context.song_file_ids or []),
        sum(m.removed for m in moved),
    )
    return MoveSharesResult(moved=moved)


def _fx_song_context(job: DriveJob, *fields: str) -> FxSongContext:
    """An FX song job's context. Raises when the claim came without it or
    without any of the named fields (``""`` and ``False`` count as given)."""
    context = job.context
    if not isinstance(context, FxSongContext):
        raise RuntimeError(f"{job.kind} job {job.id} has no context")
    missing = [name for name in fields if getattr(context, name) is None]
    if missing:
        raise RuntimeError(
            f"{job.kind} job {job.id} context has no {', '.join(missing)}"
        )
    return context


def run_build_fx_song_job(
    drive: Drive, job: DriveJob, api: WorkerApi
) -> FxOriginalResult:
    """The ``build_fx_song`` job, as api-deejaytools runs it: store the bytes
    the upload staged, as they arrived, in ``FX/_originals``, tagged with the
    song, or reuse the tagged original an earlier run stored. Nothing staged
    any more (the API's 404) fails the job."""
    context = _fx_song_context(job)
    data = api.staged_bytes(job.id)
    file_id = drive_ops.upload_fx_original(
        drive.facade(),
        drive.root(),
        data,
        filename=context.filename,
        mime_type=context.mime_type,
        fx_song_id=context.fx_song_id,
        test_file=drive.to_trash,
    )
    log.info(
        "drive_fx_song_stored job=%s fx_song=%s drive_file_id=%s",
        job.id,
        context.fx_song_id,
        file_id,
    )
    return FxOriginalResult(original_file_id=file_id)


def run_retag_fx_song_job(drive: Drive, job: DriveJob) -> FxTaggedResult:
    """The ``retag_fx_song`` job, as api-deejaytools runs it: tag the song's
    original with the claim's tags and store it in ``FX`` (``FX/_event_only``
    for a one-event song), or reuse the file an earlier run stored with the
    same Drive tag. Completed with the claim's ``tagged_with`` and
    ``replaces``."""
    context = _fx_song_context(
        job, "source_file_id", "tags", "tag", "event_only", "tagged_with", "replaces"
    )
    assert context.tags is not None and context.source_file_id is not None
    facade = drive.facade()
    original = drive_ops.download_file(facade, context.source_file_id)
    tagged = tagging.tag_fx_bytes(
        original,
        title=context.tags.title,
        artist=context.tags.artist,
        genre=context.tags.genre,
        mime_type=context.mime_type,
    )
    file_id = drive_ops.upload_fx_tagged(
        facade,
        drive.root(),
        tagged,
        tag=context.tag or "",
        filename=context.filename,
        mime_type=context.mime_type,
        event_only=bool(context.event_only),
        test_file=drive.to_trash,
    )
    log.info(
        "drive_fx_song_tagged job=%s fx_song=%s drive_file_id=%s replaces=%s",
        job.id,
        context.fx_song_id,
        file_id,
        context.replaces,
    )
    return FxTaggedResult(
        file_id=file_id,
        tagged_with=context.tagged_with or "",
        replaces=context.replaces or "",
    )


def run_place_event_fx_job(drive: Drive, job: DriveJob) -> EventFxResult:
    """The ``place_event_fx`` job, as api-deejaytools runs it: copy the
    song's tagged file into the event's FX folder for its category (made if
    missing), tagged with the claim's tag, or reuse a copy so tagged."""
    context = job.context
    if not isinstance(context, EventFxContext):
        raise RuntimeError(f"{job.kind} job {job.id} has no context")
    copy = drive_ops.copy_fx_to_event_folder(
        drive.facade(),
        drive.root(),
        context.source_file_id,
        tag=context.tag,
        filename=context.filename,
        season_year=context.season_year,
        event_name=context.event_name,
        category=context.category,
        subcategory=context.subcategory or None,
        test_file=drive.to_trash,
    )
    log.info(
        "drive_event_fx_copied job=%s event_fx=%s drive_file_id=%s reused=%s",
        job.id,
        context.event_fx_id,
        copy.file_id,
        copy.reused,
    )
    return EventFxResult(
        file_id=copy.file_id,
        folder_id=copy.folder_id,
        source_file_id=context.source_file_id,
    )


def run_drive_job(
    drive: Drive, job: DriveJob, api: WorkerApi
) -> CompletionResult | None:
    """Run one claimed job; the result a ``copy``, ``share_event_folder``,
    ``move_user_shares`` or FX job is completed with."""
    if job.kind == "build_fx_song":
        return run_build_fx_song_job(drive, job, api)
    if job.kind == "retag_fx_song":
        return run_retag_fx_song_job(drive, job)
    if job.kind == "place_event_fx":
        return run_place_event_fx_job(drive, job)
    if job.kind == "copy":
        return run_copy_job(drive, job)
    if job.kind == "share_event_folder":
        return run_share_folder_job(drive, job)
    if job.kind == "move_user_shares":
        return run_move_shares_job(drive, job)
    if job.kind == "unshare_event_folder":
        run_unshare_folder_job(drive, job)
    elif job.kind == "share_song":
        run_share_song_job(drive, job)
    elif job.kind == "rename":
        run_rename_job(drive, job)
    elif job.kind == "move":
        run_move_job(drive, job)
    elif job.kind == "trash":
        run_trash_job(drive, job)
    else:
        raise RuntimeError(f"deejaytools-worker-cog does not run {job.kind} jobs")
    return None


def run_drive_jobs(api: WorkerApi, drive: Drive, report: RunReport) -> None:
    """Claim and run Drive jobs until none is due or the run's time is short.

    Each job is completed, or failed with the error. Failures are retried by
    the API with its backoff and attempt limit, except Drive's refusals
    (:class:`DriveJobRefused`), reported ``refused`` so the API fails the job
    at once, as its runner's refusal does. A ``copy``,
    ``share_event_folder``, ``move_user_shares`` or FX job is completed with
    its result. A kind this worker does not run is failed, for the API to
    retry. A lost lease (at the completion, or when a build fetches its
    staged bytes) is skipped: the job's new holder reports it. Switched off
    in the API, the flow stops.
    """
    while True:
        if not time_left_to_claim():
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
            result = run_drive_job(drive, job, api)
        except RunDeadlineReached:
            # Out of time mid-job: the lease runs out and the API claims it
            # again. Not the job's failure.
            raise
        except LeaseLost:
            report.note("lease_lost", job.id)
            log.warning("drive_job_lease_lost job=%s", job.id)
            continue
        except Exception as exc:  # noqa: BLE001 — reported to the API
            error = str(exc) or type(exc).__name__
            refused = isinstance(exc, DriveJobRefused)
            log.warning(
                "drive_job_failed job=%s kind=%s refused=%s: %s",
                job.id,
                job.kind,
                refused,
                error,
            )
            try:
                api.fail_drive_job(job.id, error, refused=refused)
            except LeaseLost:
                report.note("lease_lost", job.id)
                continue
            report.issue("failed", job.id, detail=error)
            continue
        try:
            api.complete_drive_job(job.id, result)
        except LeaseLost:
            report.note("lease_lost", job.id)
            log.warning("drive_job_lease_lost job=%s", job.id)
            continue
        report.ok()
        if job.kind == "trash":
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
