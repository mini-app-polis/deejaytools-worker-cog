"""The consumer side of api-deejaytools' worker contract.

fixtures/worker_contract.json is a copy of api-deejaytools'
tests/fixtures/worker_contract.json, which pins what this worker relies on:
the messages that wake it and the ``/v1/worker`` routes it calls.
api-deejaytools' own tests hold the API to that file; these hold this
worker's client and message parsing to it. Every interaction is played
against the real client through a respx router that answers with the
contract's shapes, and checks the request the client sent.

A change to the contract is made in both repositories. When the two
checkouts sit side by side (a developer's machine),
``test_the_pinned_copy_matches_the_providers`` says when they differ.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pydantic import BaseModel

from deejaytools_worker_cog import config, jobs, worker
from deejaytools_worker_cog.api_client import (
    AUDIO_CHECKS,
    SONG_BUILDS,
    SONG_LENGTHS,
    WAVEFORMS,
    AudioCheckClaim,
    AudioCheckResult,
    CompletionResult,
    CopyResult,
    EventFxContext,
    EventFxResult,
    FxOriginalResult,
    FxSongContext,
    FxTaggedResult,
    JobContext,
    LeaseLost,
    MoveSharesResult,
    NotHandedToWorker,
    ShareContext,
    ShareFolderResult,
    SongBuildClaim,
    SongClaim,
    WaveformClaim,
    WorkerApi,
    WorkerApiError,
)

FIXTURE = Path(__file__).parent / "fixtures" / "worker_contract.json"
CONTRACT: dict[str, Any] = json.loads(FIXTURE.read_text())
PROVIDER_COPY = (
    Path(__file__).resolve().parents[3]
    / "api-deejaytools"
    / "tests"
    / "fixtures"
    / "worker_contract.json"
)

JOB_ID = "job-1"
CLAIM_ID = "claim-1"
STAGED = b"ID3 staged bytes"
_TYPES: dict[str, type] = {"string": str, "integer": int, "boolean": bool}
_EXAMPLES: dict[str, Any] = {"string": "s", "integer": 1, "boolean": False}


def example(shape: Any) -> Any:
    """A value of ``shape``, as the contract writes shapes."""
    if isinstance(shape, str) and shape in _EXAMPLES:
        return _EXAMPLES[shape]
    if isinstance(shape, dict):
        return {k: example(v) for k, v in shape.items()}
    if isinstance(shape, list):
        return [example(shape[0])]
    return shape


def mismatches(value: Any, shape: Any, at: str = "$") -> list[str]:
    """Where ``value`` differs from ``shape`` (api-deejaytools'
    tests/worker_contract.py, the same rules)."""
    if isinstance(shape, str) and shape in _TYPES:
        ok = isinstance(value, _TYPES[shape]) and not (
            shape == "integer" and isinstance(value, bool)
        )
        return [] if ok else [f"{at}: {value!r} is not {shape}"]
    if shape is None:
        return [] if value is None else [f"{at}: {value!r} is not null"]
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return [f"{at}: {value!r} is not an object"]
        if set(value) != set(shape):
            return [f"{at}: keys {sorted(value)} are not {sorted(shape)}"]
        return [m for k in shape for m in mismatches(value[k], shape[k], f"{at}.{k}")]
    if isinstance(shape, list):
        if not isinstance(value, list):
            return [f"{at}: {value!r} is not a list"]
        return [
            m
            for i, v in enumerate(value)
            for m in mismatches(v, shape[0], f"{at}[{i}]")
        ]
    return [] if value == shape else [f"{at}: {value!r} is not {shape!r}"]


def _result(body: dict[str, Any]) -> CompletionResult | None:
    """A pinned completion's result, read as the model the flows build."""
    if "result" not in body:
        return None
    result = body["result"]
    if "moved" in result:
        return MoveSharesResult.model_validate(result)
    if "original_file_id" in result:
        return FxOriginalResult.model_validate(result)
    if "tagged_with" in result:
        return FxTaggedResult.model_validate(result)
    if "source_file_id" in result:
        return EventFxResult.model_validate(result)
    if "folder_id" in result:
        return ShareFolderResult.model_validate(result)
    return CopyResult.model_validate(result)


