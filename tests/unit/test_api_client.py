"""The api-deejaytools client: auth, envelopes, error codes and retries.
No network: every answer comes from a respx router, mounted as the
client's transport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from deejaytools_worker_cog import config
from deejaytools_worker_cog.api_client import (
    ATTEMPTS,
    AUDIO_CHECK_TIMEOUT_SECONDS,
    AUDIO_CHECKS,
    ERROR_TEXT_LIMIT,
    TIMEOUT_SECONDS,
    AudioCheckClaim,
    AudioCheckResult,
    CopyResult,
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
    SongBuildClaim,
    SweepClaim,
    WorkerApi,
    WorkerApiError,
)


def _api(
    answers: list[Any], seen: list[httpx.Request]
) -> tuple[WorkerApi, list[float]]:
    """A client whose requests are answered from ``answers`` in order: a
    (status, body) pair, or an exception to raise."""
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body)

    router = respx.Router(assert_all_called=False)
    router.route().mock(side_effect=handler)
    api = WorkerApi(
        "https://api.example/",
        "worker-key",
        transport=httpx.MockTransport(router.handler),
        sleep=sleeps.append,
    )
    return api, sleeps


def _ok(data: Any) -> tuple[int, dict[str, Any]]:
    return 200, {"data": data, "meta": {"version": "v1", "count": 1, "total": 1}}


def _err(status: int, code: str) -> tuple[int, dict[str, Any]]:
    return status, {"error": {"code": code, "message": f"{code} happened"}}


JOB = {
    "id": "j1",
    "kind": "trash",
    "file_id": "f1",
    "attempts": 2,
    "lease_expires_at": 9,
}


def test_claim_sends_the_named_key_and_reads_the_job() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_ok({"job": JOB})], seen)
    job = api.claim_drive_job()
    assert job is not None
    assert (job.id, job.kind, job.file_id, job.attempts) == ("j1", "trash", "f1", 2)
    assert seen[0].method == "POST"
    assert seen[0].url == "https://api.example/v1/worker/drive-jobs/claim"
    assert seen[0].headers["Authorization"] == "Bearer worker-key"


def test_claim_reads_a_copy_jobs_context() -> None:
    context = {
        "submission_id": "s1",
        "source_file_id": "src",
        "filename": "song.mp3",
        "season_year": "2026",
        "event_name": "Fling",
        "division": "Novice",
        "subfolder": "",
    }
    copy = {**JOB, "kind": "copy", "file_id": None, "context": context}
    api, _ = _api([_ok({"job": copy})], [])
    job = api.claim_drive_job()
    assert job is not None and job.context is not None
    assert job.context.model_dump(exclude_none=True) == context


def test_a_trash_claim_has_no_context() -> None:
    api, _ = _api([_ok({"job": JOB})], [])
    job = api.claim_drive_job()
    assert job is not None and job.context is None


def test_complete_sends_a_copy_jobs_copy_and_nothing_otherwise() -> None:
    seen: list[httpx.Request] = []
    done = _ok({"id": "j1", "status": "done"})
    api, _ = _api([done, done], seen)
    api.complete_drive_job("j1", CopyResult(file_id="c1", reused=True))
    api.complete_drive_job("j2")
    assert seen[0].url.path == "/v1/worker/drive-jobs/j1/complete"
    assert json.loads(seen[0].content) == {"result": {"file_id": "c1", "reused": True}}
    assert seen[1].url.path == "/v1/worker/drive-jobs/j2/complete"
    assert seen[1].content == b""


def test_claim_reads_a_share_jobs_context_and_a_copys_as_its_own() -> None:
    share = {
        **JOB,
        "kind": "move_user_shares",
        "file_id": None,
        "context": {
            "user_id": "u1",
            "previous_email": "old@example.com",
            "email": "new@example.com",
            "folder_ids": ["f1"],
            "song_file_ids": [],
        },
    }
    copy = {
        **JOB,
        "kind": "copy",
        "context": {"submission_id": "s1", "filename": "song.mp3"},
    }
    api, _ = _api([_ok({"job": share}), _ok({"job": copy})], [])
    moved, copied = api.claim_drive_job(), api.claim_drive_job()
    assert moved is not None and isinstance(moved.context, ShareContext)
    assert moved.context.model_dump(exclude_none=True) == share["context"]
    assert copied is not None and isinstance(copied.context, JobContext)


def test_complete_sends_a_share_jobs_result_without_unset_fields() -> None:
    seen: list[httpx.Request] = []
    done = _ok({"id": "j1", "status": "done"})
    api, _ = _api([done, done], seen)
    api.complete_drive_job("j1", ShareFolderResult(folder_id="f1"))
    api.complete_drive_job(
        "j2",
        MoveSharesResult(
            moved=[
                MovedShare(kind="folder", file_id="f1", removed=1),
                MovedShare(kind="song_file", file_id="s1", removed=0, shared=False),
            ]
        ),
    )
    assert json.loads(seen[0].content) == {"result": {"folder_id": "f1"}}
    assert json.loads(seen[1].content) == {
        "result": {
            "moved": [
                {"kind": "folder", "file_id": "f1", "removed": 1},
                {"kind": "song_file", "file_id": "s1", "removed": 0, "shared": False},
            ]
        }
    }


RETAG_CONTEXT = {
    "fx_song_id": "fx1",
    "source_file_id": "orig1",
    "tags": {"title": "Air Horn", "artist": "Stingers", "genre": "_FX_"},
    "mime_type": "audio/mpeg",
    "filename": "Air Horn.mp3",
    "tag": "fx1:abc",
    "event_only": False,
    "tagged_with": "Air Horn\x1fStingers",
    "replaces": "",
}
PLACE_CONTEXT = {
    "event_fx_id": "efx1",
    "source_file_id": "tagged1",
    "tag": "efx1:tagged1",
    "filename": "Air Horn.mp3",
    "season_year": "2026",
    "event_name": "Fling",
    "category": "Walk-on",
    "subcategory": "",
}


@pytest.mark.parametrize(
    ("kind", "context", "model"),
    [
        (
            "build_fx_song",
            {"fx_song_id": "fx1", "filename": "horn.mp3", "mime_type": "audio/mpeg"},
            FxSongContext,
        ),
        ("retag_fx_song", RETAG_CONTEXT, FxSongContext),
        ("place_event_fx", PLACE_CONTEXT, EventFxContext),
    ],
)
def test_claim_reads_each_fx_jobs_context_whole(
    kind: str, context: dict[str, Any], model: type
) -> None:
    claimed = {**JOB, "kind": kind, "file_id": None, "context": context}
    api, _ = _api([_ok({"job": claimed})], [])
    job = api.claim_drive_job()
    assert job is not None and job.context is not None
    assert type(job.context) is model
    assert job.context.model_dump(exclude_none=True) == context


def test_complete_sends_each_fx_jobs_result_with_an_empty_replaces() -> None:
    seen: list[httpx.Request] = []
    done = _ok({"id": "j1", "status": "done"})
    api, _ = _api([done, done, done], seen)
    api.complete_drive_job("j1", FxOriginalResult(original_file_id="o1"))
    api.complete_drive_job(
        "j2", FxTaggedResult(file_id="t1", tagged_with="k", replaces="")
    )
    api.complete_drive_job(
        "j3", EventFxResult(file_id="c1", folder_id="d1", source_file_id="t1")
    )
    assert [json.loads(r.content) for r in seen] == [
        {"result": {"original_file_id": "o1"}},
        {"result": {"file_id": "t1", "tagged_with": "k", "replaces": ""}},
        {"result": {"file_id": "c1", "folder_id": "d1", "source_file_id": "t1"}},
    ]


def test_staged_bytes_are_read_from_the_jobs_staged_route() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            content=b"\xff\xfbaudio",
            headers={"content-type": "application/octet-stream"},
        )

    api = WorkerApi(
        "https://api.example/", "worker-key", transport=httpx.MockTransport(handler)
    )
    assert api.staged_bytes("j1") == b"\xff\xfbaudio"
    assert (seen[0].method, seen[0].url.path) == (
        "GET",
        "/v1/worker/drive-jobs/j1/staged",
    )
    assert seen[0].headers["Authorization"] == "Bearer worker-key"
    assert seen[0].content == b""


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        (_err(404, "NOT_FOUND"), WorkerApiError),
        (_err(409, "LEASE_LOST"), LeaseLost),
    ],
)
def test_staged_bytes_nothing_staged_or_a_lost_lease_raise(
    answer: Any, kind: type[WorkerApiError]
) -> None:
    api, _ = _api([answer], [])
    with pytest.raises(kind) as raised:
        api.staged_bytes("j1")
    assert type(raised.value) is kind
    assert raised.value.status == answer[0]


def test_staged_bytes_after_a_gateway_error_are_retried() -> None:
    seen: list[httpx.Request] = []
    answers = [httpx.Response(503), httpx.Response(200, content=b"abc")]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answers.pop(0)

    api = WorkerApi(
        "https://api.example/",
        "k",
        transport=httpx.MockTransport(handler),
        sleep=lambda *_: None,
    )
    assert api.staged_bytes("j1") == b"abc"
    assert len(seen) == 2


def test_claim_with_nothing_due_is_none() -> None:
    api, _ = _api([_ok({"job": None})], [])
    assert api.claim_drive_job() is None


def test_fail_posts_the_error_and_whether_it_is_refused() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_ok({"id": "j1"})], seen)
    api.fail_drive_job("j1", "drive answered 503", refused=False)
    assert seen[0].url.path == "/v1/worker/drive-jobs/j1/fail"
    assert json.loads(seen[0].content) == {
        "error": "drive answered 503",
        "refused": False,
    }


def test_fail_keeps_the_error_inside_the_apis_limit() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_ok({"id": "j1"}), _ok({"id": "j1"})], seen)
    api.fail_drive_job("j1", "x" * (ERROR_TEXT_LIMIT + 50), refused=True)
    api.fail_drive_job("j1", "   ", refused=False)
    first, second = (json.loads(r.content) for r in seen)
    assert len(first["error"]) == ERROR_TEXT_LIMIT and first["refused"] is True
    assert second["error"] == "error"


def test_sweep_claim_reads_the_folders_to_keep() -> None:
    seen: list[httpx.Request] = []
    claim = {
        "claim_id": "c1",
        "lease_expires_at": 5,
        "limit": 3,
        "keep": [{"season": "2026", "name": "Swing Fling"}],
    }
    api, _ = _api([_ok({"claim": claim}), _ok({"claim_id": "c1", "trashed": 2})], seen)
    got = api.claim_folder_sweep()
    assert isinstance(got, SweepClaim)
    assert got.keeps("2026", "Swing Fling") and not got.keeps("2025", "Swing Fling")
    api.complete_folder_sweep("c1", 2)
    assert seen[1].url.path == "/v1/worker/folder-sweep/c1/complete"
    assert json.loads(seen[1].content) == {"trashed": 2}


def test_sweep_claim_held_elsewhere_is_none() -> None:
    api, _ = _api([_ok({"claim": None})], [])
    assert api.claim_folder_sweep() is None


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        (_err(409, "NOT_HANDED_TO_WORKER"), NotHandedToWorker),
        (_err(409, "LEASE_LOST"), LeaseLost),
    ],
)
def test_the_worker_conflicts_have_their_own_errors(answer: Any, kind: type) -> None:
    api, _ = _api([answer], [])
    with pytest.raises(kind) as caught:
        api.complete_drive_job("j1")
    assert isinstance(caught.value, WorkerApiError)
    assert caught.value.status == 409


def test_any_other_error_is_a_worker_api_error() -> None:
    api, sleeps = _api([_err(401, "UNAUTHORIZED")], [])
    with pytest.raises(WorkerApiError) as caught:
        api.claim_drive_job()
    assert type(caught.value) is WorkerApiError
    assert (caught.value.status, caught.value.code) == (401, "UNAUTHORIZED")
    assert sleeps == []  # a 401 is not retried


def test_an_error_without_the_envelope_still_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    api = WorkerApi("https://api.example", "k", transport=httpx.MockTransport(handler))
    with pytest.raises(WorkerApiError) as caught:
        api.claim_drive_job()
    assert caught.value.code == "HTTP_ERROR"


def test_a_gateway_error_is_retried_then_answers() -> None:
    seen: list[httpx.Request] = []
    api, sleeps = _api([_err(503, "UNAVAILABLE"), _ok({"job": None})], seen)
    assert api.claim_drive_job() is None
    assert len(seen) == 2 and len(sleeps) == 1


def test_a_gateway_error_every_time_gives_up_after_the_attempts() -> None:
    seen: list[httpx.Request] = []
    api, sleeps = _api([_err(502, "BAD_GATEWAY")] * ATTEMPTS, seen)
    with pytest.raises(WorkerApiError) as caught:
        api.claim_drive_job()
    assert caught.value.status == 502
    assert len(seen) == ATTEMPTS and len(sleeps) == ATTEMPTS - 1


def test_a_transport_error_is_retried_and_raised_when_it_persists() -> None:
    boom = httpx.ConnectError("refused")
    api, _ = _api([boom] * ATTEMPTS, [])
    with pytest.raises(httpx.ConnectError):
        api.claim_drive_job()


def test_from_env_uses_this_environments_url_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = WorkerApi.from_env()
    assert str(api._client.base_url) == "https://deejaytools.example"
    assert api._client.headers["Authorization"] == "Bearer worker-key"
    api.close()


def test_from_env_without_a_key_names_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(config.API_KEY_VAR)
    with pytest.raises(config.MissingSetting) as caught:
        WorkerApi.from_env()
    assert caught.value.name == "DEEJAYTOOLS_WORKER_COG_API_KEY"


def test_an_audio_check_claim_reads_a_missing_extension_as_none() -> None:
    seen: list[httpx.Request] = []
    claim = {
        "claim_id": "c1",
        "lease_expires_at": 9,
        "song_id": "s1",
        "drive_file_id": "f1",
        "extension": None,
        "peaks": 200,
    }
    api, _ = _api([_ok({"claim": claim})], seen)
    got = api.claim_audio_check()
    assert isinstance(got, AudioCheckClaim) and got.extension is None
    assert seen[0].url.path == "/v1/worker/audio-checks/claim"


def test_an_audio_check_completion_waits_for_the_apis_ai_detection() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_ok({}), _ok({})], seen)
    api.complete_audio_check(
        "c1", AudioCheckResult(error="the file has no audio stream")
    )
    api.complete_song_length("c1", 1000)
    timeouts = [r.extensions["timeout"]["read"] for r in seen]
    assert timeouts == [AUDIO_CHECK_TIMEOUT_SECONDS, TIMEOUT_SECONDS]
    sent = json.loads(seen[0].content)
    assert sent["error"] == "the file has no audio stream" and sent["codec"] is None


def test_a_song_steps_failure_is_trimmed_to_the_apis_limit() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_ok({})], seen)
    api.fail_song_step(AUDIO_CHECKS, "c1", " " + "e" * (ERROR_TEXT_LIMIT + 5))
    assert seen[0].url.path == "/v1/worker/audio-checks/c1/fail"
    assert json.loads(seen[0].content) == {"error": "e" * ERROR_TEXT_LIMIT}


def test_a_song_completion_whose_lease_was_lost_raises_lease_lost() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_err(409, "LEASE_LOST")], seen)
    with pytest.raises(LeaseLost):
        api.complete_waveform("c1", [0.5], [0.3])


BUILD = {
    "claim_id": "b1",
    "lease_expires_at": 9,
    "song_id": "s1",
    "attempts": 1,
    "filename": "a.mp3",
    "mime_type": "audio/mpeg",
    "folder_id": "d1",
    "drive_file_id": None,
    "app_properties": {"deejaytools_song_id": "s1"},
    "tags": {"title": "t", "artist": "a", "year": "2026", "genre": "_Routine_"},
    "share_with": ["ann@example.com"],
}


def test_a_song_build_claim_is_read_whole() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_ok({"claim": BUILD}), _ok({"claim": None})], seen)
    claim = api.claim_song_build()
    assert isinstance(claim, SongBuildClaim)
    assert claim.model_dump() == BUILD
    assert api.claim_song_build() is None
    assert seen[0].url.path == "/v1/worker/song-builds/claim"


def test_a_song_builds_routes_send_what_the_api_reads() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api(
        [
            _ok({"claim_id": "b1", "song_id": "s1", "lease_expires_at": 42}),
            _ok(
                {
                    "claim_id": "b1",
                    "song_id": "s1",
                    "drive_file_id": "k",
                    "recorded": False,
                }
            ),
            _ok({"claim_id": "b1", "song_id": "s1", "built": True}),
            _ok({"claim_id": "b1", "song_id": "s1", "built": True}),
        ],
        seen,
    )
    assert api.renew_song_build("b1") == 42
    kept = api.record_song_build_file("b1", "u1")
    assert (kept.drive_file_id, kept.recorded) == ("k", False)
    api.complete_song_build("b1", 1234)
    api.complete_song_build("b1", None)
    assert [(r.method, r.url.path) for r in seen] == [
        ("POST", "/v1/worker/song-builds/b1/renew"),
        ("POST", "/v1/worker/song-builds/b1/drive-file"),
        ("POST", "/v1/worker/song-builds/b1/complete"),
        ("POST", "/v1/worker/song-builds/b1/complete"),
    ]
    assert seen[0].content == b""
    assert [json.loads(r.content) for r in seen[1:]] == [
        {"file_id": "u1"},
        {"duration_ms": 1234},
        {"duration_ms": None},
    ]


def test_a_song_builds_staged_bytes_are_fetched_raw() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == (
            "GET",
            "/v1/worker/song-builds/b1/staged",
        )
        return httpx.Response(
            200,
            content=b"ID3 bytes",
            headers={"content-type": "application/octet-stream"},
        )

    api = WorkerApi("https://api.example", "k", transport=httpx.MockTransport(handler))
    assert api.song_build_bytes("b1") == b"ID3 bytes"


def test_a_song_builds_lost_lease_raises_lease_lost() -> None:
    seen: list[httpx.Request] = []
    api, _ = _api([_err(409, "LEASE_LOST")], seen)
    with pytest.raises(LeaseLost):
        api.record_song_build_file("b1", "u1")
