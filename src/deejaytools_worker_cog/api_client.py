"""The client for api-deejaytools' ``/v1/worker`` routes (its ADR-0020).

The worker reaches its jobs only through these routes, as a named machine:
``Authorization: Bearer <DEEJAYTOOLS_WORKER_COG_API_KEY>``. Claims, leases and
retries stay in the API; this client claims, completes and fails, and says
nothing about the database.

Every answer is the API's envelope, ``{"data": …}`` on success and
``{"error": {"code", "message"}}`` otherwise. Two error codes mean something
to the worker:

- ``409 NOT_HANDED_TO_WORKER``: the job type's switch is off in the API, so
  the scheduler runs it there. Not a failure: :class:`NotHandedToWorker`.
- ``409 LEASE_LOST``: the claim's lease ran out and the job or sweep was
  claimed again; whoever holds it now reports it. :class:`LeaseLost`.

Song lengths, audio checks and waveforms have no job row: each is claimed
one song at a time (``/v1/worker/{song-lengths,audio-checks,waveforms}``),
the song leased to the claim, and completed with what the worker measured
or failed with its error, under the claim's id. A song build is claimed
with the build's own claim and lease (``/v1/worker/song-builds``): the
worker renews the lease while it works, fetches the staged bytes, records
the uploaded file's id as soon as the upload returns, and completes or
fails the build under the same routes' shape as a song step.

Anything else that is not a 2xx is :class:`WorkerApiError`; a
``build_fx_song`` job's staged bytes answer ``404 NOT_FOUND`` when nothing is
staged any more, which fails the job. The shapes are
pinned by tests/contract/fixtures/worker_contract.json, a copy of
api-deejaytools' tests/fixtures/worker_contract.json.
"""

from __future__ import annotations

import time
from typing import Annotated, Any, Literal

import httpx
from pydantic import BaseModel, Field

from deejaytools_worker_cog import config

NOT_HANDED = "NOT_HANDED_TO_WORKER"
LEASE_LOST = "LEASE_LOST"

#: The API's limit on a failure's ``error`` text.
ERROR_TEXT_LIMIT = 2000

#: Seconds per request. Every call is one small JSON body, or the staged
#: bytes of an FX file (a short sound effect).
TIMEOUT_SECONDS = 30.0

#: Seconds for an audio check's completion, in which the API makes SH Labs'
#: AI detection call (up to three attempts of a minute each, with backoff).
AUDIO_CHECK_TIMEOUT_SECONDS = 240.0

#: Answers worth another try (PIPE-007): Railway's proxy while the service
#: restarts, and the API saying it is unavailable for a moment.
RETRY_STATUSES = frozenset({502, 503, 504})
ATTEMPTS = 3
BACKOFF_SECONDS = 1.0


class WorkerApiError(RuntimeError):
    """api-deejaytools answered a worker call with an error."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"api-deejaytools {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class NotHandedToWorker(WorkerApiError):
    """The job type is not handed to the worker: its switch is off."""


class LeaseLost(WorkerApiError):
    """The claim's lease ran out and the job or sweep was claimed again."""


class JobContext(BaseModel):
    """What a ``copy``, ``rename`` or ``move`` job's runner would pass to
    Drive, as the API resolved it at the claim. Each kind gets its own
    fields: ``copy`` ``source_file_id`` and the destination; ``rename``
    ``file_id``; ``move`` ``file_id`` and the destination. ``subfolder`` is
    ``""`` for the division folder itself."""

    submission_id: str = Field(
        ..., description="The submission the job's file belongs to."
    )
    filename: str = Field(..., description="The name the file gets in Drive.")
    file_id: str | None = Field(
        default=None, description="The copy a rename or move works on."
    )
    source_file_id: str | None = Field(
        default=None, description="The uploaded file a copy is made from."
    )
    season_year: str | None = Field(
        default=None, description="The destination's season folder name."
    )
    event_name: str | None = Field(
        default=None, description="The destination's event folder name."
    )
    division: str | None = Field(
        default=None, description="The destination's division folder name."
    )
    subfolder: str | None = Field(
        default=None,
        description='The round folder under the division, "" for the division folder itself.',
    )