def _calls(body: dict[str, Any]) -> dict[str, Callable[[WorkerApi], Any]]:
    """Each contract path, and the client call that reaches it."""
    return {
        "/v1/worker/drive-jobs/claim": lambda api: api.claim_drive_job(),
        "/v1/worker/drive-jobs/{job_id}/staged": lambda api: api.staged_bytes(JOB_ID),
        "/v1/worker/drive-jobs/{job_id}/complete": lambda api: api.complete_drive_job(
            JOB_ID, _result(body)
        ),
        "/v1/worker/drive-jobs/{job_id}/fail": lambda api: api.fail_drive_job(
            JOB_ID, body.get("error", "e"), refused=body.get("refused", False)
        ),
        "/v1/worker/folder-sweep/claim": lambda api: api.claim_folder_sweep(),
        "/v1/worker/folder-sweep/{claim_id}/complete": lambda api: (
            api.complete_folder_sweep(CLAIM_ID, body.get("trashed", 0))
        ),
        "/v1/worker/song-lengths/claim": lambda api: api.claim_song_length(),
        "/v1/worker/song-lengths/{claim_id}/complete": lambda api: (
            api.complete_song_length(CLAIM_ID, body.get("duration_ms", 1))
        ),
        "/v1/worker/song-lengths/{claim_id}/fail": lambda api: api.fail_song_step(
            SONG_LENGTHS, CLAIM_ID, body.get("error", "e")
        ),
        "/v1/worker/audio-checks/claim": lambda api: api.claim_audio_check(),
        "/v1/worker/audio-checks/{claim_id}/complete": lambda api: (
            api.complete_audio_check(CLAIM_ID, AudioCheckResult.model_validate(body))
        ),
        "/v1/worker/audio-checks/{claim_id}/fail": lambda api: api.fail_song_step(
            AUDIO_CHECKS, CLAIM_ID, body.get("error", "e")
        ),
        "/v1/worker/waveforms/claim": lambda api: api.claim_waveform(),
        "/v1/worker/waveforms/{claim_id}/complete": lambda api: api.complete_waveform(
            CLAIM_ID, body.get("waveform_peaks", []), body.get("waveform_rms", [])
        ),
        "/v1/worker/waveforms/{claim_id}/fail": lambda api: api.fail_song_step(
            WAVEFORMS, CLAIM_ID, body.get("error", "e")
        ),
        "/v1/worker/song-builds/claim": lambda api: api.claim_song_build(),
        "/v1/worker/song-builds/{claim_id}/renew": lambda api: api.renew_song_build(
            CLAIM_ID
        ),
        "/v1/worker/song-builds/{claim_id}/staged": lambda api: api.song_build_bytes(
            CLAIM_ID
        ),
        "/v1/worker/song-builds/{claim_id}/drive-file": lambda api: (
            api.record_song_build_file(CLAIM_ID, body.get("file_id", "f"))
        ),
        "/v1/worker/song-builds/{claim_id}/complete": lambda api: (
            api.complete_song_build(CLAIM_ID, body.get("duration_ms"))
        ),
        "/v1/worker/song-builds/{claim_id}/fail": lambda api: api.fail_song_step(
            SONG_BUILDS, CLAIM_ID, body.get("error", "e")
        ),
    }


ERRORS: dict[str, type[WorkerApiError]] = {
    "NOT_HANDED_TO_WORKER": NotHandedToWorker,
    "LEASE_LOST": LeaseLost,
}


