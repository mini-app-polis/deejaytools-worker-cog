"""Song builds end to end: an SQS event in, the real client's requests to
api-deejaytools' song-build routes, the staged bytes tagged and uploaded to
the in-memory Drive, the file recorded, shared and the build completed."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from mini_app_polis.deadline import RunDeadlineReached

from deejaytools_worker_cog import audio, worker
from tests.unit.fakes import FakeDrive, mp3_bytes

NO_FAILURES: dict[str, list[Any]] = {"batchItemFailures": []}
ROUTES = "/v1/worker/song-builds"

SONG_BUILD = {
    "Records": [
        {
            "messageId": "m1",
            "body": json.dumps(
                {
                    "type": "deejaytools.song-build",
                    "version": 1,
                    "payload": {"job_type": "song_build", "song_id": "s1"},
                }
            ),
            "attributes": {"ApproximateReceiveCount": "1"},
        }
    ]
}


def _data(value: Any) -> httpx.Response:
    return httpx.Response(200, json={"data": value})


def _conflict(code: str) -> httpx.Response:
    return httpx.Response(409, json={"error": {"code": code, "message": "m"}})


def _claim(**fields: Any) -> dict[str, Any]:
    return {
        "claim_id": "b1",
        "lease_expires_at": 1,
        "song_id": "s1",
        "attempts": 0,
        "filename": "Ann & Bob - Novice.mp3",
        "mime_type": "audio/mpeg",
        "folder_id": "d1",
        "drive_file_id": None,
        "app_properties": {
            "deejaytools_song_id": "s1",
            "deejaytools_test_file": "1",
        },
        "tags": {
            "title": "Ann & Bob",
            "artist": "Novice | Routine",
            "year": "2026",
            "genre": "_Routine_",
        },
        "share_with": ["ann@example.com"],
        **fields,
    }


def _sent(route: respx.Route, index: int = 0) -> Any:
    return json.loads(route.calls[index].request.content)


def _routes(api: respx.MockRouter, *claims: dict[str, Any]) -> dict[str, respx.Route]:
    """Every song-build route, the claim answering ``claims`` then none."""
    return {
        "claim": api.post(f"{ROUTES}/claim").mock(
            side_effect=[_data({"claim": c}) for c in claims] + [_data({"claim": None})]
        ),
        "renew": api.post(f"{ROUTES}/b1/renew").mock(
            return_value=_data(
                {"claim_id": "b1", "song_id": "s1", "lease_expires_at": 2}
            )
        ),
        "staged": api.get(f"{ROUTES}/b1/staged").mock(
            return_value=httpx.Response(
                200,
                content=mp3_bytes(),
                headers={"content-type": "application/octet-stream"},
            )
        ),
        "file": api.post(f"{ROUTES}/b1/drive-file").mock(
            side_effect=lambda request: _data(
                {
                    "claim_id": "b1",
                    "song_id": "s1",
                    "drive_file_id": json.loads(request.content)["file_id"],
                    "recorded": True,
                }
            )
        ),
        "complete": api.post(f"{ROUTES}/b1/complete").mock(
            return_value=_data({"claim_id": "b1", "song_id": "s1", "built": True})
        ),
        "fail": api.post(f"{ROUTES}/b1/fail").mock(
            return_value=_data({"claim_id": "b1", "song_id": "s1"})
        ),
    }


def _uploads(drive: FakeDrive) -> list[str]:
    return [i for i, n in drive.nodes.items() if "d1" in n.parents]


@pytest.fixture
def folder(drive: FakeDrive) -> str:
    """The division folder the claim names."""
    return drive.add("root", "Novice", id="d1")


def test_a_song_is_tagged_uploaded_recorded_shared_and_completed(
    api: respx.MockRouter, drive: FakeDrive, folder: str
) -> None:
    routes = _routes(api, _claim())

    assert worker.lambda_handler(SONG_BUILD, None) == NO_FAILURES

    (file_id,) = _uploads(drive)
    node = drive.nodes[file_id]
    assert node.name == "Ann & Bob - Novice.mp3"
    assert node.app_properties == _claim()["app_properties"]
    assert node.content != mp3_bytes()
    assert node.permissions == [("ann@example.com", "reader")]
    assert routes["renew"].call_count == 2
    assert _sent(routes["file"]) == {"file_id": file_id}
    assert _sent(routes["complete"]) == {
        "duration_ms": audio.read_duration_ms(mp3_bytes())
    }
    assert routes["claim"].call_count == 2
    assert not routes["fail"].called


def test_a_crash_after_the_upload_never_uploads_a_second_file(
    api: respx.MockRouter, drive: FakeDrive, folder: str
) -> None:
    routes = _routes(api, _claim())
    routes["file"].mock(side_effect=RunDeadlineReached("the run ran out"))

    first = worker.lambda_handler(SONG_BUILD, None)

    assert first == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    (file_id,) = _uploads(drive)
    assert not routes["complete"].called and not routes["fail"].called

    # The API found the uploaded file by its appProperty and hands it out.
    api.routes.clear()
    retry = _routes(api, _claim(drive_file_id=file_id, attempts=1))

    assert worker.lambda_handler(SONG_BUILD, None) == NO_FAILURES

    assert _uploads(drive) == [file_id]
    assert not retry["staged"].called and not retry["file"].called
    assert not retry["renew"].called
    assert _sent(retry["complete"]) == {"duration_ms": None}
    assert drive.nodes[file_id].permissions == [("ann@example.com", "reader")]


def test_a_lost_lease_is_skipped_and_the_message_is_done(
    api: respx.MockRouter, drive: FakeDrive, folder: str
) -> None:
    routes = _routes(api, _claim())
    routes["staged"].mock(return_value=_conflict("LEASE_LOST"))

    assert worker.lambda_handler(SONG_BUILD, None) == NO_FAILURES

    assert _uploads(drive) == []
    assert not routes["fail"].called and not routes["complete"].called
    assert routes["claim"].call_count == 2


def test_a_build_drive_refuses_is_failed_with_its_error(
    api: respx.MockRouter, drive: FakeDrive, folder: str
) -> None:
    drive.fail["upload_bytes"] = RuntimeError("drive answered 503")
    routes = _routes(api, _claim())

    assert worker.lambda_handler(SONG_BUILD, None) == NO_FAILURES

    assert _sent(routes["fail"]) == {"error": "drive answered 503"}
    assert not routes["file"].called and not routes["complete"].called


def test_song_builds_not_handed_to_the_worker_end_the_run_quietly(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    claim = api.post(f"{ROUTES}/claim").mock(
        return_value=_conflict("NOT_HANDED_TO_WORKER")
    )

    assert worker.lambda_handler(SONG_BUILD, None) == NO_FAILURES
    assert claim.call_count == 1
    assert drive.calls == []