class ShareContext(BaseModel):
    """What a share job's runner would pass to Drive, as the API resolved it
    at the claim. Each kind gets its own fields: ``share_event_folder``
    ``email`` and the folder (``season_year``, ``event_name``);
    ``unshare_event_folder`` ``email`` and ``folder_ids``; ``share_song``
    ``file_id`` and the partner's ``email``; ``move_user_shares``
    ``previous_email``, ``email``, ``folder_ids`` and ``song_file_ids``.
    ``event_id``, ``user_id`` and ``song_id`` are for logs and reasons: an
    address never goes into either."""

    email: str = Field(
        ...,
        description="The address to share with (or the new one, for move_user_shares).",
    )
    event_id: str | None = Field(
        default=None, description="The event, for logs and reasons."
    )
    user_id: str | None = Field(
        default=None, description="The user, for logs and reasons."
    )
    song_id: str | None = Field(
        default=None, description="The song, for logs and reasons."
    )
    file_id: str | None = Field(
        default=None, description="The song file a share_song job shares."
    )
    season_year: str | None = Field(
        default=None, description="The event folder's season folder name."
    )
    event_name: str | None = Field(default=None, description="The event folder's name.")
    previous_email: str | None = Field(
        default=None, description="The address move_user_shares takes the shares from."
    )
    folder_ids: list[str] | None = Field(
        default=None, description="The event folders to unshare or move shares on."
    )
    song_file_ids: list[str] | None = Field(
        default=None, description="The song files move_user_shares moves shares on."
    )


class FxTags(BaseModel):
    """The tags a ``retag_fx_song`` job writes."""

    title: str = Field(..., description="The title tag.")
    artist: str = Field(..., description="The artist tag.")
    genre: str = Field(..., description="The genre tag.")


class FxSongContext(BaseModel):
    """What a ``build_fx_song`` or ``retag_fx_song`` job's runner would pass
    to Drive and the tagger, as the API resolved it at the claim.
    ``build_fx_song``: the ``filename`` and ``mime_type`` to store the staged
    bytes under; ``retag_fx_song`` also the original (``source_file_id``),
    the ``tags``, the tagged file's Drive ``tag`` and folder (``event_only``),
    and what its completion echoes (``tagged_with``, ``replaces``, ``""`` for
    none)."""

    fx_song_id: str = Field(..., description="The FX song the job is for.")
    filename: str = Field(..., description="The name the file gets in Drive.")
    mime_type: str = Field(..., description="The file's MIME type.")
    source_file_id: str | None = Field(
        default=None, description="The stored original a retag_fx_song job tags."
    )
    tags: FxTags | None = Field(
        default=None, description="The tags a retag_fx_song job writes."
    )
    tag: str | None = Field(
        default=None, description="The tagged file's Drive appProperty value."
    )
    event_only: bool | None = Field(
        default=None,
        description="Whether the tagged file goes in the event-only folder.",
    )
    tagged_with: str | None = Field(
        default=None, description="What the completion echoes as tagged_with."
    )
    replaces: str | None = Field(
        default=None,
        description='The file the tagged one replaces, echoed in the completion; "" for none.',
    )


class EventFxContext(BaseModel):
    """What a ``place_event_fx`` job's runner would pass to Drive: the tagged
    file to copy, the copy's Drive ``tag`` and ``filename``, and the event's
    FX folder (``subcategory`` ``""`` for the category folder itself)."""

    event_fx_id: str = Field(..., description="The event FX placement the job is for.")
    source_file_id: str = Field(..., description="The tagged FX file to copy.")
    tag: str = Field(..., description="The copy's Drive appProperty value.")
    filename: str = Field(..., description="The name the copy gets in Drive.")
    season_year: str = Field(..., description="The event's season folder name.")
    event_name: str = Field(..., description="The event's folder name.")
    category: str = Field(..., description="The FX category folder name.")
    subcategory: str = Field(
        ...,
        description='The subcategory folder name, "" for the category folder itself.',
    )