def _play(interaction: dict[str, Any]) -> tuple[list[httpx.Request], Any]:
    """Run the client call for ``interaction`` against the contract's
    answer; the requests it sent, and what it returned or raised."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "error" in interaction:
            body = {"error": {"code": interaction["error"], "message": "m"}}
        elif "content_type" in interaction:
            return httpx.Response(
                interaction["status"],
                content=STAGED,
                headers={"content-type": interaction["content_type"]},
            )
        else:
            body = {"data": example(interaction["data"]), "meta": {"version": "v1"}}
        return httpx.Response(interaction["status"], json=body)

    router = respx.Router(assert_all_called=False)
    router.route().mock(side_effect=handler)
    api = WorkerApi(
        "https://api.example",
        "the-key",
        transport=httpx.MockTransport(router.handler),
        sleep=lambda *_: None,
    )
    call = _calls(interaction.get("body", {}))[interaction["path"]]
    try:
        outcome: Any = call(api)
    except WorkerApiError as exc:
        outcome = exc
    return seen, outcome


@pytest.mark.parametrize(
    "interaction", CONTRACT["interactions"], ids=lambda i: i["name"]
)
def test_the_client_makes_each_pinned_interaction(interaction: dict[str, Any]) -> None:
    seen, outcome = _play(interaction)

    assert len(seen) == 1
    request = seen[0]
    path = interaction["path"].format(job_id=JOB_ID, claim_id=CLAIM_ID)
    assert (request.method, request.url.path) == (interaction["method"], path)
    auth = CONTRACT["auth"]
    assert request.headers[auth["header"]] == f"{auth['scheme']} the-key"
    if "body" in interaction:
        sent = json.loads(request.content)
        assert sent == interaction["body"]
        assert example_shape(sent) == example_shape(interaction["body"])
    else:
        assert request.content == b""

    if "error" in interaction:
        expected = ERRORS.get(interaction["error"], WorkerApiError)
        assert type(outcome) is expected
        assert (outcome.status, outcome.code) == (
            interaction["status"],
            interaction["error"],
        )
    else:
        assert not isinstance(outcome, Exception)


def example_shape(body: Any) -> Any:
    """The shape of a pinned request body: each value's type, and a list's
    item by item (its items need not share a shape: a folder's moved share
    has no ``shared``)."""
    if isinstance(body, dict):
        return {k: example_shape(v) for k, v in body.items()}
    if isinstance(body, list):
        return [example_shape(v) for v in body]
    if body is None:
        return None
    return {str: "string", bool: "boolean", int: "integer", float: "number"}[type(body)]


def test_the_claims_are_read_into_what_the_flows_use() -> None:
    by_name = {i["name"]: i for i in CONTRACT["interactions"]}
    _, job = _play(by_name["claim a Drive job"])
    assert (job.id, job.kind, job.file_id) == ("s", "s", "s")
    _, none = _play(by_name["no Drive job is due"])
    assert none is None
    _, claim = _play(by_name["claim the folder sweep"])
    assert claim.claim_id == "s" and claim.limit == 1 and claim.keeps("s", "s")
    _, staged = _play(by_name["fetch a build_fx_song job's staged bytes"])
    assert staged == STAGED
    _, song_staged = _play(by_name["fetch a song build's staged bytes"])
    assert song_staged == STAGED
    _, lease = _play(by_name["renew a song build's lease"])
    assert lease == 1
    _, kept = _play(by_name["record a song build's Drive file"])
    assert (kept.song_id, kept.drive_file_id, kept.recorded) == ("s", "s", False)


@pytest.mark.parametrize(
    ("name", "model"),
    [
        ("claim a song length", SongClaim),
        ("claim an audio check", AudioCheckClaim),
        ("claim a waveform", WaveformClaim),
        ("claim a song build", SongBuildClaim),
        ("claim a song build whose file is in Drive already", SongBuildClaim),
    ],
)
def test_each_song_claim_is_read_whole(name: str, model: type[BaseModel]) -> None:
    interaction = next(i for i in CONTRACT["interactions"] if i["name"] == name)
    _, claim = _play(interaction)
    assert type(claim) is model
    assert claim.model_dump() == example(interaction["data"]["claim"])


@pytest.mark.parametrize(
    "name",
    [
        "no song length is due",
        "no audio check is due",
        "no waveform is due",
        "no song build is due",
    ],
)
def test_no_song_due_reads_as_none(name: str) -> None:
    interaction = next(i for i in CONTRACT["interactions"] if i["name"] == name)
    assert _play(interaction)[1] is None


_CONTEXT_CLAIMS = [
    i
    for i in CONTRACT["interactions"]
    if "context" in ((i.get("data") or {}).get("job") or {})
]


@pytest.mark.parametrize("interaction", _CONTEXT_CLAIMS, ids=lambda i: i["name"])
def test_each_kinds_context_is_read_whole(interaction: dict[str, Any]) -> None:
    kind = interaction["data"]["job"]["kind"]
    _, job = _play(interaction)
    assert job.kind == kind and job.context is not None
    pinned = interaction["data"]["job"]["context"]
    context = job.context
    assert type(context) is _CONTEXT_MODELS[_context_key(pinned)]
    assert context.model_dump(exclude_none=True) == example(pinned)


#: The field that tells each kind group's context apart, and its model.
_CONTEXT_MODELS: dict[str, type[BaseModel]] = {
    "submission_id": JobContext,
    "email": ShareContext,
    "fx_song_id": FxSongContext,
    "event_fx_id": EventFxContext,
}


def _context_key(pinned: dict[str, Any]) -> str:
    keys = [key for key in _CONTEXT_MODELS if key in pinned]
    assert len(keys) == 1, pinned
    return keys[0]


def test_every_kind_with_a_context_has_its_claim_pinned() -> None:
    kinds = {i["data"]["job"]["kind"] for i in _CONTEXT_CLAIMS}
    assert kinds == jobs.DRIVE_JOB_KINDS - {"trash"}


def test_every_route_the_client_calls_is_pinned() -> None:
    pinned = {i["path"] for i in CONTRACT["interactions"]}
    assert set(_calls({})) == pinned


def test_the_key_is_the_one_this_worker_reads() -> None:
    assert CONTRACT["consumer"] == "deejaytools-worker-cog"
    assert CONTRACT["auth"]["key"] == config.API_KEY_VAR


def test_the_drive_job_kinds_are_the_ones_this_worker_runs() -> None:
    assert set(CONTRACT["queue"]["drive_job_kinds"]) == jobs.DRIVE_JOB_KINDS


@pytest.mark.parametrize("name", sorted(CONTRACT["queue"]["messages"]))
def test_each_pinned_message_is_one_this_worker_reads(name: str) -> None:
    shape = CONTRACT["queue"]["messages"][name]
    message = example(shape)
    if name == "drive_job":
        message["payload"]["job_type"] = sorted(CONTRACT["queue"]["drive_job_kinds"])[0]
    else:
        message["payload"]["job_type"] = name
    parsed = worker._message_of(json.dumps(message))
    assert parsed.type == shape["type"] and parsed.version == shape["version"]
    assert mismatches(parsed.model_dump(), shape) == []


def test_the_pinned_copy_matches_the_providers() -> None:
    if not PROVIDER_COPY.exists():
        pytest.skip("api-deejaytools is not checked out beside this repository")
    assert json.loads(PROVIDER_COPY.read_text()) == CONTRACT
