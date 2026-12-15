"""The three song steps (song lengths, audio checks and the waveform
backfill, api-deejaytools ADR-0020, group 4) and song builds (group 5).

Each claims one song at a time from api-deejaytools, downloads its Drive
file, measures it (:mod:`deejaytools_worker_cog.audio`, the API's own
measurements) and reports what it measured; the API records it with the
step's own code. A step's claim loop runs until no song is due or the run's
time is short, as the Drive jobs' does.

What is reported, as the API's scheduler step would record it:

- **Song length**: completed with ``duration_ms``. A file that cannot be
  downloaded or whose headers give no length is failed, which stamps the
  song as tried (another try a day later).
- **Audio check**: completed with the measurements, including a
  measurement that failed (``error`` set, with whatever was measured
  before it), as the API stores its own. A file that cannot be downloaded
  is failed, which the API stores as a check with that error.
- **Waveform**: completed with the peaks and RMS levels. A file that
  cannot be downloaded or decoded is failed, which stamps the try.

- **Song build**: claimed with the build's own claim and lease. With no
  file recorded for it, the staged bytes are fetched, their length read
  (mutagen), tagged with the claim's tags (common-python-utils'
  ``AudioTagger``), uploaded into the claim's folder with its filename and
  appProperties, and the file id posted to the API as soon as the upload
  returns. With a file recorded (``drive_file_id``), nothing is uploaded
  again. The file is shared with the claim's addresses (best effort, as a
  ``share_song`` job) and the build completed with the length read. The
  lease is renewed before each slow step (the download and the upload). Any
  error fails the build with its message, and the API retries it with its
  backoff, keeping any recorded file.

``LEASE_LOST`` at any call is skipped: the song's new claim
reports it. ``NOT_HANDED_TO_WORKER`` at a claim ends the flow quietly.

Duplicate handling (ADR-0002): a message only wakes the claim loop and the
API leases each song to one claim, so a duplicate delivery finds nothing
more to claim; measuring a song twice gives the same values.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mini_app_polis import logger as logger_mod
from mini_app_polis.deadline import RunDeadlineReached
from mini_app_polis.pipeline_status import RunReport

from deejaytools_worker_cog import audio, drive_ops, tagging
from deejaytools_worker_cog.api_client import (
    AUDIO_CHECKS,
    SONG_BUILDS,
    SONG_LENGTHS,
    WAVEFORMS,
    AudioCheckClaim,
    AudioCheckResult,
    LeaseLost,
    NotHandedToWorker,
    SongBuildClaim,
    SongClaim,
    WaveformClaim,
    WorkerApi,
)
from deejaytools_worker_cog.jobs import Drive, time_left_to_claim

log = logger_mod.get_logger()


class SongStepFailed(RuntimeError):
    """The step could not be done for the song: reported with ``fail``."""


def _download(drive: Drive, claim: SongClaim) -> bytes:
    """The song's file. Raises :class:`SongStepFailed` when Drive cannot
    give it."""
    try:
        return drive_ops.download_file(drive.facade(), claim.drive_file_id)
    except RunDeadlineReached:
        raise
    except Exception as exc:  # noqa: BLE001 — reported to the API
        raise SongStepFailed(f"download failed: {exc!r}") from exc


def run_song_length(drive: Drive, claim: SongClaim, api: WorkerApi) -> None:
    """Read the song's length from its file's headers and complete the
    claim with it. Raises :class:`SongStepFailed` when it cannot."""
    duration_ms = audio.read_duration_ms(_download(drive, claim))
    if duration_ms is None:
        raise SongStepFailed("the file's headers give no length")
    api.complete_song_length(claim.claim_id, duration_ms)
    log.info("song_length_read song=%s ms=%d", claim.song_id, duration_ms)


def check_result(
    extension: str | None, measured: audio.AudioMeasurement
) -> AudioCheckResult:
    """An audio check's completion from what was measured of the file."""
    return AudioCheckResult(
        extension=extension,
        codec=measured.codec,
        container=measured.container,
        sample_rate_hz=measured.sample_rate_hz,
        bit_depth=measured.bit_depth,
        bitrate_bps=measured.bitrate_bps,
        channels=measured.channels,
        duration_s=measured.duration_s,
        integrated_lufs=measured.integrated_lufs,
        true_peak_dbtp=measured.true_peak_dbtp,
        max_short_term_lufs=measured.max_short_term_lufs,
        loudness_range_lu=measured.loudness_range_lu,
        waveform_peaks=list(measured.waveform_peaks)
        if measured.waveform_peaks
        else None,
        waveform_rms=list(measured.waveform_rms) if measured.waveform_rms else None,
        error=measured.error,
    )


def run_audio_check(drive: Drive, claim: AudioCheckClaim, api: WorkerApi) -> None:
    """Measure the song's file as the API's check does and complete the
    claim with the measurements, a failed measurement included. Raises
    :class:`SongStepFailed` when the file cannot be downloaded."""
    data = _download(drive, claim)
    extension = claim.extension or audio.detect_extension(data)
    with tempfile.TemporaryDirectory(prefix="audio-check-") as directory:
        path = Path(directory) / f"song.{extension or 'bin'}"
        path.write_bytes(data)
        del data
        measured = audio.measure_file(path, peaks=claim.peaks)
    api.complete_audio_check(claim.claim_id, check_result(extension, measured))
    if measured.error is not None:
        log.warning(
            "audio_check_measure_failed song=%s error=%r", claim.song_id, measured.error
        )
    else:
        log.info("audio_check_measured song=%s", claim.song_id)