class DriveJob(BaseModel):
    """A claimed Drive job. A ``copy``, ``rename`` or ``move`` job's context
    is a :class:`JobContext` (it has a ``submission_id``), a share job's a
    :class:`ShareContext`, an FX song's a :class:`FxSongContext` and an
    event FX copy's an :class:`EventFxContext`."""

    id: str = Field(..., description="The job's id.")
    kind: str = Field(..., description="The job's kind, e.g. trash or copy.")
    file_id: str | None = Field(
        default=None,
        description="The Drive file the job works on, for the kinds that name one.",
    )
    attempts: int = Field(
        ..., description="How many failed attempts the API has recorded for the job."
    )
    lease_expires_at: int = Field(
        ..., description="When this claim's lease runs out (epoch milliseconds)."
    )
    context: (
        Annotated[
            JobContext | ShareContext | FxSongContext | EventFxContext,
            Field(union_mode="left_to_right"),
        ]
        | None
    ) = Field(
        default=None,
        description="What the job's runner would pass to Drive, as the API resolved it at the claim.",
    )


class CopyResult(BaseModel):
    """The copy a ``copy`` job made, or the tagged one it found
    (``reused``)."""

    file_id: str = Field(..., description="The copy's Drive file id.")
    reused: bool = Field(
        default=False,
        description="Whether the copy already existed, tagged for the submission.",
    )


class ShareFolderResult(BaseModel):
    """The event folder a ``share_event_folder`` job shared."""

    folder_id: str = Field(..., description="The shared event folder's Drive id.")


class MovedShare(BaseModel):
    """One folder or song file a ``move_user_shares`` job took the old
    address from: how many of its reader permissions were ``removed`` and,
    for a song file, whether sharing it with the new address went through
    (``shared``)."""

    kind: Literal["folder", "song_file"] = Field(
        ..., description="Whether it is an event folder or a song file."
    )
    file_id: str = Field(..., description="The folder's or file's Drive id.")
    removed: int = Field(
        ...,
        ge=0,
        description="How many reader permissions for the old address were removed.",
    )
    shared: bool | None = Field(
        default=None,
        description="For a song file, whether sharing it with the new address went through.",
    )


class MoveSharesResult(BaseModel):
    """Every share a ``move_user_shares`` job moved."""

    moved: list[MovedShare] = Field(
        ..., description="Each folder and song file the job moved shares on."
    )


class FxOriginalResult(BaseModel):
    """The original a ``build_fx_song`` job stored."""

    original_file_id: str = Field(
        ..., description="The stored original's Drive file id."
    )


class FxTaggedResult(BaseModel):
    """The tagged file a ``retag_fx_song`` job wrote, with the claim's
    ``tagged_with`` and ``replaces``."""

    file_id: str = Field(..., description="The tagged file's Drive id.")
    tagged_with: str = Field(..., description="The claim's tagged_with, echoed.")
    replaces: str = Field(..., description="The claim's replaces, echoed.")


class EventFxResult(BaseModel):
    """The copy a ``place_event_fx`` job made, its folder, and the claim's
    ``source_file_id``."""

    file_id: str = Field(..., description="The copy's Drive file id.")
    folder_id: str = Field(..., description="The Drive folder the copy is in.")
    source_file_id: str = Field(..., description="The claim's source_file_id, echoed.")


#: What a completion carries, for the kinds completed with a result.
CompletionResult = (
    CopyResult
    | ShareFolderResult
    | MoveSharesResult
    | FxOriginalResult
    | FxTaggedResult
    | EventFxResult
)


class KeptFolder(BaseModel):
    """An event folder the sweep must keep: its season and name as folder
    names."""

    season: str = Field(..., description="The season folder's name.")
    name: str = Field(..., description="The event folder's name.")


class SweepClaim(BaseModel):
    """A claimed folder sweep."""

    claim_id: str = Field(..., description="The sweep claim's id.")
    lease_expires_at: int = Field(
        ..., description="When the claim's lease runs out (epoch milliseconds)."
    )
    limit: int = Field(
        ..., ge=0, description="The most folders the sweep may trash this run."
    )
    keep: list[KeptFolder] = Field(
        ..., description="The event folders that belong to an event."
    )

    def keeps(self, season: str, name: str) -> bool:
        """Whether the folder ``<season>/Events/<name>`` belongs to an event."""
        return any(k.season == season and k.name == name for k in self.keep)


class _DriveJobClaim(BaseModel):
    job: DriveJob | None = Field(
        ..., description="The claimed job, or None when nothing is due."
    )


class _SweepClaimAnswer(BaseModel):
    claim: SweepClaim | None = Field(
        ..., description="The sweep claim, or None while another claim holds it."
    )


