"""The Lambda entrypoint: one queue message in, one flow run out.

The function sits behind its own FIFO queue, deejaytools-worker-jobs.fifo,
declared in mini-app-polis/infra (module ``deejaytools_worker``).
api-deejaytools is the only producer (its ADR-0020):

    {"type": "deejaytools.drive-job",    "version": 1,
     "payload": {"job_type": "trash", "job_id": "<id>"}}
    {"type": "deejaytools.folder-sweep", "version": 1,
     "payload": {"job_type": "folder_sweep"}}
    {"type": "deejaytools.song-length" | "deejaytools.audio-check" |
             "deejaytools.waveform" | "deejaytools.song-build", "version": 1,
     "payload": {"job_type": "<step>", "song_id": "<id>"}}

A message only wakes the worker. A drive-job message runs the claim loop
(every due job of the worker's kinds, not only the one named); a
folder-sweep message runs the sweep; a song step's or song build's message
runs that claim loop (every due song, not only the one named). Each claims
and reports through api-deejaytools' ``/v1/worker`` routes. A job type the
API has not handed over (its switch is off, ``409 NOT_HANDED_TO_WORKER``)
ends the run quietly.

**Nothing is deleted until the work is done.** The event source mapping
deletes every record the handler does not name in ``batchItemFailures``;
:func:`mini_app_polis.lambda_worker.process_records` names every record
whose run raised.

**An unrecognised message is a producer bug.** A type, version or job kind
this worker does not speak is an :class:`UnprocessableMessage`: it exhausts
its receives and lands in the dead-letter queue, where its alarm shows it.

**One report per run.** Each message's run builds a ``RunReport``
(``CogReporter``) under its run id, the SQS message id, and logs it. It is
not posted: run reports go to api-kaianolevine-com's ``/v1/notify``, and
this worker holds no key for that API (its only key is api-deejaytools').
"""

from __future__ import annotations

from typing import Any, cast

from googleapiclient.http import DEFAULT_HTTP_TIMEOUT_SEC
from mini_app_polis import load_secrets
from mini_app_polis import logger as logger_mod
from mini_app_polis.cog_reports import CogReporter
from mini_app_polis.deadline import RunDeadlineReached
from mini_app_polis.environment import log_settings
from mini_app_polis.lambda_worker import (
    RunOutOfTime,
    UnprocessableMessage,
    all_failed,
    deadline,
    parse_message,
    process_records,
)
from mini_app_polis.pipeline_status import RunReport
from mini_app_polis.sentry import init_sentry

from deejaytools_worker_cog import config, jobs, song_steps
from deejaytools_worker_cog._version import __version__
from deejaytools_worker_cog.api_client import WorkerApi
from deejaytools_worker_cog.messages import (
    MESSAGE_KINDS,
    AnyMessage,
    AudioCheckMessage,
    DriveJobMessage,
    FolderSweepMessage,
    SongBuildMessage,
    SongLengthMessage,
    WaveformMessage,
)

log = logger_mod.get_logger()

REPORTER = CogReporter(repo="deejaytools-worker-cog", version=__version__)

#: How long before the function's timeout a run is stopped, so that it can
#: still release its claim and the handler can still return.
DEADLINE_MARGIN_SECONDS = 30

#: How much earlier still the shared library's Google retries stop: it
#: checks its deadline between attempts, never during one.
REQUEST_HEADROOM_SECONDS = DEFAULT_HTTP_TIMEOUT_SEC

# At import, once per cold start. An empty DSN in production logs an ERROR
# rather than passing silently (CD-038).
init_sentry("deejaytools-worker-cog")

try:
    log_settings(config.effective_settings())
except Exception:  # noqa: BLE001 — the log line is not the job
    log.exception("worker: could not log the effective settings")


def log_report(report: RunReport) -> None:
    """Log the run's report: WARNING when it flagged something, INFO
    otherwise. The only place a run report goes (see the module's docstring)."""
    line = "run_report repo=%s flow=%s run=%s severity=%s\n%s"
    args = (
        report.repo,
        report.flow_name,
        report.run_id,
        report.severity,
        report.text(),
    )
    if report.severity == "SUCCESS":
        log.info(line, *args)
    else:
        log.warning(line, *args)


