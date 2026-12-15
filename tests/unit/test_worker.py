"""The Lambda handler: routing by message type, what comes back to the
queue, and the run report."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from mini_app_polis.pipeline_status import RunReport

from deejaytools_worker_cog import jobs, song_steps, worker
from tests.unit.fakes import FakeApi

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


def _event(*bodies: Any) -> dict[str, Any]:
    return {
        "Records": [
            {
                "messageId": f"m{i}",
                "body": body if isinstance(body, str) else json.dumps(body),
                "attributes": {"ApproximateReceiveCount": "1"},
            }
            for i, body in enumerate(bodies, 1)
        ]
    }


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Replace the flows and the API client; record which flow ran."""
    seen: list[tuple[str, Any]] = []
    api = FakeApi()
    monkeypatch.setattr(worker.WorkerApi, "from_env", classmethod(lambda *_: api))
    monkeypatch.setattr(worker, "load_secrets", lambda **_: None)
    monkeypatch.setattr(
        jobs, "run_drive_jobs", lambda *args: seen.append(("drive-jobs", args[2]))
    )
    monkeypatch.setattr(
        jobs, "run_folder_sweep", lambda *args: seen.append(("folder-sweep", args[2]))
    )
    for flow, name in (
        ("song-lengths", "run_song_lengths"),
        ("audio-checks", "run_audio_checks"),
        ("waveforms", "run_waveforms"),
        ("song-builds", "run_song_builds"),
    ):
        monkeypatch.setattr(
            song_steps,
            name,
            lambda *args, flow=flow: seen.append((flow, args[2])),
        )
    seen.append(("api", api))
    return seen


def test_a_drive_job_message_runs_the_claim_loop(ran: list[tuple[str, Any]]) -> None:
    result = worker.lambda_handler(_event(DRIVE_JOB), None)
    assert result == {"batchItemFailures": []}
    flow, report = ran[1]
    assert flow == "drive-jobs"
    assert (report.flow_name, report.run_id, report.repo) == (
        "drive-jobs",
        "m1",
        "deejaytools-worker-cog",
    )
    assert ran[0][1].calls == [("close",)]


def test_a_folder_sweep_message_runs_the_sweep(ran: list[tuple[str, Any]]) -> None:
    assert worker.lambda_handler(_event(SWEEP), None) == {"batchItemFailures": []}
    assert ran[1][0] == "folder-sweep"


@pytest.mark.parametrize(
    ("type_", "job_type", "flow"),
    [
        ("deejaytools.song-length", "song_length", "song-lengths"),
        ("deejaytools.audio-check", "audio_check", "audio-checks"),
        ("deejaytools.waveform", "waveform", "waveforms"),
        ("deejaytools.song-build", "song_build", "song-builds"),
    ],
)
def test_each_song_steps_message_runs_its_claim_loop(
    ran: list[tuple[str, Any]], type_: str, job_type: str, flow: str
) -> None:
    body = {
        "type": type_,
        "version": 1,
        "payload": {"job_type": job_type, "song_id": "s1"},
    }
    assert worker.lambda_handler(_event(body), None) == {"batchItemFailures": []}
    ran_flow, report = ran[1]
    assert (ran_flow, report.flow_name, report.run_id) == (flow, flow, "m1")


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        {"type": "deejaytools.song-build", "version": 1, "payload": {}},
        {**DRIVE_JOB, "version": 2},
        {**DRIVE_JOB, "payload": {"job_type": "song_build", "job_id": "j1"}},
        {**DRIVE_JOB, "payload": {"job_type": "trash"}},
        {
            "type": "deejaytools.waveform",
            "version": 1,
            "payload": {"job_type": "waveform"},
        },
    ],
)
def test_a_message_this_worker_does_not_speak_comes_back_to_dead_letter(
    ran: list[tuple[str, Any]], body: Any
) -> None:
    result = worker.lambda_handler(_event(body), None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert len(ran) == 1  # no flow ran


@pytest.mark.parametrize("kind", ["copy", "rename", "move", "trash"])
def test_each_drive_job_kind_this_worker_runs_wakes_the_claim_loop(
    ran: list[tuple[str, Any]], kind: str
) -> None:
    body = {**DRIVE_JOB, "payload": {"job_type": kind, "job_id": "j1"}}
    assert worker.lambda_handler(_event(body), None) == {"batchItemFailures": []}
    assert ran[1][0] == "drive-jobs"


def test_a_flow_that_raises_comes_back_and_the_others_do_not(
    ran: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(a: Any, d: Any, r: Any) -> None:
        raise RuntimeError("drive down")

    monkeypatch.setattr(jobs, "run_folder_sweep", boom)
    result = worker.lambda_handler(_event(SWEEP, DRIVE_JOB), None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert [flow for flow, _ in ran[1:]] == ["drive-jobs"]


def test_settings_that_will_not_load_return_every_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(refresh: bool = False) -> None:
        raise RuntimeError("ssm down")

    monkeypatch.setattr(worker, "load_secrets", broken)
    result = worker.lambda_handler(_event(SWEEP, DRIVE_JOB), None)
    assert result == {
        "batchItemFailures": [{"itemIdentifier": "m1"}, {"itemIdentifier": "m2"}]
    }


def test_a_flow_that_runs_out_of_time_comes_back(
    ran: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mini_app_polis.deadline import RunDeadlineReached

    def late(a: Any, d: Any, r: Any) -> None:
        raise RunDeadlineReached("late")

    monkeypatch.setattr(jobs, "run_drive_jobs", late)
    result = worker.lambda_handler(_event(DRIVE_JOB), None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_the_report_is_logged_as_a_warning_when_it_flags_something(
    caplog: pytest.LogCaptureFixture,
) -> None:
    report = RunReport(
        flow_name="drive-jobs", repo="deejaytools-worker-cog", run_id="m1"
    )
    report.issue("failed", "j1", detail="drive 500")
    with caplog.at_level(logging.INFO):
        worker.log_report(report)
        worker.log_report(RunReport(flow_name="folder-sweep", repo="r", run_id="m2"))
    levels = [r.levelno for r in caplog.records if "run_report" in r.getMessage()]
    assert levels == [logging.WARNING, logging.INFO]