class SongClaim(BaseModel):
    """A song leased to the worker for one of its song steps: the song and
    its Drive file to download."""

    claim_id: str = Field(..., description="The claim's id.")
    lease_expires_at: int = Field(
        ..., description="When the claim's lease runs out (epoch milliseconds)."
    )
    song_id: str = Field(..., description="The song to measure.")
    drive_file_id: str = Field(..., description="The song's file in Drive.")


class AudioCheckClaim(SongClaim):
    """A song leased for its audio check."""

    extension: str | None = Field(
        default=None,
        description="The extension the song's names give; None: read it from the bytes.",
    )
    peaks: int = Field(..., ge=0, description="How many waveform points to draw.")


class WaveformClaim(SongClaim):
    """A song leased for its waveform."""

    suffix: str = Field(..., description="The suffix to decode the file under.")
    peaks: int = Field(..., ge=0, description="How many waveform points to draw.")


class AudioCheckResult(BaseModel):
    """What the worker measured of a song's file, as the API's check stores
    it: None where a value was not measured, ``error`` when the file could
    not be measured (with whatever was measured before)."""

    extension: str | None = Field(
        default=None, description="The file's extension, without the dot."
    )
    codec: str | None = Field(default=None, description="The audio codec.")
    container: str | None = Field(default=None, description="The container format.")
    sample_rate_hz: int | None = Field(default=None, description="The sample rate.")
    bit_depth: int | None = Field(
        default=None, description="The bit depth, where the codec has one."
    )
    bitrate_bps: int | None = Field(
        default=None, description="The stream's bitrate, else the file's."
    )
    channels: int | None = Field(default=None, description="How many channels.")
    duration_s: float | None = Field(
        default=None, description="How long the file plays, in seconds."
    )
    integrated_lufs: float | None = Field(
        default=None, description="Integrated loudness, LUFS."
    )
    true_peak_dbtp: float | None = Field(default=None, description="True peak, dBTP.")
    max_short_term_lufs: float | None = Field(
        default=None, description="The loudest short-term loudness, LUFS."
    )
    loudness_range_lu: float | None = Field(
        default=None, description="Loudness range, LU."
    )
    waveform_peaks: list[float] | None = Field(
        default=None, description="Each stretch's peak, 0 to 1, in play order."
    )
    waveform_rms: list[float] | None = Field(
        default=None, description="Each stretch's RMS level, 0 to 1, in play order."
    )
    error: str | None = Field(
        default=None, description="Why the file could not be measured."
    )


class _SongClaimAnswer(BaseModel):
    claim: dict[str, Any] | None = Field(
        ..., description="The song claim, or None when no song is due."
    )


class SongTags(BaseModel):
    """The tags a song build writes into the file."""

    title: str = Field(..., description="The title tag.")
    artist: str = Field(..., description="The artist tag.")
    year: str = Field(..., description="The year tag: the song's season.")
    genre: str = Field(..., description="The genre tag.")


class SongBuildClaim(BaseModel):
    """A song build leased to the worker with the build's own claim: what to
    upload, where, with which tags and appProperties, who to share it with,
    and the file already recorded for it (None: upload one)."""

    claim_id: str = Field(..., description="The build's claim id.")
    lease_expires_at: int = Field(
        ..., description="When the claim's lease runs out (epoch milliseconds)."
    )
    song_id: str = Field(..., description="The song being built.")
    attempts: int = Field(
        ..., description="How many failed attempts the API has recorded for it."
    )
    filename: str = Field(..., description="The reserved name the file gets in Drive.")
    mime_type: str = Field(..., description="The file's MIME type.")
    folder_id: str = Field(..., description="The Drive folder to upload into.")
    drive_file_id: str | None = Field(
        default=None,
        description="The file already uploaded for the song; None: upload one.",
    )
    app_properties: dict[str, str] = Field(
        ..., description="The appProperties to store on the file, as given."
    )
    tags: SongTags = Field(..., description="The tags to write into the file.")
    share_with: list[str] = Field(
        ..., description="The addresses to give reader access to the file."
    )


class RecordedSongFile(BaseModel):
    """The build's file as the API keeps it: the one posted, or, when the
    build had one already (``recorded`` false), that one."""

    song_id: str = Field(..., description="The song being built.")
    drive_file_id: str = Field(..., description="The file the build keeps.")
    recorded: bool = Field(
        ..., description="Whether the file posted is the one recorded."
    )