#: Each song step's (and song build's) message, its flow's name and the
#: flow's function in :mod:`song_steps`.
_SONG_STEPS: dict[type, tuple[str, str]] = {
    SongLengthMessage: ("song-lengths", "run_song_lengths"),
    AudioCheckMessage: ("audio-checks", "run_audio_checks"),
    WaveformMessage: ("waveforms", "run_waveforms"),
    SongBuildMessage: ("song-builds", "run_song_builds"),
}


def _message_of(body: str) -> AnyMessage:
    """The message, of a kind this worker runs. Raises UnprocessableMessage
    otherwise."""
    message = cast(AnyMessage, parse_message(body, *MESSAGE_KINDS))
    if (
        isinstance(message, DriveJobMessage)
        and message.payload.job_type not in jobs.DRIVE_JOB_KINDS
    ):
        raise UnprocessableMessage(
            f"Drive job kind {message.payload.job_type!r} does not run here; "
            f"supported: {sorted(jobs.DRIVE_JOB_KINDS)}"
        )
    return message


def process_message(body: str, *, run_id: str) -> None:
    """Run the flow one message asks for. Raises if it must come back."""
    message = _message_of(body)
    api = WorkerApi.from_env()
    drive = jobs.default_drive(to_trash=config.marks_test_files())
    if isinstance(message, DriveJobMessage):
        flow = "drive-jobs"
        log.info(
            "worker: run %s drive-job woken by %s %s",
            run_id,
            message.payload.job_type,
            message.payload.job_id,
        )
    elif isinstance(message, FolderSweepMessage):
        flow = "folder-sweep"
        log.info("worker: run %s folder-sweep", run_id)
    else:
        flow = _SONG_STEPS[type(message)][0]
        log.info(
            "worker: run %s %s woken by song %s", run_id, flow, message.payload.song_id
        )
    report = REPORTER.report(flow, run_id=run_id)
    try:
        if isinstance(message, DriveJobMessage):
            jobs.run_drive_jobs(api, drive, report)
        elif isinstance(message, FolderSweepMessage):
            jobs.run_folder_sweep(api, drive, report)
        else:
            getattr(song_steps, _SONG_STEPS[type(message)][1])(api, drive, report)
    except BaseException as exc:
        report.issue("unhandled_exception", type(exc).__name__, detail=str(exc))
        raise
    finally:
        api.close()
        log_report(report)


def _attempt(record: dict[str, Any]) -> str:
    return str((record.get("attributes") or {}).get("ApproximateReceiveCount", "?"))


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Run each record's flow, and name the records that must come back.

    Never raises: an exception escaping here would fail the whole batch.
    """
    # Settings as Doppler holds them now, not as they were at cold start. A
    # failed SSM read keeps the values already loaded; a required parameter
    # gone missing fails every record, so they come back.
    try:
        load_secrets(refresh=True)
    except Exception:  # noqa: BLE001 — nothing can run without its settings
        log.exception("worker: could not refresh settings from SSM")
        return all_failed(event)

    def handle(record: dict[str, Any]) -> None:
        message_id = str(record.get("messageId") or "")
        attempt = _attempt(record)
        try:
            with deadline(
                context,
                margin_seconds=DEADLINE_MARGIN_SECONDS,
                request_headroom_seconds=REQUEST_HEADROOM_SECONDS,
            ):
                process_message(record.get("body") or "", run_id=message_id)
        except UnprocessableMessage:
            raise
        except (RunOutOfTime, RunDeadlineReached):
            log.error("worker: run stopped at the deadline (attempt %s)", attempt)
            raise
        except Exception:
            log.exception("worker: run failed (attempt %s)", attempt)
            raise

    result = process_records(event, handle)
    failures = result["batchItemFailures"]
    if failures:
        records = event.get("Records", []) if isinstance(event, dict) else []
        log.warning(
            "worker: %d of %d record(s) returned to the queue",
            len(failures),
            len(records),
        )
    return result
