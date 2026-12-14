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
from typing import Any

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


class DriveJob(BaseModel):
    """A claimed Drive job."""

    id: str
    kind: str
    file_id: str | None = None
    attempts: int
    lease_expires_at: int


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

    def complete_drive_job(self, job_id: str) -> None:
        """Record that the job is done."""
        self._post(f"/v1/worker/drive-jobs/{job_id}/complete")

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