class _SongBuildClaimAnswer(BaseModel):
    claim: SongBuildClaim | None = Field(
        ..., description="The build's claim, or None when no build is due."
    )


#: The route segment of each song step, and of song builds, whose fail
#: route has the song steps' shape.
SONG_LENGTHS = "song-lengths"
AUDIO_CHECKS = "audio-checks"
WAVEFORMS = "waveforms"
SONG_BUILDS = "song-builds"


def _error_of(response: httpx.Response) -> WorkerApiError:
    code, message = "HTTP_ERROR", response.reason_phrase or "error"
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = str(body["error"].get("code") or code)
        message = str(body["error"].get("message") or message)
    if response.status_code == 409 and code == NOT_HANDED:
        return NotHandedToWorker(response.status_code, code, message)
    if response.status_code == 409 and code == LEASE_LOST:
        return LeaseLost(response.status_code, code, message)
    return WorkerApiError(response.status_code, code, message)


class WorkerApi:
    """api-deejaytools' worker routes, as this cog calls them."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        # no-retry: building the client sends no request; every request goes
        # through _send, which retries transport errors and 502/503/504.
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        )
        self._sleep = sleep

    @classmethod
    def from_env(cls) -> WorkerApi:
        """The client for this environment's API, with this cog's key."""
        return cls(config.api_base_url(), config.api_key())

    def close(self) -> None:
        """Close the client's connections."""
        self._client.close()

    def _send(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = TIMEOUT_SECONDS,
    ) -> httpx.Response:
        """Send the request and return its successful answer. Retries a
        transport error or a 502/503/504; raises :class:`WorkerApiError` on
        any other error answer."""
        last: Exception | None = None
        for attempt in range(1, ATTEMPTS + 1):
            try:
                response = self._client.request(
                    method, path, json=body, timeout=timeout
                )
            except httpx.TransportError as exc:
                last = exc
            else:
                if response.status_code not in RETRY_STATUSES:
                    if response.is_error:
                        raise _error_of(response)
                    return response
                last = _error_of(response)
            if attempt < ATTEMPTS:
                self._sleep(BACKOFF_SECONDS * attempt)
        assert last is not None
        raise last

    def _post(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = TIMEOUT_SECONDS,
    ) -> Any:
        """POST ``body`` and return the envelope's ``data``."""
        return self._send("POST", path, body, timeout=timeout).json()["data"]

    def claim_drive_job(self) -> DriveJob | None:
        """The oldest due Drive job handed to the worker, now leased to it,
        or None."""
        data = self._post("/v1/worker/drive-jobs/claim")
        return _DriveJobClaim.model_validate(data).job

    def staged_bytes(self, job_id: str) -> bytes:
        """The bytes an FX upload staged for the ``build_fx_song`` job this
        worker holds. Raises :class:`WorkerApiError` (404) when nothing is
        staged any more, :class:`LeaseLost` when this claim's lease has run out."""
        return self._send("GET", f"/v1/worker/drive-jobs/{job_id}/staged").content

    def complete_drive_job(
        self, job_id: str, result: CompletionResult | None = None
    ) -> None:
        """Record that the job is done: a ``copy``, ``share_event_folder``,
        ``move_user_shares`` or FX job with its ``result``, which the API
        requires, any other kind with none. Unset optional fields (a folder's
        ``shared``) are left out."""
        body = (
            {"result": result.model_dump(exclude_none=True)}
            if result is not None
            else None
        )
        self._post(f"/v1/worker/drive-jobs/{job_id}/complete", body)

    def fail_drive_job(self, job_id: str, error: str, *, refused: bool) -> None:
        """Record that the job failed: retried with backoff by the API, or,
        ``refused``, failed for good at once."""
        text = (error.strip() or "error")[:ERROR_TEXT_LIMIT]
        self._post(
            f"/v1/worker/drive-jobs/{job_id}/fail",
            {"error": text, "refused": refused},
        )

    def claim_folder_sweep(self) -> SweepClaim | None:
        """The folder sweep's lease and the folders it must keep, or None
        while another claim holds it."""
        data = self._post("/v1/worker/folder-sweep/claim")
        return _SweepClaimAnswer.model_validate(data).claim

    def complete_folder_sweep(self, claim_id: str, trashed: int) -> None:
        """Release the sweep's lease, saying how many folders it trashed."""
        self._post(f"/v1/worker/folder-sweep/{claim_id}/complete", {"trashed": trashed})

    def _claim_song(self, step: str) -> dict[str, Any] | None:
        """The song ``step``'s claim route leased, or None."""
        data = self._post(f"/v1/worker/{step}/claim")
        return _SongClaimAnswer.model_validate(data).claim

    def claim_song_length(self) -> SongClaim | None:
        """The next song without a length, leased to the worker, or None."""
        claim = self._claim_song(SONG_LENGTHS)
        return None if claim is None else SongClaim.model_validate(claim)

    def claim_audio_check(self) -> AudioCheckClaim | None:
        """The next song due for its audio check, leased to the worker, or
        None."""
        claim = self._claim_song(AUDIO_CHECKS)
        return None if claim is None else AudioCheckClaim.model_validate(claim)

    def claim_waveform(self) -> WaveformClaim | None:
        """The next measured song without its waveform, leased to the
        worker, or None."""
        claim = self._claim_song(WAVEFORMS)
        return None if claim is None else WaveformClaim.model_validate(claim)

    def complete_song_length(self, claim_id: str, duration_ms: int) -> None:
        """Record the length read from the song's headers."""
        self._post(
            f"/v1/worker/{SONG_LENGTHS}/{claim_id}/complete",
            {"duration_ms": duration_ms},
        )

    def complete_audio_check(self, claim_id: str, result: AudioCheckResult) -> None:
        """Record the song's measurements, every field sent (None as null).
        The API adds SH Labs' AI detection inside this request, so it may
        take minutes (:data:`AUDIO_CHECK_TIMEOUT_SECONDS`)."""
        self._post(
            f"/v1/worker/{AUDIO_CHECKS}/{claim_id}/complete",
            result.model_dump(),
            timeout=AUDIO_CHECK_TIMEOUT_SECONDS,
        )

    def complete_waveform(
        self, claim_id: str, peaks: list[float], rms: list[float]
    ) -> None:
        """Record the song's waveform: as many peaks as RMS levels."""
        self._post(
            f"/v1/worker/{WAVEFORMS}/{claim_id}/complete",
            {"waveform_peaks": peaks, "waveform_rms": rms},
        )

    def fail_song_step(self, step: str, claim_id: str, error: str) -> None:
        """Record that ``step`` could not be done for the claimed song: the
        API stamps a song step as tried, for another try a day later, and
        retries a song build with its backoff."""
        text = (error.strip() or "error")[:ERROR_TEXT_LIMIT]
        self._post(f"/v1/worker/{step}/{claim_id}/fail", {"error": text})

    def claim_song_build(self) -> SongBuildClaim | None:
        """The song build due first, leased to the worker with the build's
        own claim, or None."""
        data = self._post(f"/v1/worker/{SONG_BUILDS}/claim")
        return _SongBuildClaimAnswer.model_validate(data).claim

    def renew_song_build(self, claim_id: str) -> int:
        """Renew the build's lease; when it now runs out (epoch
        milliseconds)."""
        data = self._post(f"/v1/worker/{SONG_BUILDS}/{claim_id}/renew")
        return int(data["lease_expires_at"])

    def song_build_bytes(self, claim_id: str) -> bytes:
        """The upload's bytes, as staged, for the build this worker holds."""
        return self._send("GET", f"/v1/worker/{SONG_BUILDS}/{claim_id}/staged").content

    def record_song_build_file(self, claim_id: str, file_id: str) -> RecordedSongFile:
        """Record the file the build uploaded; the file the API keeps."""
        data = self._post(
            f"/v1/worker/{SONG_BUILDS}/{claim_id}/drive-file", {"file_id": file_id}
        )
        return RecordedSongFile.model_validate(data)

    def complete_song_build(self, claim_id: str, duration_ms: int | None) -> None:
        """Record that the build finished, with the length read from the
        bytes (None when not read)."""
        self._post(
            f"/v1/worker/{SONG_BUILDS}/{claim_id}/complete",
            {"duration_ms": duration_ms},
        )
