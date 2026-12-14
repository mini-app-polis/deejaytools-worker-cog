"""The Lambda handler end to end: an SQS event in, real requests to
api-deejaytools' worker routes, Drive work, and what goes back to the
queue."""

from __future__ import annotations

import json
from typing import Any

import httpx
import respx

from deejaytools_worker_cog import worker
from tests.unit.fakes import FakeDrive

DRIVE_JOB = {
    "type": "deejaytools.drive-job",
    "version": 1,
    "payload": {"job_type": "trash", "job_id": "j1"},
}
SWEEP = {
    "type": "deejaytools.folder-sweep",
    "version": 1,
    "payload": {"job_type": "folder_sweep"},
}
NO_FAILURES: dict[str, list[Any]] = {"batchItemFailures": []}


def _event(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "Records": [
            {
                "messageId": "m1",
                "body": json.dumps(body),
                "attributes": {"ApproximateReceiveCount": "1"},
            }
        ]
    }


def _job(id: str, file_id: str) -> dict[str, Any]:
    return {
        "id": id,
        "kind": "trash",
        "file_id": file_id,
        "attempts": 0,
        "lease_expires_at": 1,
        "context": None,
    }


def _data(value: Any) -> httpx.Response:
    return httpx.Response(200, json={"data": value})


def test_a_drive_job_message_claims_runs_and_completes_every_due_job(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    drive.add("root", "f1.mp3", folder=False, id="f1")
    claim = api.post("/v1/worker/drive-jobs/claim").mock(
        side_effect=[_data({"job": _job("j1", "f1")}), _data({"job": None})]
    )
    complete = api.post("/v1/worker/drive-jobs/j1/complete").mock(
        return_value=_data({})
    )

    assert worker.lambda_handler(_event(DRIVE_JOB), None) == NO_FAILURES

    assert claim.call_count == 2 and complete.call_count == 1
    assert claim.calls[0].request.headers["Authorization"] == "Bearer worker-key"
    assert drive.nodes["f1"].parents == {drive.path("_deprecated")}


def test_a_drive_error_is_reported_to_the_api_and_the_message_is_done(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    drive.fail["move_file"] = RuntimeError("drive 500")
    drive.add("root", "f1.mp3", folder=False, id="f1")
    api.post("/v1/worker/drive-jobs/claim").mock(
        side_effect=[_data({"job": _job("j1", "f1")}), _data({"job": None})]
    )
    fail = api.post("/v1/worker/drive-jobs/j1/fail").mock(return_value=_data({}))

    assert worker.lambda_handler(_event(DRIVE_JOB), None) == NO_FAILURES

    body = json.loads(fail.calls[0].request.content)
    assert body["refused"] is False and "drive 500" in body["error"]


def test_a_503_from_the_api_is_retried_within_the_run(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    claim = api.post("/v1/worker/drive-jobs/claim").mock(
        side_effect=[httpx.Response(503), _data({"job": None})]
    )

    assert worker.lambda_handler(_event(DRIVE_JOB), None) == NO_FAILURES
    assert claim.call_count == 2


def test_a_job_type_not_handed_to_the_worker_ends_the_run_quietly(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    api.post("/v1/worker/drive-jobs/claim").mock(
        return_value=httpx.Response(
            409, json={"error": {"code": "NOT_HANDED_TO_WORKER", "message": "off"}}
        )
    )

    assert worker.lambda_handler(_event(DRIVE_JOB), None) == NO_FAILURES
    assert drive.calls == []


def test_a_folder_sweep_message_trashes_unmapped_empty_folders_and_releases(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    kept = drive.path("2026", "Events", "Kept")
    gone = drive.path("2026", "Events", "Gone")
    api.post("/v1/worker/folder-sweep/claim").mock(
        return_value=_data(
            {
                "claim": {
                    "claim_id": "c1",
                    "lease_expires_at": 1,
                    "limit": 5,
                    "keep": [{"season": "2026", "name": "Kept"}],
                }
            }
        )
    )
    release = api.post("/v1/worker/folder-sweep/c1/complete").mock(
        return_value=_data({})
    )

    assert worker.lambda_handler(_event(SWEEP), None) == NO_FAILURES

    assert drive.nodes[gone].trashed and not drive.nodes[kept].trashed
    assert json.loads(release.calls[0].request.content) == {"trashed": 1}


def test_an_api_that_keeps_failing_sends_the_message_back(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    api.post("/v1/worker/drive-jobs/claim").mock(return_value=httpx.Response(503))

    result = worker.lambda_handler(_event(DRIVE_JOB), None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
