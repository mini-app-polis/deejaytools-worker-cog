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

Anything else that is not a 2xx is :class:`WorkerApiError`. The shapes are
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

#: Seconds per request. Every call is one small JSON body.
TIMEOUT_SECONDS = 30.0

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
    """The claim no longer holds its lease."""


class JobContext(BaseModel):
    """What a ``copy``, ``rename`` or ``move`` job's runner would pass to
    Drive, as the API resolved it at the claim. Each kind gets its own
    fields: ``copy`` ``source_file_id`` and the destination; ``rename``
    ``file_id``; ``move`` ``file_id`` and the destination. ``subfolder`` is
    ``""`` for the division folder itself."""

    submission_id: str
    filename: str
    file_id: str | None = None
    source_file_id: str | None = None
    season_year: str | None = None
    event_name: str | None = None
    division: str | None = None
    subfolder: str | None = None


class ShareContext(BaseModel):
    """What a share job's runner would pass to Drive, as the API resolved it
    at the claim. Each kind gets its own fields: ``share_event_folder``
    ``email`` and the folder (``season_year``, ``event_name``);
    ``unshare_event_folder`` ``email`` and ``folder_ids``; ``share_song``
    ``file_id`` and the partner's ``email``; ``move_user_shares``
    ``previous_email``, ``email``, ``folder_ids`` and ``song_file_ids``.
    ``event_id``, ``user_id`` and ``song_id`` are for logs and reasons: an
    address never goes into either."""

    email: str
    event_id: str | None = None
    user_id: str | None = None
    song_id: str | None = None
    file_id: str | None = None
    season_year: str | None = None
    event_name: str | None = None
    previous_email: str | None = None
    folder_ids: list[str] | None = None
    song_file_ids: list[str] | None = None


class DriveJob(BaseModel):
    """A claimed Drive job. A ``copy``, ``rename`` or ``move`` job's context
    is a :class:`JobContext` (it has a ``submission_id``), a share job's a
    :class:`ShareContext`."""

    id: str
    kind: str
    file_id: str | None = None
    attempts: int
    lease_expires_at: int
    context: (
        Annotated[JobContext | ShareContext, Field(union_mode="left_to_right")] | None
    ) = None


class CopyResult(BaseModel):
    """The copy a ``copy`` job made, or the tagged one it found
    (``reused``)."""

    file_id: str
    reused: bool = False


class ShareFolderResult(BaseModel):
    """The event folder a ``share_event_folder`` job shared."""

    folder_id: str


class MovedShare(BaseModel):
    """One folder or song file a ``move_user_shares`` job took the old
    address from: how many of its reader permissions were ``removed`` and,
    for a song file, whether sharing it with the new address went through
    (``shared``)."""

    kind: Literal["folder", "song_file"]
    file_id: str
    removed: int = Field(..., ge=0)
    shared: bool | None = None


class MoveSharesResult(BaseModel):
    """Every share a ``move_user_shares`` job moved."""

    moved: list[MovedShare]


#: What a completion carries, for the kinds completed with a result.
CompletionResult = CopyResult | ShareFolderResult | MoveSharesResult


class KeptFolder(BaseModel):
    """An event folder the sweep must keep: its season and name as folder
    names."""

    season: str
    name: str


class SweepClaim(BaseModel):
    """A claimed folder sweep."""

    claim_id: str
    lease_expires_at: int
    limit: int = Field(..., ge=0)
    keep: list[KeptFolder]

    def keeps(self, season: str, name: str) -> bool:
        """Whether the folder ``<season>/Events/<name>`` belongs to an event."""
        return any(k.season == season and k.name == name for k in self.keep)


class _DriveJobClaim(BaseModel):
    job: DriveJob | None


class _SweepClaimAnswer(BaseModel):
    claim: SweepClaim | None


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
        self._client.close()

    def _post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        """POST ``body`` and return the envelope's ``data``. Retries a
        transport error or a 502/503/504; raises :class:`WorkerApiError` on
        any other error answer."""
        last: Exception | None = None
        for attempt in range(1, ATTEMPTS + 1):
            try:
                response = self._client.post(path, json=body)
            except httpx.TransportError as exc:
                last = exc
            else:
                if response.status_code not in RETRY_STATUSES:
                    if response.is_error:
                        raise _error_of(response)
                    return response.json()["data"]
                last = _error_of(response)
            if attempt < ATTEMPTS:
                self._sleep(BACKOFF_SECONDS * attempt)
        assert last is not None
        raise last

    def claim_drive_job(self) -> DriveJob | None:
        """The oldest due Drive job handed to the worker, now leased to it,
        or None."""
        data = self._post("/v1/worker/drive-jobs/claim")
        return _DriveJobClaim.model_validate(data).job

    def complete_drive_job(
        self, job_id: str, result: CompletionResult | None = None
    ) -> None:
        """Record that the job is done: a ``copy``, ``share_event_folder`` or
        ``move_user_shares`` job with its ``result``, which the API requires,
        any other kind with none. Unset optional fields (a folder's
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