def run_waveform(drive: Drive, claim: WaveformClaim, api: WorkerApi) -> None:
    """Draw the song's waveform as the API's backfill does and complete the
    claim with it. Raises :class:`SongStepFailed` when the file cannot be
    downloaded or decoded."""
    data = _download(drive, claim)
    with tempfile.TemporaryDirectory(prefix="song-waveform-") as directory:
        path = Path(directory) / f"song{claim.suffix or '.bin'}"
        path.write_bytes(data)
        del data
        drawn = audio.measure_waveform(path, claim.peaks)
    if drawn is None:
        raise SongStepFailed("ffmpeg could not decode the file's waveform")
    api.complete_waveform(claim.claim_id, list(drawn.peaks), list(drawn.rms))
    log.info("song_waveform_read song=%s peaks=%d", claim.song_id, len(drawn.peaks))


def run_song_build(drive: Drive, claim: SongBuildClaim, api: WorkerApi) -> None:
    """Build the claimed song: tag and upload its staged bytes unless a file
    is recorded for it, share the file, and complete the build."""
    file_id = claim.drive_file_id
    duration_ms: int | None = None
    if file_id is None:
        api.renew_song_build(claim.claim_id)
        data = api.song_build_bytes(claim.claim_id)
        duration_ms = audio.read_duration_ms(data)
        tagged = tagging.tag_song_bytes(
            data,
            title=claim.tags.title,
            artist=claim.tags.artist,
            year=claim.tags.year,
            genre=claim.tags.genre,
            filename=claim.filename,
            mime_type=claim.mime_type,
        )
        del data
        api.renew_song_build(claim.claim_id)
        uploaded = drive_ops.upload_song_file(
            drive.facade(),
            claim.folder_id,
            tagged,
            filename=claim.filename,
            mime_type=claim.mime_type,
            app_properties=claim.app_properties,
        )
        file_id = api.record_song_build_file(claim.claim_id, uploaded).drive_file_id
        log.info(
            "song_build_uploaded song=%s drive_file_id=%s kept=%s",
            claim.song_id,
            uploaded,
            file_id,
        )
    shared = drive_ops.share_song_file(drive.facade(), file_id, claim.share_with)
    if shared.failed:
        log.warning(
            "song_drive_share_partial_failure song=%s file=%s shared=%d failed=%s",
            claim.song_id,
            file_id,
            len(shared.shared),
            [(type(err).__name__, str(err)) for _email, err in shared.failed],
        )
    api.complete_song_build(claim.claim_id, duration_ms)
    log.info(
        "song_build_completed song=%s drive_file_id=%s ms=%s",
        claim.song_id,
        file_id,
        duration_ms,
    )


def _run_step(
    step: str,
    api: WorkerApi,
    report: RunReport,
    claim_next: Callable[[], Any],
    run: Callable[[Any], None],
) -> None:
    """Claim and run songs for ``step`` until none is due or the run's time
    is short. A song the step cannot be done for (:class:`SongStepFailed`, or
    any other error) is failed through the API; a lost lease is skipped;
    switched off in the API, the flow stops."""
    while True:
        if not time_left_to_claim():
            report.notice("stopped_for_time")
            log.warning("song_step_stopped step=%s reason=deadline", step)
            return
        try:
            claim: SongClaim | SongBuildClaim | None = claim_next()
        except NotHandedToWorker:
            report.note("not_handed_to_worker")
            log.info("song_step_skipped step=%s reason=not_handed_to_worker", step)
            return
        if claim is None:
            return
        try:
            run(claim)
        except RunDeadlineReached:
            # Out of time mid-song: the lease runs out and the API hands the
            # song out again. Not the song's failure.
            raise
        except LeaseLost:
            report.note("lease_lost", claim.song_id)
            log.warning("song_step_lease_lost step=%s song=%s", step, claim.song_id)
            continue
        except Exception as exc:  # noqa: BLE001 — reported to the API
            error = str(exc) or type(exc).__name__
            log.warning(
                "song_step_failed step=%s song=%s: %s", step, claim.song_id, error
            )
            try:
                api.fail_song_step(step, claim.claim_id, error)
            except LeaseLost:
                report.note("lease_lost", claim.song_id)
                continue
            report.issue("failed", claim.song_id, detail=error)
            continue
        report.ok()


def run_song_lengths(api: WorkerApi, drive: Drive, report: RunReport) -> None:
    """Measure the length of every song due for one."""
    _run_step(
        SONG_LENGTHS,
        api,
        report,
        api.claim_song_length,
        lambda claim: run_song_length(drive, claim, api),
    )


def run_audio_checks(api: WorkerApi, drive: Drive, report: RunReport) -> None:
    """Measure every song due for its audio check."""
    _run_step(
        AUDIO_CHECKS,
        api,
        report,
        api.claim_audio_check,
        lambda claim: run_audio_check(drive, claim, api),
    )


def run_waveforms(api: WorkerApi, drive: Drive, report: RunReport) -> None:
    """Draw the waveform of every measured song still without one."""
    _run_step(
        WAVEFORMS,
        api,
        report,
        api.claim_waveform,
        lambda claim: run_waveform(drive, claim, api),
    )


def run_song_builds(api: WorkerApi, drive: Drive, report: RunReport) -> None:
    """Build every song due for its build."""
    _run_step(
        SONG_BUILDS,
        api,
        report,
        api.claim_song_build,
        lambda claim: run_song_build(drive, claim, api),
    )
